"""Controller stops use fakes only, including the HTTP integration."""

import copy
import json
import threading
import time
from types import SimpleNamespace as Box

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from kubeflow_mcp import node_ops
from kubeflow_mcp.node_health import power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from kubeflow_mcp.workload_control import WorkloadControl, STOP_ANNOTATION
from test_node_health_management import FakeSource, SECRET, ADMIN, call, cluster
from test_node_health_power import InProcessClient
from test_node_ops import pod
from test_safe_reboot import Workloads, ref


class Teaching(Workloads):
    def __init__(self, kinds=("Notebook", "Deployment", "VM", "Job")):
        super().__init__(kinds)
        self.policy_api = self
        self.budgets = []
        self.deny = None
        self.link = False
        if "Job" in kinds:
            self.objects["jobs"] = dict(
                metadata=dict(
                    name="trainer",
                    uid="owner-uid",
                    namespace="students",
                    resourceVersion="8",
                ),
                spec={},
            )

    def link_vm(self):
        self.link = True
        vm = self.objects["virtualmachines"]
        vm["metadata"].update(
            ownerReferences=[
                dict(ref("Notebook", "lab", "kubeflow.org/v1"), controller=False)
            ],
            labels={"notebook-name": "lab"},
        )
        del vm["spec"]["runStrategy"]
        vm["spec"]["running"] = True

    def list_namespaced_custom_object(self, group, version, ns, plural, **kwargs):
        assert ns == "students"
        return {
            "items": [copy.deepcopy(self.objects[plural])]
            if plural in self.objects
            else []
        }

    def list_namespaced_pod_disruption_budget(self, *args, **kwargs):
        return Box(items=self.budgets)

    def create_self_subject_access_review(self, body, **kwargs):
        attr = body["spec"]["resourceAttributes"]
        assert attr["verb"] == "patch" and attr["namespace"] == "students"
        assert ("subresource" in attr) == (
            attr["resource"] in {"deployments", "replicasets", "statefulsets"}
        )
        return Box(status=Box(allowed=attr["resource"] != self.deny))

    def patch_namespaced_custom_object_scale(self, *args, **kwargs):
        assert args[3] in {"replicasets", "statefulsets", "deployments"}
        self.patch(*args)

    def patch_namespaced_custom_object(self, *args, **kwargs):
        assert args[3] in {"notebooks", "virtualmachines", "jobs", "cronjobs"}
        self.patch(*args)

    def patch(self, group, version, ns, plural, name, patch):
        obj = self.objects[plural]
        meta = obj["metadata"]
        assert (
            patch["metadata"]["resourceVersion"] == meta["resourceVersion"]
            and patch["metadata"]["uid"] == meta["uid"]
        )
        if plural == "cronjobs" and self.deny == "conflict":
            raise ApiException(status=409)
        self.patches.append((plural, patch))
        meta.update(patch["metadata"])
        obj["spec"].update(patch.get("spec", {}))
        if self.stuck:
            return
        if plural == "deployments":
            self.objects["replicasets"]["spec"]["replicas"] = 0
        if plural == "notebooks":
            self.objects["statefulsets"]["spec"]["replicas"] = 0
            if self.link:
                self.objects["virtualmachines"]["spec"]["running"] = False
        owners = {
            "notebooks": {"StatefulSet"},
            "deployments": {"ReplicaSet"},
            "replicasets": {"ReplicaSet"},
            "statefulsets": {"StatefulSet"},
            "jobs": {"Job"},
            "cronjobs": set(),
            "virtualmachines": {"VirtualMachineInstance"},
        }[plural]
        if plural == "notebooks" and self.link:
            owners.add("VirtualMachineInstance")
        if "VirtualMachineInstance" in owners:
            self.objects.pop("virtualmachineinstances", None)
        self.pods = [p for p in self.pods if node_ops._owner(p).kind not in owners]


def controller(core):
    return WorkloadControl(core, ["students"], ["worker-1", "worker-2"], True, True)


