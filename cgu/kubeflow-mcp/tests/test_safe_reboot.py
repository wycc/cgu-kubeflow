"""No real API, machine or credentials. Model controllers independently of Pod eviction."""

import copy
import json
import time
from types import SimpleNamespace

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from kubeflow_mcp import node_ops as ops
from kubeflow_mcp.node_health import management, power_executor
from kubeflow_mcp.workload_ops import STOP_ANNOTATION
from test_node_health_management import ADMIN, FakeSource, cluster, wait_done
from test_node_health_power import FakeOps, InProcessClient, reboot_request, wait_job
from test_node_ops import BOOT_A, BOOT_B, FakeCore, pod, reboot
from test_node_unmovable_work import pdb


def ref(kind, name, api):
    return dict(kind=kind, name=name, uid=name + "-uid", controller=True, apiVersion=api)


class Workloads(FakeCore):
    def __init__(self, kinds):
        super().__init__()
        self.authorization_api = self
        self.permitted = True
        self.objects = {}
        self.patches = []
        self.stuck = False
        self.recreate = False
        self.target.status.addresses = [
            client.V1NodeAddress(address="192.0.2.21", type="InternalIP")
        ]
        self.target.status.capacity.update(cpu="16", memory="64Gi")
        self.target.status.allocatable.update(cpu="15500m", memory="60Gi")
        for kind in kinds:
            if kind == "Job":
                self.pods.append(pod())
                continue
            if kind == "Notebook":
                name, child, group, plural, parent = (
                    "lab",
                    "StatefulSet",
                    "apps/v1",
                    "statefulsets",
                    "notebooks",
                )
                root_api = "kubeflow.org/v1"
                spec = {
                    "template": {"spec": {"containers": [{"env": [{"value": "private-value"}]}]}}
                }
                child_spec = {"replicas": 1}
                server = "lab-0"
            elif kind == "VM":
                name, child, group = "desktop", "VirtualMachineInstance", "kubevirt.io/v1"
                plural, parent, root_api = "virtualmachineinstances", "virtualmachines", group
                kind = "VirtualMachine"
                child_spec = {"volumes": [{"dataVolume": {"name": "drive"}}]}
                spec = {"runStrategy": "Always", "template": {"spec": copy.deepcopy(child_spec)}}
                server = "virt-launcher-desktop"
            else:
                name, child, group = "web", "ReplicaSet", "apps/v1"
                plural, parent, root_api = "replicasets", "deployments", group
                spec, child_spec, server = {"replicas": 1}, {"replicas": 1}, "web-g2d"
            p = pod(name=server, owner_kind=child)
            p.metadata.labels = {"app": "x"}
            owner = p.metadata.owner_references[0]
            owner.name, owner.uid, owner.api_version = name, name + "-child", group
            p.spec.volumes = [
                client.V1Volume(
                    name="disk",
                    persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                        claim_name="drive"
                    ),
                )
            ]
            self.pods.append(p)
            meta = dict(namespace="students", name=name, resourceVersion="8")
            self.objects[plural] = {
                "metadata": dict(meta, uid=owner.uid, ownerReferences=[ref(kind, name, root_api)]),
                "spec": child_spec,
                "status": {"phase": "Running", "nodeName": "worker-1"},
            }
            self.objects[parent] = {"metadata": dict(meta, uid=name + "-uid"), "spec": spec}

    def list_namespaced_custom_object(self, group, version, ns, plural, **kwargs):
        assert (group, version, ns, plural) == ("kubevirt.io", "v1", "students", "virtualmachines")
        return {"items": [copy.deepcopy(self.objects[plural])] if plural in self.objects else []}

    def create_self_subject_access_review(self, body, **kwargs):
        attrs = body["spec"]["resourceAttributes"]
        assert attrs["verb"] == "patch" and attrs["resource"] in ("notebooks", "virtualmachines")
        return SimpleNamespace(status=SimpleNamespace(allowed=self.permitted))

    def get_namespaced_custom_object(self, group, version, ns, plural, name, **kwargs):
        if plural == "jobs":
            return super().get_namespaced_custom_object(group, version, ns, plural, name)
        if plural not in self.objects:
            raise ApiException(status=404)
        return copy.deepcopy(self.objects[plural])

    def read_namespaced_persistent_volume_claim(self, *args, **kwargs):
        return SimpleNamespace(spec=SimpleNamespace(volume_name="shared"))

    def read_persistent_volume(self, *args, **kwargs):
        return SimpleNamespace(spec=SimpleNamespace(local=None, host_path=None, node_affinity=None))

    def patch_namespaced_custom_object(self, group, version, ns, plural, name, body, **kwargs):
        assert plural in ("notebooks", "virtualmachines")
        self.patches.append(body)
        obj = self.objects[plural]
        for key in ("resourceVersion", "uid"):
            assert obj["metadata"][key] == body["metadata"][key]
        if plural == "notebooks":
            assert "spec" not in body
            obj["metadata"].update(body["metadata"])
            assert STOP_ANNOTATION in obj["metadata"]["annotations"]
            self.objects["statefulsets"]["spec"]["replicas"] = 0
        else:
            assert body["spec"] == {"runStrategy": "Halted"}
            obj["spec"].update(body["spec"])
            if not self.stuck:
                del self.objects["virtualmachineinstances"]
        self.actions.append(plural)
        if not self.stuck:
            old = next(p for p in self.pods if p.metadata.owner_references[0].name == name)
            self.pods.remove(old)
            if self.recreate:
                old.metadata.uid += "-new"
                self.pods.append(old)


