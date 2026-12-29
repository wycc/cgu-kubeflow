"""Reboot failures end to end: FakeCore -> node_ops -> executor -> dashboard dialog and run record.

Each case checks that the dialog/record names the Node, the failed step and the reason, and
that a failed precheck changes nothing (no cordon, eviction, annotation or SSH reboot).
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from kubeflow_mcp import node_ops
from kubeflow_mcp.node_health import management, power_executor
from test_node_health_management import ADMIN, FakeSource, cluster, codes, wait_done
from test_node_health_power import InProcessClient
from test_node_ops import FakeCore, pod

SSH_TARGET = "nodeops@198.51.100.27"
# The record gpu-worker-1 still carries from the 11/12 run (lease released when it failed).
STALE = {
    "operation_id": "35e6a8f1-7895-45fb-877d-0415cc53b4f4",
    "node_uid": "worker-1-uid",
    "initial_boot_id": "499a08e2-79d4-4427-8fc6-42aa9dbf7056",
    "restore_schedulable": True,
    "stage": "reboot_requested",
    "lease_expires_at": 0,
}


class Core(FakeCore):
    """FakeCore whose Pod list can be refused like an RBAC 403."""

    def __init__(self):
        super().__init__()
        self.target.status.addresses = [client.V1NodeAddress(address="198.51.100.27", type="InternalIP")]
        self.deny_pods = False
        self.deny_when_cordoned = False
        self.allow_pod_lists = None  # refuse after this many successful lists
        self.pod_lists = 0

    def list_pod_for_all_namespaces(self, **kwargs):
        self.pod_lists += 1
        if (
            self.deny_pods
            or (self.deny_when_cordoned and self.target.spec.unschedulable)
            or (self.allow_pod_lists is not None and self.pod_lists > self.allow_pod_lists)
        ):
            raise ApiException(status=403, reason="Forbidden")
        return super().list_pod_for_all_namespaces(**kwargs)


@pytest.fixture
def chain(monkeypatch):
    core = Core()
    core.pods = [pod()]
    entry = {"host": "198.51.100.27", "user": "nodeops", "services": ["kubelet"],
             "auto_restart_services": [], "gpu_expected": 0}
    monkeypatch.setattr(node_ops, "_inventory", lambda name: entry)
    host = {"ok": True}

    def checks(entry, expected):
        if not host["ok"]:
            return {"status": "unavailable", "ssh_target": SSH_TARGET, "reason": "ssh_unavailable_or_timeout",
                    "boot_id": None, "services": {}, "gpu": {"status": "not_expected", "count": 0}}
        return {"status": "OK", "ssh_target": SSH_TARGET, "boot_id": core.target.status.node_info.boot_id,
                "services": {"kubelet": {"active": True, "returncode": 0, "output": "active"}},
                "gpu": {"status": "not_expected", "count": 0}}

    monkeypatch.setattr(node_ops, "_host_checks", checks)
    ssh = Mock(return_value={"returncode": 0, "output": ""})
    monkeypatch.setattr(node_ops, "_ssh", ssh)
    executor = power_executor.Executor(lambda: core, ["worker-1"], run_operation=node_ops.run_operation)
    report = cluster(("worker-1", "True"), ("worker-2", "True"))
    audit = management.AuditLog()
    power = management.PowerOperations(
        FakeSource(report).state, {}, audit, step_seconds=0, hostname="dashboard-host",
        executor=InProcessClient(executor), poll_seconds=0.01,
    )
    return SimpleNamespace(core=core, ssh=ssh, host=host, power=power, audit=audit, report=report,
                           executor=executor)


def start(chain):
    return chain.power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1",
                             checkpoint=True, notified=True, approved=["train-uid"])


def unchanged(chain):
    core = chain.core
    assert core.actions == []
    assert not core.target.spec.unschedulable
    assert node_ops.MAINTENANCE_KEY not in (core.target.metadata.annotations or {})
    assert not any(call.args[1][-1] == "reboot" for call in chain.ssh.call_args_list)


def test_existing_maintenance_record_is_named_and_not_mistaken_for_a_failed_query(chain):
    node = next(n for n in chain.report["nodes"] if n["name"] == "worker-1")
    node["maintenance"] = json.dumps(STALE)
    plan = chain.power.plan("worker-1", "reboot")
    text = next(b["text"] for b in plan["blockers"] if b["code"] == "maintenance_in_progress")
    assert "stage=reboot_requested" in text and "35e6a8f1" in text and "先前的執行" in text
    assert "repair.node_resume" in text
    # The work list was not queried at all: say so instead of "拿不到工作清單".
    assert plan["work"]["status"] == "not_checked" and "沒有向執行器查詢" in plan["work"]["detail"]
    assert chain.core.pod_lists == 0
    status, body = start(chain)
    assert status == 409 and body["error"] == "blocked"
    rejected = chain.audit.recent()[0]
    assert rejected["event"] == "power_rejected" and rejected["failed_step"] == "precheck"
    assert rejected["node"] == "worker-1" and "stage=reboot_requested" in rejected["detail"]
    assert chain.core.actions == [] and not chain.ssh.called


def test_annotation_newer_than_the_report_is_caught_by_the_executor(chain):
    chain.core.target.metadata.annotations = {node_ops.MAINTENANCE_KEY: json.dumps(STALE)}
    plan = chain.power.plan("worker-1", "reboot")
    assert "preflight_maintenance_in_progress" in codes(plan["blockers"])
    assert plan["work"]["status"] == "ok"  # the list itself was read fine


def test_pod_list_403_keeps_work_unknown_and_blocks_before_any_change(chain):
    chain.core.deny_pods = True
    plan = chain.power.plan("worker-1", "reboot")
    blocker = next(b for b in plan["blockers"] if b["code"] == "executor_preflight_failed")
    assert "worker-1" in blocker["text"] and "Pod 清單（pods list）查詢失敗：HTTP 403 Forbidden" in blocker["text"]
    assert blocker["failed_step"] == "precheck" and blocker["api_status"] == 403 and blocker["query"] == "pods"
    assert plan["work"]["known"] is False and plan["work"]["status"] == "query_failed"
    assert "HTTP 403" in plan["work"]["detail"] and "HTTP 403" in plan["impact"][0]
    assert start(chain)[0] == 409
    unchanged(chain)

    # The MCP tool says the same: unknown work, which query, which status.
    report = node_ops.run_operation(lambda: chain.core, "preflight", "worker-1")
    assert report["status"] == "FAIL" and report["failed_step"] == "precheck"
    assert report["affected_work"] is None and report["workloads_known"] is False
    assert report["error"] == {"query": "pods", "api_status": 403, "api_reason": "Forbidden"}
    assert report["blockers"][0]["reason"] == "workloads_unknown"


def test_pod_list_403_in_the_executor_reboot_is_recorded_on_the_run(chain):
    # The dialog's preflight (two target Pod lists and capacity snapshot) passes; the executor's own recheck is refused.
    chain.core.allow_pod_lists = 3
    status, op = start(chain)
    assert status == 202
    done = wait_done(chain.power, op["id"])
    assert done["status"] == "failed" and done["failed_step"] == "precheck"
    assert done["result"].startswith("worker-1 在「前置檢查」失敗")
    assert "HTTP 403" in done["result"] and "沒有 cordon、驅逐或重啟" in done["result"]
    assert [s["status"] for s in done["steps"]][:2] == ["failed", "pending"]
    finished = chain.audit.recent()[0]
    assert finished["failed_step"] == "precheck" and finished["api_status"] == 403 and finished["query"] == "pods"
    unchanged(chain)


def test_ssh_check_failure_shows_target_and_node_ip(chain):
    chain.host["ok"] = False
    plan = chain.power.plan("worker-1", "reboot")
    text = next(b["text"] for b in plan["blockers"] if b["code"] == "preflight_host_checks_unavailable")
    assert SSH_TARGET in text and "Node InternalIP 198.51.100.27" in text
    assert "ssh_unavailable_or_timeout" in text
    # Pods were listed: an SSH failure is not reported as an unknown work list.
    assert plan["work"]["known"] is True and plan["work"]["status"] == "ok"
    assert start(chain)[0] == 409
    unchanged(chain)


def test_failure_after_cordon_keeps_record_and_original_schedule_for_resume(chain):
    chain.core.deny_when_cordoned = True
    status, op = start(chain)
    assert status == 202
    done = wait_done(chain.power, op["id"])
    assert done["status"] == "failed" and done["failed_step"] == "cordon"
    assert done["result"].startswith("worker-1 在「cordon」失敗")
    assert "HTTP 403" in done["result"] and "maintenance 紀錄已保留" in done["result"]
    assert "恢復時會 uncordon" in done["result"] and "repair.node_resume" in done["result"]
    assert [s["status"] for s in done["steps"]][:3] == ["done", "failed", "pending"]
    core = chain.core
    assert core.actions == ["cordon"] and core.target.spec.unschedulable
    state = json.loads(core.target.metadata.annotations[node_ops.MAINTENANCE_KEY])
    assert state["stage"] == "cordoned" and state["restore_schedulable"] is True
    assert state["lease_expires_at"] == 0
    assert not any(call.args[1][-1] == "reboot" for call in chain.ssh.call_args_list)

    # While the Pod list is still refused, resume reports why and changes nothing.
    blocked = node_ops.run_operation(lambda: core, "resume", "worker-1", plan=False, confirm=True)
    assert blocked["status"] == "FAIL" and blocked["error"]["status"] == 403
    assert blocked["error"]["query"] == "pods" and core.target.spec.unschedulable
    # Once the permission is back, repair.node_resume restores the original schedule.
    core.deny_when_cordoned = False
    resumed = node_ops.run_operation(lambda: core, "resume", "worker-1", plan=False, confirm=True)
    assert resumed["status"] == "OK" and resumed["actions"] == [{"action": "uncordon"}]
    assert not core.target.spec.unschedulable
    assert node_ops.MAINTENANCE_KEY not in core.target.metadata.annotations