def apply(tool, rows, **kwargs):
    return tool.execute(
        "worker-1",
        [r["review"] for r in rows],
        "maintenance",
        lambda *args: None,
        confirm="worker-1",
        timeout=0,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setattr(node_ops, "_inventory", lambda name: {"allow_vm_stop": True})


def test_batch_stops_verified_roots():
    core = Teaching()
    tool = controller(core)
    rows = [r for r, _, _ in tool.catalog("worker-1")]
    assert len(rows) == 4 and not any(r["blocked"] for r in rows)
    assert not core.patches and "private-value" not in json.dumps(rows)
    apply(tool, rows)
    changes = dict(core.patches)
    assert changes["deployments"]["spec"] == {"replicas": 0}
    assert changes["jobs"]["spec"] == {"suspend": True}
    assert changes["virtualmachines"]["spec"] == {"runStrategy": "Halted"}
    assert STOP_ANNOTATION in changes["notebooks"]["metadata"]["annotations"]
    assert not core.pods and not core.actions


def test_linked_notebook_vm_only_uses_notebook():
    core = Teaching(["Notebook", "VM"])
    core.link_vm()
    tool = controller(core)
    rows = [r for r, _, _ in tool.catalog("worker-1")]
    assert len(rows) == 1 and rows[0]["pods"] == 2 and "關聯 VM" in rows[0]["effect"]
    apply(tool, rows)
    assert [k for k, v in core.patches] == ["notebooks"]
    assert not core.objects["virtualmachines"]["spec"]["running"]


@pytest.mark.parametrize(
    "problem",
    [
        "uid",
        "spec",
        "permissions",
        "pdb",
        "pod",
        "cross",
        "hpa",
        "scratch",
        "lease",
        "grace",
        "guessed",
        "vm_disabled",
        "unknown",
    ],
)
def test_fail_closed(monkeypatch, problem):
    core = Teaching(["VM", "Deployment"])
    tool = controller(core)
    rows = [r for r, _, _ in tool.catalog("worker-1")]
    vm = core.objects["virtualmachines"]
    if problem == "uid":
        vm["metadata"]["uid"] = "old"
    if problem == "pod":
        core.pods[0].metadata.uid = "new"
    if problem == "spec":
        vm["spec"]["running"] = False
    if problem == "permissions":
        core.deny = "deployments"
    if problem == "pdb":
        core.budgets = [Box(spec=Box(selector=client.V1LabelSelector()))]
    if problem == "cross":
        other = copy.deepcopy(core.pods[1])
        other.metadata.uid = "other"
        other.spec.node_name = "worker-2"
        core.pods.append(other)
    if problem == "hpa":
        core.objects["horizontalpodautoscalers"] = {
            "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "web"}}
        }
    if problem == "scratch":
        core.pods[1].spec.volumes.append(
            client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource())
        )
        rows = [r for r, _, _ in tool.catalog("worker-1")]
    if problem == "lease":
        core.target.metadata.annotations = {node_ops.MAINTENANCE_KEY: "blocked"}
    if problem == "grace":
        core.objects["virtualmachineinstances"]["spec"][
            "terminationGracePeriodSeconds"
        ] = 0
    if problem == "guessed":
        vm["metadata"]["labels"] = {"notebook-name": "lab"}
    if problem == "vm_disabled":
        tool.vm = False
    if problem == "unknown":
        core.objects["deployments"]["metadata"]["ownerReferences"] = [
            ref("Other", "auto", "x/v1")
        ]
    with pytest.raises(ValueError):
        apply(tool, rows)
    assert not core.patches


@pytest.mark.parametrize("kind", ["Deployment", "Notebook", "VM", "Job"])
def test_verify_waits_for_pod(kind):
    core = Teaching([kind])
    core.stuck = True
    tool = controller(core)
    with pytest.raises(ValueError, match="逾時"):
        apply(tool, [r for r, _, _ in tool.catalog("worker-1")])
    assert len(core.patches) == 1


def test_cronjob_suspends_schedule_and_active_job():
    core = Teaching(["Job"])
    core.objects["cronjobs"] = dict(
        metadata=dict(
            namespace="students", name="lesson", uid="lesson-uid", resourceVersion="7"
        ),
        spec={},
    )
    core.objects["jobs"]["metadata"]["ownerReferences"] = [
        ref("CronJob", "lesson", "batch/v1")
    ]
    tool = controller(core)
    apply(tool, [r for r, _, _ in tool.catalog("worker-1")])
    assert [k for k, v in core.patches] == ["cronjobs", "jobs"]


def test_unsafe_pods_listed_but_disabled():
    core = Teaching([])
    lonely = pod()
    lonely.metadata.owner_references = []
    core.pods = [lonely, pod("node-agent", owner_kind="DaemonSet")]
    rows = controller(core).catalog("worker-1")
    assert len(rows) == 2 and all(r["blocked"] and not r["review"] for r, _, _ in rows)


def test_permissions_and_lock():
    core = Teaching(["Deployment"])
    with pytest.raises(ValueError):
        power_executor.Executor(
            lambda: core, ["worker-1"], workload_namespaces=["kube-system"]
        )
    ex = power_executor.Executor(lambda: core, ["worker-1"])
    assert not ex.handle(dict(op="workload_plan"))["ok"]
    ex = power_executor.Executor(
        lambda: core, ["worker-1"], workload_namespaces=["students"]
    )
    assert not ex.handle(dict(op="workload_plan", node="worker-2"))["ok"]
    req = dict(
        op="workload_stop",
        node="worker-1",
        reason="maintenance",
        selected=["a" * 64],
        confirm="worker-1",
        user="admin",
    )
    assert not ex.handle(req)["ok"]
    with ex._notebook_lock:
        assert ex.handle(dict(req, checkpoint=True, notified=True))["error"] == "busy"
    assert not core.patches