def probes(monkeypatch, core):
    entry = {
        "host": "192.0.2.21",
        "user": "nodeops",
        "services": ["kubelet", "containerd"],
        "gpu_expected": 1,
        "allow_vm_stop": True,
    }
    monkeypatch.setattr(ops, "_inventory", lambda name: entry)

    def host(entry, expected):
        return {
            "status": "OK",
            "boot_id": core.target.status.node_info.boot_id,
            "services": {k: {"active": True} for k in entry["services"]},
            "gpu": {"status": "healthy", "count": 1},
        }

    def ssh(entry, command):
        assert command == ["sudo", "-n", "systemctl", "reboot"]
        core.actions.append("reboot")
        core.target.status.node_info.boot_id = BOOT_B
        return {"returncode": 255, "output": "secret-ssh-output"}

    monkeypatch.setattr(ops, "_host_checks", host)
    monkeypatch.setattr(ops, "_ssh", ssh)
    return entry


def operation(monkeypatch, kinds):
    core = Workloads(kinds)
    probes(monkeypatch, core)
    ticks = iter(range(10000))
    monkeypatch.setattr(
        ops,
        "time",
        SimpleNamespace(time=lambda: 1, sleep=lambda s: None, monotonic=lambda: next(ticks)),
    )
    tool = ops.NodeOperations(core, True, True)
    plan = tool.preflight("worker-1")
    assert not plan["blockers"] and not core.actions
    args = dict(
        review_id=plan["review_id"],
        require_unhealthy=False,
        approved_workload_uids=[r["uid"] for r in plan["affected_work"]],
    )
    return core, tool, args


@pytest.mark.parametrize(
    "kinds", [[], ["Notebook"], ["VM"], ["Deployment"], ["Notebook", "VM", "Deployment", "Job"]]
)
def test_safety_sequence(monkeypatch, kinds):
    core, tool, args = operation(monkeypatch, kinds)
    original = copy.deepcopy(core.objects)
    result = reboot(tool, **args)
    assert result["status"] == "OK", result.get("reason")
    assert core.actions[0] == "cordon" and core.actions[-2:] == ["reboot", "uncordon"]
    assert core.actions.count("evict") == len(set(kinds) & {"Deployment", "Job"})
    assert len(core.patches) == len(set(kinds) & {"Notebook", "VM"})
    if "Notebook" in kinds:
        assert original["notebooks"]["spec"] == core.objects["notebooks"]["spec"]
    if "VM" in kinds:
        assert core.objects["virtualmachines"]["spec"]["runStrategy"] == "Halted"
        assert (
            original["virtualmachines"]["spec"]["template"]
            == core.objects["virtualmachines"]["spec"]["template"]
        )


