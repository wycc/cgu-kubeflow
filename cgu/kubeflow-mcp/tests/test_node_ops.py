import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes import client
from kubernetes.client import ApiException
from kubernetes.config.config_exception import ConfigException

from kubeflow_mcp import node_ops as ops


BOOT_A = "11111111-1111-1111-1111-111111111111"
BOOT_B = "22222222-2222-2222-2222-222222222222"


def node(name="worker-1", boot_id=BOOT_A):
    return client.V1Node(
        metadata=client.V1ObjectMeta(name=name, uid=name + "-uid", resource_version="1"),
        spec=client.V1NodeSpec(unschedulable=False),
        status=client.V1NodeStatus(
            conditions=[client.V1NodeCondition(type="Ready", status="True")],
            capacity={"nvidia.com/gpu": "1"},
            allocatable={"nvidia.com/gpu": "1"},
            node_info=client.V1NodeSystemInfo(
                architecture="amd64",
                boot_id=boot_id,
                container_runtime_version="containerd://2",
                kernel_version="6",
                kube_proxy_version="v1.30",
                kubelet_version="v1.30",
                machine_id="machine",
                operating_system="linux",
                os_image="Ubuntu",
                system_uuid="system",
            ),
        ),
    )


def pod(name="train", namespace="students", owner_kind="Job", ready=True):
    owner = client.V1OwnerReference(
        api_version="batch/v1" if owner_kind == "Job" else "apps/v1", kind=owner_kind, name="trainer", uid="owner-uid", controller=True
    )
    return client.V1Pod(
        metadata=client.V1ObjectMeta(
            name=name, namespace=namespace, uid=name + "-uid", owner_references=[owner]
        ),
        spec=client.V1PodSpec(containers=[client.V1Container(name="train")], node_name="worker-1"),
        status=client.V1PodStatus(
            phase="Running",
            conditions=[client.V1PodCondition(type="Ready", status="True" if ready else "False")],
        ),
    )


class FakeCore:
    def __init__(self):
        self.controller_api = self
        self.target = node()
        self.pods = []
        self.actions = []
        self.pdb_blocked = False
        self.replace_ready = True
        self.conflict = False
        self.interleave = []
        self.events = []

    def get_namespaced_custom_object(self, group, version, namespace, plural, name, **kwargs):
        owner = next(r for p in self.pods if p.metadata.namespace == namespace
                     for r in p.metadata.owner_references or [] if r.name == name)
        return {"metadata": {"namespace": namespace, "name": name, "uid": owner.uid}, "spec": {}}

    def read_node(self, name, **kwargs):
        return copy.deepcopy(self.target)

    def list_node(self, **kwargs):
        return SimpleNamespace(items=[copy.deepcopy(self.target), node("worker-2")])

    def list_pod_for_all_namespaces(self, **kwargs):
        return SimpleNamespace(
            items=[copy.deepcopy(p) for p in self.pods if p.spec.node_name == "worker-1"]
        )

    def list_namespaced_pod(self, namespace, **kwargs):
        return SimpleNamespace(
            items=[copy.deepcopy(p) for p in self.pods if p.metadata.namespace == namespace]
        )

    def list_event_for_all_namespaces(self, **kwargs):
        return SimpleNamespace(items=copy.deepcopy(self.events))

    def patch_node(self, name, patch, **kwargs):
        if self.conflict:
            raise ApiException(status=409, reason="Conflict")
        # Something else writes the Node between our read and this patch (kubelet status
        # after a drain, k3s/flannel annotations); one entry per patch call, None = no writer.
        writer = self.interleave.pop(0) if self.interleave else None
        if writer:
            writer(self.target)
            self.target.metadata.resource_version = str(int(self.target.metadata.resource_version) + 1)
        # Like the API server: a stale resourceVersion precondition is a 409.
        if patch["metadata"].get("resourceVersion") not in (None, self.target.metadata.resource_version):
            raise ApiException(status=409, reason="Conflict")
        if "spec" in patch:
            self.target.spec.unschedulable = patch["spec"]["unschedulable"]
            self.actions.append("cordon" if self.target.spec.unschedulable else "uncordon")
        annotations = self.target.metadata.annotations or {}
        value = patch["metadata"]["annotations"][ops.MAINTENANCE_KEY]
        if value is None:
            annotations.pop(ops.MAINTENANCE_KEY, None)
        else:
            annotations[ops.MAINTENANCE_KEY] = value
        self.target.metadata.annotations = annotations
        self.target.metadata.resource_version = str(int(self.target.metadata.resource_version) + 1)

    def create_namespaced_pod_eviction(self, name, namespace, body, **kwargs):
        assert body.api_version == "policy/v1"
        if self.pdb_blocked:
            raise ApiException(status=429, reason="PDB")
        old = next(
            p for p in self.pods if p.metadata.name == name and p.metadata.namespace == namespace
        )
        assert body.delete_options.preconditions.uid == old.metadata.uid
        self.pods.remove(old)
        replacement = copy.deepcopy(old)
        replacement.metadata.uid += "-new"
        replacement.spec.node_name = "worker-2"
        replacement.status.conditions[0].status = "True" if self.replace_ready else "False"
        self.pods.append(replacement)
        self.actions.append("evict")