def test_http_role_review_and_audit(tmp_path):
    core = Teaching(["Deployment"])
    ex = power_executor.Executor(
        lambda: core, ["worker-1"], workload_namespaces=["students"]
    )
    source = FakeSource(cluster(("worker-1", "True")))
    tools = web.AdminTools.build(source, executor=InProcessClient(ex))
    server = web.serve(
        source,
        ReportStore(str(tmp_path)),
        "127.0.0.1",
        0,
        None,
        SECRET,
        admin_user=ADMIN,
        admin=tools,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for url in ["/api/workloads", "/api/workloads/status?id=nope"]:
            assert call(server, "GET", url, user="team")[0].status == 403
        url = "/api/workloads/stop"
        assert call(server, "POST", url, user="team", body={})[0].status == 403
        assert (
            call(server, "POST", url, body={}, headers={"X-Node-Health": "0"})[0].status
            == 403
        )
        row = call(server, "GET", "/api/workloads")[1]["items"][0]
        body = dict(
            node="",
            selected=[row["review"]],
            confirm=row["target"],
            reason="測試教學維護",
            notified=True,
            checkpoint=True,
            user="spoof",
        )
        response, payload = call(server, "POST", url, body=body)
        assert response.status == 202
        for _ in range(60):
            job = call(
                server, "GET", "/api/workloads/status?id=" + payload["job"]["id"]
            )[1]["job"]
            if tools.audit.recent(1)[0]["event"] == "workload_stop_finished":
                break
            time.sleep(0.04)
        assert job["status"] == "succeeded" and job["user"] == ADMIN
        assert tools.audit.recent(1)[0]["stopped"] == [row["target"]]
    finally:
        server.shutdown()
        server.server_close()


def test_unassigned_vm_can_be_stopped_only_as_single_review():
    core = Teaching(["VM"])
    core.pods.clear()
    core.objects.pop("virtualmachineinstances")
    spec = core.objects["virtualmachines"]["spec"]
    spec.pop("runStrategy")
    spec["running"] = True
    tool = controller(core)
    assert not tool.catalog("worker-1")
    row = tool.catalog("")[0][0]
    with pytest.raises(ValueError):
        tool.execute("", [row["review"]], "test", lambda *a: None, confirm="desktop")
    assert not core.patches
    tool.execute("", [row["review"]], "test", lambda *a: None, confirm=row["target"])
    assert spec["running"] is False and "runStrategy" not in spec


@pytest.mark.parametrize("plural", ["replicasets", "statefulsets"])
def test_scale_and_retention(plural):
    core = Teaching(["Deployment" if plural == "replicasets" else "Notebook"])
    core.objects.pop("deployments" if plural == "replicasets" else "notebooks")
    child = core.objects[plural]
    child["metadata"].pop("ownerReferences")
    tool = controller(core)
    if plural == "statefulsets":
        child["spec"]["persistentVolumeClaimRetentionPolicy"] = {"whenScaled": "Delete"}
        assert "PVC" in tool.catalog("worker-1")[0][0]["blocked"]
        child["spec"].pop("persistentVolumeClaimRetentionPolicy")
    apply(tool, [tool.catalog("worker-1")[0][0]])
    assert child["spec"]["replicas"] == 0


def test_linked_vm_still_running_does_not_report_success():
    core = Teaching(["Notebook", "VM"])
    core.link_vm()
    core.link = False
    tool = controller(core)
    with pytest.raises(ValueError, match="逾時"):
        apply(tool, [tool.catalog("worker-1")[0][0]])
    assert [k for k, v in core.patches] == ["notebooks"]


def test_batch_fails_at_first_conflict_no_more_writes():
    core = Teaching(["Job", "Deployment"])
    core.objects["cronjobs"] = dict(
        metadata=dict(
            name="lesson", namespace="students", uid="lesson-uid", resourceVersion="7"
        ),
        spec={},
    )
    core.objects["jobs"]["metadata"]["ownerReferences"] = [
        ref("CronJob", "lesson", "batch/v1")
    ]
    core.deny = "conflict"
    tool = controller(core)
    rows = sorted(
        [r for r, _, _ in tool.catalog("worker-1")], key=lambda r: r["target"]
    )
    with pytest.raises(ApiException):
        apply(tool, rows)
    assert not core.patches


def test_running_vm_manual():
    core = Teaching(["VM"])
    core.objects["virtualmachines"]["spec"]["runStrategy"] = "Manual"
    tool = controller(core)
    apply(tool, [tool.catalog("worker-1")[0][0]])
    assert core.patches[0][1]["spec"] == {"runStrategy": "Halted"}