@pytest.mark.parametrize("kind,recreate", [("Notebook", False), ("VM", False), ("Notebook", True)])
def test_wait_for_real_controller_stop(monkeypatch, kind, recreate):
    core, tool, args = operation(monkeypatch, [kind])
    core.stuck, core.recreate = not recreate, recreate
    result = reboot(tool, **args)
    assert "timed out" in result["reason"] and result["failed_step"] == "drain"
    assert (
        core.target.spec.unschedulable
        and "reboot" not in core.actions
        and "evict" not in core.actions
    )


@pytest.mark.parametrize(
    "issue",
    [
        "pdb",
        "uid",
        "rbac",
        "vm_optout",
        "migration",
        "retention",
        "changed",
        "unknown",
        "no_review",
        "disk",
        "grace",
        "ownerless",
    ],
)
def test_stop_refused_before_cordon(monkeypatch, issue):
    core, tool, args = operation(monkeypatch, ["VM", "Notebook"])
    vmi = core.objects["virtualmachineinstances"]
    if issue == "rbac":
        core.permitted = False
    if issue == "pdb":
        core.pdbs = [pdb(allowed=1)]
    if issue == "uid":
        vmi["metadata"]["uid"] = "new"
    if issue == "ownerless":
        vmi["metadata"]["ownerReferences"] = []
    if issue == "vm_optout":
        ops._inventory("worker-1")["allow_vm_stop"] = False
    if issue == "migration":
        vmi["status"]["migrationState"] = {"completed": False}
    if issue == "retention":
        core.objects["statefulsets"]["spec"]["persistentVolumeClaimRetentionPolicy"] = {
            "whenScaled": "Delete"
        }
    if issue == "changed":
        core.objects["notebooks"]["spec"]["other"] = True
    if issue == "unknown":
        core.pods[0].metadata.owner_references[0].kind = "Unknown"
    if issue == "no_review":
        args.pop("review_id")
    if issue == "disk":
        vmi["spec"]["volumes"] = [{"containerDisk": {}}]
    if issue == "grace":
        vmi["spec"]["terminationGracePeriodSeconds"] = 0
    result = reboot(tool, **args)
    assert result["failed_step"] == "precheck" and not core.actions


def test_capacity_is_not_reserved_twice(monkeypatch):
    core, tool, _ = operation(monkeypatch, [])
    core.pods = [pod("one"), pod("two")]
    for p in core.pods:
        p.spec.containers[0].resources = client.V1ResourceRequirements(requests={"cpu": "600m"})
    nodes = core.list_node()
    nodes.items[1].status.allocatable["cpu"] = "1"
    monkeypatch.setattr(core, "list_node", lambda **kw: nodes)
    assert tool.preflight("worker-1")["blockers"][0]["reason"] == "insufficient_free_resources"