@pytest.fixture
def setup(monkeypatch):
    core = FakeCore()
    entry = {
        "host": "10.0.0.1",
        "user": "operator",
        "services": ["kubelet"],
        "auto_restart_services": ["kubelet"],
        "gpu_expected": 1,
    }
    monkeypatch.setattr(ops, "_inventory", lambda name: entry)
    monkeypatch.setattr(ops.time, "sleep", lambda seconds: None)
    ticks = iter(range(10000))
    monkeypatch.setattr(ops.time, "monotonic", lambda: next(ticks))

    def checks(entry, expected):
        boot = core.target.status.node_info.boot_id
        return {
            "status": "OK",
            "boot_id": boot,
            "services": {"kubelet": {"active": True, "returncode": 0, "output": "active"}},
            "gpu": {"status": "healthy" if boot == BOOT_B else "unhealthy", "count": 1},
        }

    monkeypatch.setattr(ops, "_host_checks", checks)

    def ssh(entry, command):
        if command[-1] == "reboot":
            core.actions.append("reboot")
            core.target.status.node_info.boot_id = BOOT_B
        return {"returncode": 0, "output": ""}

    ssh_mock = Mock(side_effect=ssh)
    monkeypatch.setattr(ops, "_ssh", ssh_mock)
    return core, ops.NodeOperations(core), ssh_mock


def reboot(tool, **overrides):
    args = {
        "plan": False,
        "confirm": True,
        "checkpoint": True,
        "notified": True,
        "reason": "GPU unavailable after repair",
        "timeout": 20,
        "approved_workload_uids": ["train-uid"],
    }
    args.update(overrides)
    return tool.reboot("worker-1", **args)


def test_plan_is_read_only_and_reports_checkpoint(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    result = reboot(tool, plan=True)
    assert result["status"] == "PLAN"
    assert result["affected_work"][0]["uid"] == "train-uid"
    assert "checkpoint" in result["checkpoint_reminder"]
    assert core.actions == []
    ssh.assert_not_called()


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"confirm": False}, "explicit_reboot_confirmation_and_reason_required"),
        ({"reason": ""}, "explicit_reboot_confirmation_and_reason_required"),
        (
            {"checkpoint": False},
            "user_notification_and_persistent_checkpoint_confirmation_required",
        ),
        ({"notified": False}, "user_notification_and_persistent_checkpoint_confirmation_required"),
        ({"approved_workload_uids": []}, "affected_workload_uids_require_explicit_review"),
    ],
)
def test_approval_guards(setup, overrides, reason):
    core, tool, ssh = setup
    core.pods = [pod()]
    result = reboot(tool, **overrides)
    assert result["reason"] == reason
    assert core.actions == []
    ssh.assert_not_called()


@pytest.mark.parametrize(
    "volume",
    [
        client.V1Volume(name="scratch", empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name="local", host_path=client.V1HostPathVolumeSource(path="/data")),
    ],
)
def test_local_data_blocks_before_cordon(setup, volume):
    core, tool, ssh = setup
    work = pod()
    work.spec.volumes = [volume]
    core.pods = [work]
    result = reboot(tool)
    assert result["reason"] == "preflight_blocked"
    assert any(b["reason"] == "node_local_or_ephemeral_data" for b in result["blockers"])
    assert core.actions == []


def test_local_pv_blocks(setup):
    core, tool, ssh = setup
    work = pod()
    work.spec.volumes = [
        client.V1Volume(
            name="data",
            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                claim_name="workspace"
            ),
        )
    ]
    core.pods = [work]
    core.read_namespaced_persistent_volume_claim = Mock(
        return_value=SimpleNamespace(spec=SimpleNamespace(volume_name="pv"))
    )
    core.read_persistent_volume = Mock(
        return_value=SimpleNamespace(
            spec=SimpleNamespace(local=object(), host_path=None, node_affinity=None)
        )
    )
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert core.actions == []


def test_unmanaged_pod_blocks(setup):
    core, tool, ssh = setup
    work = pod()
    work.metadata.owner_references = []
    core.pods = [work]
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert core.actions == []


def test_control_plane_blocks(setup):
    core, tool, ssh = setup
    core.target.metadata.labels = {"node-role.kubernetes.io/control-plane": ""}
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert core.actions == []


def test_pdb_failure_keeps_cordon_and_never_reboots(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    core.pdb_blocked = True
    result = reboot(tool, timeout=2)
    assert result["status"] == "FAIL"
    assert "Drain timed out" in result["reason"]
    assert core.target.spec.unschedulable
    assert ops.MAINTENANCE_KEY in core.target.metadata.annotations
    assert result["recovery_tool"] == "repair.node_resume"
    ssh.assert_not_called()


def test_replacements_must_be_ready(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    core.replace_ready = False
    result = reboot(tool, timeout=3)
    assert result["status"] == "FAIL"
    assert "Replacement Pods" in result["reason"]
    assert core.target.spec.unschedulable
    ssh.assert_not_called()


def test_successful_maintenance_order(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    result = reboot(tool)
    assert result["status"] == "OK"
    assert core.actions == ["cordon", "evict", "reboot", "uncordon"]
    assert not core.target.spec.unschedulable
    assert ops.MAINTENANCE_KEY not in core.target.metadata.annotations


def test_original_cordon_is_preserved(setup):
    core, tool, ssh = setup
    core.target.spec.unschedulable = True
    assert reboot(tool)["status"] == "OK"
    assert core.target.spec.unschedulable
    assert "uncordon" not in core.actions


def test_ssh_success_without_new_boot_id_cannot_uncordon(setup):
    core, tool, ssh = setup
    ssh.side_effect = None
    ssh.return_value = {"returncode": 0, "output": ""}
    result = reboot(tool, timeout=3)
    assert result["status"] == "FAIL"
    assert core.target.spec.unschedulable
    assert "uncordon" not in core.actions


def test_disconnect_with_verified_new_boot_succeeds(setup):
    core, tool, ssh = setup

    def disconnect(entry, command):
        core.target.status.node_info.boot_id = BOOT_B
        return {"returncode": 255, "output": ""}

    ssh.side_effect = disconnect
    assert reboot(tool)["status"] == "OK"


def test_healthy_node_does_not_need_reboot(setup):
    core, tool, ssh = setup
    core.target.status.node_info.boot_id = BOOT_B
    assert reboot(tool)["reason"] == "no_unhealthy_evidence_reboot_not_needed"
    assert core.actions == []


def test_host_node_identity_mismatch_blocks(setup, monkeypatch):
    core, tool, ssh = setup
    original = ops._host_checks
    monkeypatch.setattr(ops, "_host_checks", lambda e, n: {**original(e, n), "boot_id": BOOT_B})
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert core.actions == []


def test_failed_maintenance_can_resume_after_health_recovers(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    core.pdb_blocked = True
    assert reboot(tool, timeout=2)["status"] == "FAIL"
    core.target.status.node_info.boot_id = BOOT_B
    assert tool.resume("worker-1", plan=True, confirm=False)["status"] == "PLAN"
    assert core.target.spec.unschedulable
    assert tool.resume("worker-1", plan=False, confirm=True)["status"] == "OK"
    assert not core.target.spec.unschedulable


def test_resume_does_not_overrule_active_maintenance_lease(setup):
    core, tool, ssh = setup
    core.target.status.node_info.boot_id = BOOT_B
    state = {
        "operation_id": "active",
        "node_uid": core.target.metadata.uid,
        "initial_boot_id": BOOT_A,
        "restore_schedulable": True,
        "stage": "reboot_requested",
        "lease_expires_at": ops.time.time() + 100,
    }
    core.target.metadata.annotations = {ops.MAINTENANCE_KEY: json.dumps(state)}
    result = tool.resume("worker-1", plan=False, confirm=True)
    assert result["reason"] == "maintenance_operation_lease_still_active"
    assert core.actions == []


def test_resource_version_conflict_does_not_reboot(setup):
    core, tool, ssh = setup
    core.conflict = True
    assert reboot(tool)["status"] == "FAIL"
    assert core.actions == []
    ssh.assert_not_called()


def _manual_reboot_setup(core, monkeypatch, ssh):
    """A healthy Node that comes back with a new boot ID after the SSH reboot."""
    core.target.status.node_info.boot_id = BOOT_B

    def checks(entry, expected):
        return {
            "status": "OK",
            "boot_id": core.target.status.node_info.boot_id,
            "services": {"kubelet": {"active": True, "returncode": 0, "output": "active"}},
            "gpu": {"status": "healthy", "count": 1},
        }

    monkeypatch.setattr(ops, "_host_checks", checks)

    def ssh_reboot(entry, command):
        core.actions.append("reboot")
        core.target.status.node_info.boot_id = BOOT_A
        return {"returncode": 0, "output": ""}

    ssh.side_effect = ssh_reboot


def test_unrelated_node_updates_are_retried_not_fatal(setup, monkeypatch):
    # Seen on k3s 2026-12-10: the Node changed between reading it and writing stage=drained,
    # the 409 aborted the reboot and left the Node cordoned.
    core, tool, ssh = setup
    _manual_reboot_setup(core, monkeypatch, ssh)
    touch = lambda node: None  # noqa: E731 - only the resourceVersion moves
    core.interleave = [touch, None, touch, touch, None]  # one 409 on cordon, two on stage=drained
    result = reboot(tool, approved_workload_uids=[], require_unhealthy=False)
    assert result["status"] == "OK", result
    assert core.actions == ["cordon", "reboot", "uncordon"]
    assert ops.MAINTENANCE_KEY not in (core.target.metadata.annotations or {})


def test_conflict_retry_never_overwrites_another_operation(setup, monkeypatch):
    core, tool, ssh = setup
    _manual_reboot_setup(core, monkeypatch, ssh)
    other = json.dumps({"operation_id": "someone-else", "stage": "cordoned"})

    def take_over(node):
        node.metadata.annotations = {**(node.metadata.annotations or {}), ops.MAINTENANCE_KEY: other}

    core.interleave = [None, take_over]  # another operation wins the race at stage=drained
    result = reboot(tool, approved_workload_uids=[], require_unhealthy=False)
    assert result["status"] == "FAIL" and "ownership changed" in result["reason"]
    assert core.target.metadata.annotations[ops.MAINTENANCE_KEY] == other
    assert "reboot" not in core.actions
    ssh.assert_not_called()


def test_runtime_restart_is_blocked_by_user_work(setup, monkeypatch):
    core, tool, ssh = setup
    core.pods = [pod()]
    original = ops._host_checks

    def checks(e, n):
        result = original(e, n)
        result["services"]["kubelet"] = {"active": False, "returncode": 3, "output": "failed"}
        return result

    monkeypatch.setattr(ops, "_host_checks", checks)
    result = tool.auto_repair("worker-1", plan=False, timeout=1)
    assert result["blocked_actions"][0]["reason"] == "active_user_work"
    ssh.assert_not_called()


def test_gpu_plugin_repair_is_scoped_and_uses_eviction(setup):
    core, tool, ssh = setup
    plugin = pod(name="plugin", namespace="kube-system", owner_kind="DaemonSet", ready=False)
    plugin.metadata.labels = {"app": "nvidia-device-plugin-daemonset"}
    user = pod(ready=False)
    core.pods = [plugin, user]
    result = tool.auto_repair("worker-1", plan=False, timeout=1)
    assert len(result["actions"]) == 1
    assert result["actions"][0]["pod"] == "plugin"
    assert user in core.pods
    assert core.actions == ["evict"]


def test_missing_inventory_produces_partial_diagnosis(setup, monkeypatch):
    core, tool, ssh = setup
    core.target.status.capacity = {}
    core.target.status.allocatable = {}
    monkeypatch.setattr(ops, "_inventory", lambda name: None)
    monkeypatch.setattr(ops, "_host_checks", lambda e, n: {"status": "unavailable"})
    assert tool.diagnose("worker-1")["result"] == "incomplete"
    assert not tool.preflight("worker-1")["eligible"]


def test_invalid_target_never_loads_kubeconfig():
    factory = Mock()
    assert ops.run_operation(factory, "diagnose", "worker; reboot")["status"] == "FAIL"
    factory.assert_not_called()


def test_api_errors_are_structured():
    factory = Mock(side_effect=ApiException(status=403, reason="Forbidden"))
    result = ops.run_operation(factory, "diagnose", "worker-1")
    assert result["status"] == "FAIL"
    assert result["error"]["status"] == 403


@pytest.mark.parametrize("operation", ["diagnose", "preflight", "auto_repair", "reboot", "resume"])
def test_missing_kubernetes_configuration_is_structured(operation):
    factory = Mock(side_effect=ConfigException("private credentials must not be included"))
    result = ops.run_operation(factory, operation, "worker-1")
    assert result["status"] == "FAIL"
    assert result["reason"] == "kubernetes_configuration_unavailable"
    assert result["actions"] == []
    assert "opencode.json" in result["next_step"]
    assert "private credentials" not in json.dumps(result)


def test_inventory_rejects_shell_input(tmp_path, monkeypatch):
    config = tmp_path / "nodes.json"
    config.write_text(json.dumps({"worker-1": {"host": "host; reboot", "user": "ops"}}))
    monkeypatch.setenv("KUBEFLOW_MCP_NODE_CONFIG", str(config))
    with pytest.raises(ValueError, match="Invalid inventory host"):
        ops._inventory("worker-1")


def test_daemonset_disk_data_survives_but_memory_data_blocks(setup):
    core, tool, _ = setup
    agent = pod("agent", owner_kind="DaemonSet")
    agent.spec.volumes = [
        client.V1Volume(name="scratch", empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name="host", host_path=client.V1HostPathVolumeSource(path="/var/lib/agent")),
    ]
    core.pods = [agent]
    assert tool.preflight("worker-1")["blockers"] == []
    agent.spec.volumes.append(
        client.V1Volume(name="shm", empty_dir=client.V1EmptyDirVolumeSource(medium="Memory"))
    )
    assert tool.preflight("worker-1")["blockers"] == [
        {"target": "students/agent", "reason": "node_local_or_ephemeral_data", "volumes": ["shm"],
         "uid": "agent-uid", "acknowledgeable": True}
    ]
    assert reboot(tool, approved_workload_uids=["agent-uid"])["reason"] == "preflight_blocked"
    assert core.actions == []


def test_local_data_is_one_blocker_per_pod(setup):
    core, tool, _ = setup
    work = pod()
    work.spec.volumes = [
        client.V1Volume(name="istio-data", empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name="istio-envoy", empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name="cache", host_path=client.V1HostPathVolumeSource(path="/cache")),
    ]
    core.pods = [work]
    assert tool.preflight("worker-1")["blockers"] == [
        {
            "target": "students/train",
            "reason": "node_local_or_ephemeral_data",
            "volumes": ["istio-data", "istio-envoy", "cache"],
            "uid": "train-uid",
            "acknowledgeable": False,  # the hostPath "cache" stays on this host
        }
    ]


def test_acknowledged_scratch_data_lets_the_reboot_run(setup):
    core, tool, ssh = setup
    work = pod()
    work.spec.volumes = [
        client.V1Volume(name="certs", empty_dir=client.V1EmptyDirVolumeSource(medium="Memory")),
        client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource()),
    ]
    core.pods = [work]
    report = tool.preflight("worker-1")
    assert [b["acknowledgeable"] for b in report["blockers"]] == [True] and not report["eligible"]
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert reboot(tool, acknowledged_local_data_uids=["someone-else"])["reason"] == "preflight_blocked"
    assert core.actions == []

    acked = tool.preflight("worker-1", ["train-uid"])
    assert acked["eligible"] and acked["blockers"] == []
    assert acked["acknowledged_local_data"][0]["target"] == "students/train"
    result = reboot(tool, acknowledged_local_data_uids=["train-uid"])
    assert result["status"] == "OK" and core.actions == ["cordon", "evict", "reboot", "uncordon"]


def test_hostpath_data_cannot_be_acknowledged_away(setup):
    core, tool, _ = setup
    work = pod()
    work.spec.volumes = [client.V1Volume(name="data", host_path=client.V1HostPathVolumeSource(path="/data"))]
    core.pods = [work]
    report = tool.preflight("worker-1", ["train-uid"])
    assert not report["eligible"] and report["acknowledged_local_data"] == []
    assert reboot(tool, acknowledged_local_data_uids=["train-uid"])["reason"] == "preflight_blocked"
    assert core.actions == []


def test_missing_node_boot_id_blocks_without_crashing(setup, monkeypatch):
    core, tool, _ = setup
    host = ops._host_checks({}, 1)
    monkeypatch.setattr(ops, "_host_checks", lambda entry, expected: host)
    core.target.status.node_info = None
    assert reboot(tool)["reason"] == "preflight_blocked"
    assert core.actions == []


def test_real_host_probe_uses_fixed_read_only_commands(monkeypatch):
    def ssh(entry, command):
        if command[0] == "cat":
            return {"returncode": 0, "output": BOOT_A}
        if command[0] == "systemctl":
            return {"returncode": 0, "output": "active"}
        assert command == ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"]
        return {"returncode": 0, "output": "GPU-one\nGPU-two"}

    mocked = Mock(side_effect=ssh)
    monkeypatch.setattr(ops, "_ssh", mocked)
    result = ops._host_checks({"services": ["kubelet"]}, 2)
    assert result["gpu"]["status"] == "healthy"
    assert result["gpu"]["count"] == 2
    assert result["boot_id"] == BOOT_A
    assert all("sudo" not in call.args[1] for call in mocked.call_args_list)


def test_ssh_preserves_host_verification_and_does_not_use_local_shell(monkeypatch):
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="active\n"))
    monkeypatch.setattr(ops.subprocess, "run", runner)
    assert (
        ops._ssh({"user": "ops", "host": "192.0.2.10"}, ["systemctl", "is-active", "kubelet"])[
            "returncode"
        ]
        == 0
    )
    args = runner.call_args.args[0]
    assert "StrictHostKeyChecking=yes" in args
    assert "BatchMode=yes" in args
    assert args[-1] == "systemctl is-active kubelet"
    assert not runner.call_args.kwargs.get("shell", False)


NOW = datetime.now(timezone.utc)


def node_event(reason, minutes_ago, count=1, first_days_ago=None):
    first = NOW - timedelta(days=first_days_ago) if first_days_ago else None
    return client.CoreV1Event(
        metadata=client.V1ObjectMeta(name=f"{reason}-{minutes_ago}", namespace="default"),
        involved_object=client.V1ObjectReference(kind="Node", name="worker-1"),
        reason=reason,
        message=f"Node worker-1 status is now: {reason}",
        type="Normal",
        count=count,
        first_timestamp=first,
        last_timestamp=NOW - timedelta(minutes=minutes_ago),
    )


def flapping_events():
    return [node_event("NodeReady", 5), node_event("NodeNotReady", 50, count=2),
            node_event("NodeNotReady", 20), node_event("NodeReady", 40)]


def test_events_are_sorted_with_time_and_count(setup):
    core, tool, ssh = setup
    core.events = flapping_events()
    core.target.status.conditions[0].last_transition_time = NOW - timedelta(minutes=5)
    findings = tool.diagnose("worker-1")["findings"]
    assert [e["reason"] for e in findings["events"]] == [
        "NodeNotReady", "NodeReady", "NodeNotReady", "NodeReady"]
    assert findings["events"][0]["count"] == 2 and findings["events"][0]["last_time"]
    assert findings["conditions"][0]["last_transition_time"] == (NOW - timedelta(minutes=5)).isoformat()
    assert findings["ready_history"]["not_ready_occurrences"] == 3


def test_flapping_is_a_history_signal_not_a_cause(setup):
    core, tool, ssh = setup
    core.target.status.node_info.boot_id = BOOT_B  # host probe healthy in this fixture
    baseline = tool.diagnose("worker-1")
    core.events = flapping_events()
    report = tool.diagnose("worker-1")
    assert [s["signal"] for s in report["history_signals"]] == ["node_ready_flapping"]
    assert "NodeNotReady 3 次" in report["history_signals"][0]["detail"]
    assert "平均每天" not in report["history_signals"][0]["detail"]  # under a day: no rate
    # Must not change the verdict the repair/verification flow depends on.
    assert report["suspected_causes"] == baseline["suspected_causes"] == []
    assert report["result"] == baseline["result"] == "healthy"


def test_long_running_flapping_reports_since_and_daily_rate(setup):
    # Shape of the live gpu-worker-1 evidence: one event series updated for weeks.
    core, tool, ssh = setup
    core.events = [node_event("NodeReady", 3, count=6382, first_days_ago=28),
                   node_event("NodeNotReady", 1, count=6382, first_days_ago=28)]
    report = tool.diagnose("worker-1")
    history = report["findings"]["ready_history"]
    assert history["not_ready_occurrences"] == 6382
    assert history["not_ready_per_day"] == pytest.approx(6382 / 28, abs=0.2)
    assert history["not_ready_first_time"].startswith((NOW - timedelta(days=28)).date().isoformat())
    detail = report["history_signals"][0]["detail"]
    assert "6382 次" in detail and "平均每天 227.9 次" in detail


def test_recent_recovery_signal(setup):
    core, tool, ssh = setup
    core.events = [node_event("NodeNotReady", 25), node_event("NodeReady", 10)]
    core.target.status.conditions[0].last_transition_time = NOW - timedelta(minutes=10)
    signals = tool.diagnose("worker-1")["history_signals"]
    assert [s["signal"] for s in signals] == ["recently_recovered_from_not_ready"]


def test_flapping_history_does_not_block_reboot_verification(setup):
    core, tool, ssh = setup
    core.pods = [pod()]
    core.events = flapping_events()
    result = reboot(tool)
    assert result["status"] == "OK"
    assert core.actions == ["cordon", "evict", "reboot", "uncordon"]


def test_pods_stuck_starting_on_node(setup):
    core, tool, ssh = setup
    old = NOW - timedelta(minutes=20)
    stuck = []
    for name in ("a", "b"):
        item = pod(name=name)
        item.metadata.creation_timestamp = old
        item.status.phase = "Pending"
        stuck.append(item)
    creating = pod(name="c")
    creating.metadata.creation_timestamp = old
    creating.status.container_statuses = [client.V1ContainerStatus(
        name="c", image="i", image_id="", ready=False, restart_count=0,
        state=client.V1ContainerState(waiting=client.V1ContainerStateWaiting(reason="ContainerCreating")))]
    fresh = pod(name="new")
    fresh.metadata.creation_timestamp = NOW - timedelta(minutes=1)
    fresh.status.phase = "Pending"
    core.pods = stuck + [creating, fresh, pod(name="ok")]
    report = tool.diagnose("worker-1")
    group = report["findings"]["pods_not_starting"]
    assert [p["name"] for p in group["items"]] == ["a", "b", "c"]
    assert group["total"] == 3 and group["by_namespace"] == {"students": 3}
    assert group["items"][2]["waiting_reasons"] == ["ContainerCreating"]
    assert "pods_stuck_starting_on_node" in [s["signal"] for s in report["history_signals"]]
    pods = {p["name"]: p for p in report["findings"]["pods"]}
    assert pods["c"]["waiting_reasons"] == ["ContainerCreating"]


def test_pods_stuck_terminating_are_reported_separately(setup):
    # Shape of live gpu-worker-1: many deleted pods that never finish, plus a few ancient ones.
    core, tool, ssh = setup
    items = []
    for i in range(25):
        item = pod(name=f"pull-{i}", namespace="pullimage")
        item.metadata.creation_timestamp = NOW - timedelta(minutes=30)
        item.metadata.deletion_timestamp = NOW - timedelta(minutes=10 + i)
        item.status.phase = "Pending"
        items.append(item)
    ancient = pod(name="old", namespace="student-a")
    ancient.metadata.creation_timestamp = NOW - timedelta(days=76)
    ancient.metadata.deletion_timestamp = NOW - timedelta(days=76)
    just_deleted = pod(name="fresh-delete")
    just_deleted.metadata.creation_timestamp = NOW - timedelta(hours=1)
    just_deleted.metadata.deletion_timestamp = NOW - timedelta(minutes=1)
    core.pods = items + [ancient, just_deleted]
    report = tool.diagnose("worker-1")
    group = report["findings"]["pods_stuck_terminating"]
    assert group["total"] == 26 and len(group["items"]) == ops.POD_LIST_LIMIT
    assert group["by_namespace"] == {"pullimage": 25, "student-a": 1}
    assert group["items"][0]["name"] == "old"  # longest first
    assert report["findings"]["pods_not_starting"]["total"] == 0  # deleting pods not double-counted
    signal = next(s for s in report["history_signals"] if s["signal"] == "pods_stuck_terminating_on_node")
    assert "26 個 Pod" in signal["detail"] and "最久 76 天" in signal["detail"] and "pullimage 25 個" in signal["detail"]
    assert report["suspected_causes"] == tool.diagnose("worker-1")["suspected_causes"]


def test_manual_reboot_of_healthy_node_reports_progress(setup, monkeypatch):
    core, tool, ssh = setup
    core.target.status.node_info.boot_id = BOOT_B
    stages = []

    def checks(entry, expected):
        return {
            "status": "OK",
            "boot_id": core.target.status.node_info.boot_id,
            "services": {"kubelet": {"active": True, "returncode": 0, "output": "active"}},
            "gpu": {"status": "healthy", "count": 1},
        }

    monkeypatch.setattr(ops, "_host_checks", checks)

    def ssh_reboot(entry, command):
        core.actions.append("reboot")
        core.target.status.node_info.boot_id = BOOT_A
        return {"returncode": 0, "output": ""}

    ssh.side_effect = ssh_reboot
    result = reboot(tool, approved_workload_uids=[], require_unhealthy=False, progress=stages.append)
    assert result["status"] == "OK"
    assert core.actions == ["cordon", "reboot", "uncordon"]
    assert stages == ["cordon", "drain", "wait_replacements", "reboot", "wait_ready", "uncordon"]


def test_host_probe_failure_keeps_ssh_target_and_reason(monkeypatch):
    monkeypatch.setattr(
        ops, "_ssh", lambda entry, command: {"returncode": 255, "output": "", "error": "ssh_unavailable_or_timeout"}
    )
    result = ops._host_checks({"user": "nodeops", "host": "198.51.100.27", "services": []}, 0)
    assert result["status"] == "unavailable" and result["boot_id"] is None
    assert result["ssh_target"] == "nodeops@198.51.100.27"
    assert result["reason"] == "ssh_unavailable_or_timeout"


def test_istio_injected_scratch_is_not_user_data_but_only_by_its_record(setup):
    core, tool, _ = setup
    work = pod()
    work.metadata.annotations = {"sidecar.istio.io/status": json.dumps(
        {"volumes": ["istio-envoy", "istio-data", "workload-socket", "cache"]})}
    work.spec.volumes = [
        client.V1Volume(name="istio-envoy", empty_dir=client.V1EmptyDirVolumeSource(medium="Memory")),
        client.V1Volume(name="istio-data", empty_dir=client.V1EmptyDirVolumeSource()),
        client.V1Volume(name="workload-socket", empty_dir=client.V1EmptyDirVolumeSource()),
        # Listed by the record but a hostPath: never waved through.
        client.V1Volume(name="cache", host_path=client.V1HostPathVolumeSource(path="/cache")),
        # Not listed: the user's own scratch still counts.
        client.V1Volume(name="scratch", empty_dir=client.V1EmptyDirVolumeSource()),
    ]
    core.pods = [work]
    [blocker] = tool.preflight("worker-1")["blockers"]
    assert blocker["volumes"] == ["cache", "scratch"] and blocker["acknowledgeable"] is False
    work.spec.volumes = work.spec.volumes[:3]
    assert tool.preflight("worker-1")["blockers"] == []
    work.metadata.annotations["sidecar.istio.io/status"] = "not json"
    assert tool.preflight("worker-1")["blockers"][0]["volumes"] == ["istio-envoy", "istio-data", "workload-socket"]