@pytest.mark.parametrize(
    "failure", ["ready", "gpu", "service", "ssh", "reject", "uncordon", "cordon"]
)
def test_health_gates(monkeypatch, failure):
    core, tool, args = operation(monkeypatch, [])
    host, patch = ops._host_checks, core.patch_node

    def check(entry, expected):
        h = host(entry, expected)
        if core.target.status.node_info.boot_id == BOOT_B:
            if failure == "ready":
                core.target.status.conditions[0].status = "False"
            if failure == "gpu":
                core.target.status.capacity["nvidia.com/gpu"] = "0"
            if failure == "service":
                h["services"]["containerd"]["active"] = False
            if failure == "ssh":
                h.update(status="unavailable", boot_id=None)
        return h

    def write(name, body, **kwargs):
        schedule = body.get("spec", {}).get("unschedulable")
        if failure == "cordon" and schedule is True:
            body["spec"]["unschedulable"] = False
        if failure == "uncordon" and schedule is False:
            raise ApiException(status=403, reason="Forbidden")
        patch(name, body, **kwargs)

    monkeypatch.setattr(ops, "_host_checks", check)
    monkeypatch.setattr(core, "patch_node", write)
    if failure == "reject":
        monkeypatch.setattr(ops, "_ssh", lambda *a: {"returncode": 1})
    result = reboot(tool, **args)
    assert result["status"] == "FAIL"
    if failure == "cordon":
        assert "reboot" not in core.actions
    else:
        assert core.target.spec.unschedulable and "uncordon" not in core.actions


@pytest.mark.parametrize("now, ok", [
    ("131795348Ki", True),    # gpu-worker-1 2026-12-21: 8 KiB less after a normal reboot
    ("131795360Ki", True),
    ("115343360Ki", False),   # 16 GiB gone
    ("0", False),
])
def test_memory_may_differ_slightly_between_boots(now, ok):
    before = {"cpu": "24", "memory": "131795356Ki", "nvidia.com/gpu": "1"}
    state = {"resources": {"capacity": before, "allocatable": before}, "gpu_expected": 1}

    def issues(**changed):
        actual = {**before, "memory": now, **changed}
        node = SimpleNamespace(status=SimpleNamespace(capacity=actual, allocatable=actual))
        return ops.NodeOperations._resource_issues(node, state)

    assert (issues() == []) is ok
    assert any("cpu" in i for i in issues(cpu="23"))  # everything else stays exact
    assert any("GPU" in i for i in issues(**{"nvidia.com/gpu": "0"}))


def test_executor_history_survives_restart_and_never_replays(tmp_path):
    path = tmp_path / "jobs.json"
    fake = FakeOps()
    fake.gate.clear()
    executor = power_executor.Executor(
        lambda: None, ["worker-1"], run_operation=fake, history_path=path
    )
    start = executor.handle(reboot_request(reason="password=do-not-log"))
    job_id = start["job"]["id"]
    assert "do-not-log" not in path.read_text() and path.stat().st_mode & 0o777 == 0o600
    recovered = power_executor.Executor(
        lambda: None, ["worker-1"], run_operation=fake, history_path=path
    )
    job = recovered.handle({"op": "status", "job": job_id})["job"]
    assert job["manual"] and job["status"] == "failed" and len(fake.calls) == 1
    fake.gate.set()
    wait_job(executor, job_id)


def test_each_step_keeps_its_own_log_while_polling():
    from kubeflow_mcp.node_health import reboot_history as history

    job = {"node": "worker-1", "stage": "precheck", "started_at": history.now()}
    history.begin(job, 60)
    history.observe(job, "核對 Node")
    history.observe(job, "預檢通過")
    history.advance(job, "wait_ready")
    for _ in range(200):  # ten minutes of polling used to push every earlier step out
        history.observe(job, "透過 SSH 讀取 Boot ID")
        history.observe(job, "等待 Node Ready", retry=True)
    logs = {s["id"]: s.get("log") for s in job["steps"]}
    assert [r["text"] for r in logs["precheck"]] == ["核對 Node", "預檢通過"]
    assert [(r["text"], r["count"], r["wait"]) for r in logs["wait_ready"]] == [
        ("透過 SSH 讀取 Boot ID", 200, False), ("等待 Node Ready", 200, True)]
    assert logs["wait_ready"][-1]["last"] == history.current(job)["checked_at"]
    for i in range(100):
        history.observe(job, f"等待 {i}", retry=True)
    rows = history.current(job)["log"]
    assert len(rows) == history.LOG_LIMIT and rows[0]["text"] == "透過 SSH 讀取 Boot ID"


def test_web_restart_reloads_timeline(monkeypatch, tmp_path):
    core = Workloads(["VM", "Notebook", "Deployment"])
    probes(monkeypatch, core)
    source = FakeSource(cluster(("worker-1", "True")))
    path = tmp_path / "jobs.json"
    monkeypatch.setattr(
        ops, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=lambda s: None)
    )

    def build():
        executor = power_executor.Executor(
            lambda: core,
            ["worker-1"],
            history_path=path,
            allow_notebook_stop=True,
            custom_factory=lambda: core,
            require_review=True,
        )
        return management.PowerOperations(
            source.state,
            {},
            management.AuditLog(),
            executor=InProcessClient(executor),
            poll_seconds=0.01,
        )

    web = build()
    plan = web.plan("worker-1", "reboot")
    params = dict(
        checkpoint=True, notified=True, approved=[r["uid"] for r in plan["work"]["items"]]
    )
    start = ("worker-1", "reboot", ADMIN, "kernel update", "worker-1")
    assert web.start(*start, **params)[0] == 409 and not core.actions
    code, op = web.start(*start, **params, review_id=plan["live"]["review_id"])
    assert code == 202
    assert wait_done(web, op["id"])["status"] == "succeeded"
    saved = build().recent()[0]
    assert saved["id"] == op["id"] and saved["ssh_exit"] == 255 and len(saved["stopped"]) == 2
    assert len(saved["steps"]) == 7 and all(
        s["started_at"] and s["finished_at"] for s in saved["steps"]
    )
    for value in (BOOT_A, BOOT_B, "private-value", "secret-ssh-output"):
        assert value not in json.dumps([saved, plan]) and value not in path.read_text()
    assert core.actions.count("reboot") == 1


def test_cgu_v1beta1_notebook_owner_verified_via_v1(monkeypatch):
    core, tool, args = operation(monkeypatch, ["Notebook"])
    core.objects["statefulsets"]["metadata"]["ownerReferences"][0]["apiVersion"] = (
        "kubeflow.org/v1beta1"
    )
    assert reboot(tool, **args)["status"] == "OK"


def test_sibling_outside_node_blocks_controller_stop(monkeypatch):
    core, tool, args = operation(monkeypatch, ["VM"])
    sibling = copy.deepcopy(core.pods[0])
    sibling.spec.node_name = "worker-2"
    sibling.metadata.uid = "second"
    core.pods.append(sibling)
    assert reboot(tool, **args)["reason"] == "preflight_blocked"
    assert not core.actions


def test_unavailable_disk_fails_before_start(tmp_path):
    fake = FakeOps()
    parent = tmp_path / "file"
    parent.write_text("read only")
    executor = power_executor.Executor(
        lambda: None, ["worker-1"], run_operation=fake, history_path=parent / "jobs"
    )
    assert executor.handle(reboot_request())["error"] == "history_unavailable"
    assert not fake.calls


def test_post_uncordon_failure_rolls_back(monkeypatch):
    core, tool, args = operation(monkeypatch, [])
    patch = core.patch_node

    def write(name, body, **kwargs):
        patch(name, body, **kwargs)
        if body.get("spec", {}).get("unschedulable") is False:
            core.target.status.conditions[0].status = "False"

    monkeypatch.setattr(core, "patch_node", write)
    result = reboot(tool, **args)
    assert result["status"] == "FAIL" and result["failed_step"] == "uncordon"
    assert core.actions[-2:] == ["uncordon", "cordon"] and result["retained"]


def test_recognizable_sensitive_inputs_are_not_echoed():
    for text in (
        "token=abc",
        "password=hunter2",
        "Bearer abc",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ):
        assert management.audit_text(text, 300) == "[敏感內容已隱藏]"


def test_health_report_excludes_private_maintenance_fields():
    from kubeflow_mcp.node_health.collect import _node_record

    core = FakeCore()
    for raw in (
        json.dumps({"stage": "cordoned", "initial_boot_id": BOOT_A, "arbitrary": "sensitive"}),
        "malformed sensitive",
    ):
        core.target.metadata.annotations = {ops.MAINTENANCE_KEY: raw}
        record = _node_record(core.target)
        assert (
            record["maintenance"] and "sensitive" not in str(record) and BOOT_A not in str(record)
        )


def test_waits_for_previously_ready_daemonset_outside_system_namespaces(monkeypatch):
    core, tool, args = operation(monkeypatch, [])
    agent = pod("virt-handler", namespace="kubevirt", owner_kind="DaemonSet")
    core.pods.append(agent)
    plan = tool.preflight("worker-1")
    args.update(review_id=plan["review_id"], approved_workload_uids=[agent.metadata.uid])
    original = ops._ssh

    def reboot_host(entry, command):
        agent.status.conditions[0].status = "False"
        return original(entry, command)

    monkeypatch.setattr(ops, "_ssh", reboot_host)
    result = reboot(tool, **args)
    assert "timed out" in result["reason"]
    assert "reboot" in core.actions and "uncordon" not in core.actions


@pytest.mark.parametrize("code, message", [(0, "Ping 成功"), (1, "Ping 未回應"), (2, "Ping 不可用")])
def test_ping_cannot_replace_ssh(monkeypatch, code, message):
    core, tool, args = operation(monkeypatch, [])
    ops._inventory("worker-1")["ping"] = True
    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=code))
    original = ops._host_checks
    observations = []

    def check(entry, expected):
        if core.target.status.node_info.boot_id == BOOT_B:
            return {"status": "unavailable", "boot_id": None}
        return original(entry, expected)

    monkeypatch.setattr(ops, "_host_checks", check)
    result = reboot(tool, observe=lambda text, **kw: observations.append(text), **args)
    assert "timed out" in result["reason"] and "uncordon" not in core.actions
    assert any(message in event and "SSH 無法" in event for event in observations)


@pytest.mark.parametrize("link", ["uid", "label", "forbidden", "incomplete", "launcher"])
def test_linked_notebook_vm_requires_review(monkeypatch, link):
    kinds = ["VM"] if link == "launcher" else ["Notebook"]
    core, tool, args = operation(monkeypatch, kinds)
    related = dict(ref("Notebook", "lab", "kubeflow.org/v1"), controller=False)
    if link == "launcher":
        core.objects["virtualmachines"]["metadata"]["ownerReferences"] = [related]
    elif link in ("uid", "label"):
        vm = {"name": "guest-without-launcher"}
        if link == "uid":
            vm["ownerReferences"] = [related]
        else:
            vm["labels"] = {"notebook-name": "lab"}
        core.objects["virtualmachines"] = {"metadata": vm, "spec": {"running": True}}
    else:

        def listing(*a, **kw):
            if link == "forbidden":
                raise ApiException(status=403)
            return {"items": [], "metadata": {"continue": "next"}}

        monkeypatch.setattr(core, "list_namespaced_custom_object", listing)
    result = reboot(tool, **args)
    assert result["reason"] == "preflight_blocked"
    assert result["blockers"][0]["reason"] == "controller_review_required"
    assert "VM" in result["blockers"][0]["detail"] and not core.actions


def test_link_created_after_cordon_stops_before_patch(monkeypatch):
    core, tool, args = operation(monkeypatch, ["Notebook"])
    patch = core.patch_node

    def write(*a, **kw):
        patch(*a, **kw)
        core.objects["virtualmachines"] = {
            "metadata": {"name": "new-vm", "labels": {"notebook-name": "lab"}}
        }

    monkeypatch.setattr(core, "patch_node", write)
    result = reboot(tool, **args)
    assert result["failed_step"] == "drain"
    assert core.actions == ["cordon"] and not core.patches
