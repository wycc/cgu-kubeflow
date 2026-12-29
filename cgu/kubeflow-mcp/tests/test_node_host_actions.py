"""Host check and clearing a maintenance record: web -> executor -> real node_ops on a fake cluster."""

import json
import threading
from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException

from kubeflow_mcp import node_ops
from kubeflow_mcp.node_health import management, power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster
from test_node_health_power import DownClient, InProcessClient
from test_node_ops import BOOT_A, BOOT_B, FakeCore

RECORD = {
    "operation_id": "35e6a8f1-7895-45fb-877d-0415cc53b4f4", "node_uid": "worker-1-uid",
    "initial_boot_id": BOOT_A, "restore_schedulable": True, "stage": "reboot_requested", "lease_expires_at": 0,
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    core = FakeCore()
    core.target.status.node_info.boot_id = BOOT_B  # it did reboot
    core.target.spec.unschedulable = True
    core.target.metadata.annotations = {node_ops.MAINTENANCE_KEY: json.dumps(RECORD)}
    entry = {"host": "10.0.0.1", "user": "nodeops", "services": ["kubelet", "docker"],
             "auto_restart_services": [], "gpu_expected": 1}
    monkeypatch.setattr(node_ops, "_inventory", lambda name: entry)
    host = {"up": True, "docker": "active", "commands": []}

    def ssh(entry, command):
        host["commands"].append(command)
        if not host["up"]:
            return {"returncode": 255, "output": "", "error": "ssh_unavailable_or_timeout"}
        if command[0] == "cat":
            return {"returncode": 0, "output": BOOT_B}
        if command[0] == "nvidia-smi":
            return {"returncode": 0, "output": "GPU-secret-uuid"}
        state = host["docker"] if command[-1] == "docker" else "active"
        return {"returncode": 0 if state == "active" else 3, "output": state}

    monkeypatch.setattr(node_ops, "_ssh", ssh)
    executor = power_executor.Executor(lambda: core, ["worker-1"], run_operation=node_ops.run_operation)
    source = FakeSource(cluster(("worker-1", "True"), ("worker-2", "True")))
    tools = web.AdminTools.build(source, audit=management.AuditLog(), executor=InProcessClient(executor))
    httpd = web.serve(source, ReportStore(str(tmp_path / "r")), "127.0.0.1", 0, None, SECRET, admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield SimpleNamespace(core=core, host=host, executor=executor, tools=tools, httpd=httpd)
    httpd.shutdown()
    httpd.server_close()


def post(env, what, body=None, **kw):
    return call(env.httpd, "POST", f"/api/nodes/worker-1/{what}", body=body or {}, **kw)


def resume(env, **overrides):
    return post(env, "resume", {"reason": "已確認主機正常", "confirm": True,
                                "operation_id": RECORD["operation_id"], **overrides})


def unchanged(env):
    return (env.core.actions == [] and env.core.target.spec.unschedulable
            and json.loads(env.core.target.metadata.annotations[node_ops.MAINTENANCE_KEY]) == RECORD)


def test_host_check_shows_services_and_gpu_and_changes_nothing(env):
    env.host["docker"] = "failed"
    response, body = post(env, "host-check")
    assert response.status == 200
    assert body["host"]["services"] == {"kubelet": True, "docker": False}
    assert body["host"]["gpu"] == {"status": "healthy", "count": 1, "expected": 1}
    assert body["host"]["ssh_target"] == "nodeops@10.0.0.1"
    assert BOOT_B not in json.dumps(body) and "secret-uuid" not in json.dumps(body)
    assert not any("sudo" in c for c in env.host["commands"]) and unchanged(env)
    assert env.tools.audit.recent()[0]["event"] == "host_check"


def test_unreachable_host_is_reported_as_unknown_not_broken(env):
    env.host["up"] = False
    _, body = post(env, "host-check")
    assert body["host"]["status"] == "unavailable" and body["host"]["reason"] == "ssh_unavailable_or_timeout"
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert plan["healthy"] is False and any("SSH 連不到主機" in b for b in plan["blockers"])
    response, body = resume(env)
    assert response.status == 409 and "還沒恢復正常" in body["detail"] and unchanged(env)


def test_resume_clears_the_reviewed_record_once(env):
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert plan["blockers"] == [] and plan["operation_id"] == RECORD["operation_id"] and unchanged(env)
    response, body = resume(env)
    assert response.status == 200 and body["actions"] == ["uncordon"]
    assert node_ops.MAINTENANCE_KEY not in env.core.target.metadata.annotations
    assert env.core.actions == ["uncordon"]
    assert not any("sudo" in c for c in env.host["commands"])
    row = env.tools.audit.recent()[0]
    assert (row["event"], row["result"], row["user"]) == ("maintenance_resume", "ok", ADMIN)
    response, body = resume(env)
    assert response.status == 409 and "沒有維護紀錄" in body["detail"]


@pytest.mark.parametrize("overrides,status", [
    ({"confirm": False}, 400), ({"confirm": "yes"}, 400), ({"reason": " "}, 400),
    ({"operation_id": None}, 409), ({"operation_id": "x; reboot"}, 409),
    ({"operation_id": "another-operation"}, 409),  # the record changed after the review
])
def test_resume_is_refused_without_confirmation_or_for_another_record(env, overrides, status):
    response, _ = resume(env, **overrides)
    assert response.status == status and unchanged(env)


def test_resume_waits_for_an_active_lease_and_keeps_an_original_cordon(env):
    record = {**RECORD, "lease_expires_at": node_ops.time.time() + 300, "restore_schedulable": False}
    env.core.target.metadata.annotations[node_ops.MAINTENANCE_KEY] = json.dumps(record)
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert any("還在進行" in b for b in plan["blockers"])
    assert resume(env)[0].status == 409 and env.core.actions == []
    env.core.target.metadata.annotations[node_ops.MAINTENANCE_KEY] = json.dumps({**record, "lease_expires_at": 0})
    response, body = resume(env)
    assert response.status == 200 and body["actions"] == ["preserve_original_cordon"]
    assert env.core.target.spec.unschedulable


def test_api_refusal_keeps_its_status(env, monkeypatch):
    def deny(**kwargs):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(env.core, "list_pod_for_all_namespaces", deny)
    response, body = post(env, "host-check")
    assert response.status == 409 and "HTTP 403" in body["detail"]
    assert resume(env)[0].status == 409 and unchanged(env)


def test_executor_refuses_while_rebooting_checking_or_for_other_nodes(env):
    request = {"op": "resume", "node": "worker-1", "user": ADMIN, "reason": "reviewed", "confirm": True,
               "operation_id": RECORD["operation_id"]}
    assert env.executor.handle({**request, "node": "worker-2"})["error"] == "node_not_allowed"
    assert env.executor.handle({**request, "confirm": 1})["error"] == "confirmation_required"
    assert env.executor.handle({**request, "user": ""})["error"] == "reason_and_user_required"
    env.executor._jobs["job-1"] = {"status": "running"}
    assert env.executor.handle(request)["error"] == "busy"
    env.executor._jobs.clear()
    with env.executor._check_lock:
        assert env.executor.handle({"op": "host_check", "node": "worker-1"})["error"] == "check_busy"
    assert unchanged(env)


def test_admin_only_and_missing_or_old_executor(env):
    for what in ("host-check", "resume"):
        assert post(env, what, user="node-health")[0].status == 403
    assert call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan", user="node-health")[0].status == 403
    assert call(env.httpd, "GET", "/api/nodes/worker-1/resume")[0].status == 404
    assert unchanged(env)
    power = env.tools.power
    power.executor = SimpleNamespace(call=lambda request: {"ok": False, "error": "unknown_op"})
    assert "舊版" in power.host_check("worker-1", ADMIN)[1]["detail"]
    power.executor = DownClient()
    status, body = power.resume("worker-1", ADMIN, "reviewed", True, RECORD["operation_id"])
    assert status == 502 and "不確定是否已經清除" in body["detail"]
    power.executor = None
    assert power.host_check("worker-1", ADMIN)[0] == 503


def test_resume_plan_says_the_node_is_not_ready_when_the_host_is_up(env):
    # Seen on k3s 2026-12-10: SSH worked, kubelet was down, and the dialog said the host check failed.
    from kubernetes import client

    env.core.target.status.conditions = [client.V1NodeCondition(type="Ready", status="Unknown")]
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert plan["healthy"] is False
    assert any("Node 還沒回到 Ready" in b for b in plan["blockers"])
    assert not any("SSH 連不到" in b for b in plan["blockers"])


def test_resume_plan_names_the_failed_check_when_the_host_looks_fine(env):
    # gpu-worker-1 2026-12-21: every card was green and the dialog only said the host check failed.
    key = "kubeflow-mcp/maintenance"
    annotations = env.core.target.metadata.annotations
    state = json.loads(annotations[key])
    state["resources"] = {"capacity": {"cpu": "9999"}}
    annotations[key] = json.dumps(state)
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert plan["healthy"] is False
    assert any("capacity cpu 低於維護前 9999" in b for b in plan["blockers"])
    assert not any("看下面的結果" in b for b in plan["blockers"])


def test_resume_marks_the_failed_run_as_recovered(env):
    power = env.tools.power
    failed = {"id": "op-failed", "node": "worker-1", "status": "failed", "action_label": "重啟",
              "mode": "ssh", "user": ADMIN, "finished_at": "2026-12-10T09:04:14+00:00", "steps": [],
              "result": "Node 保持 cordon"}
    with power._lock:
        power._ops[failed["id"]] = failed
        power._order.appendleft(failed["id"])
    response, _ = resume(env)
    assert response.status == 200
    latest = power.recent()[0]
    assert latest["id"] == "op-failed" and latest["status"] == "failed"
    assert latest["resolved"]["user"] == ADMIN and latest["resolved"]["at"]


def test_a_page_without_an_operator_is_told_before_filling_the_form(env):
    # The terminal-token page has no login, and the executor refuses work without an operator.
    blocked = env.tools.power.plan("worker-1", "reboot", user=None)
    assert "operator_required" in {b["code"] for b in blocked["blockers"]}
    signed_in = env.tools.power.plan("worker-1", "reboot", user=ADMIN)
    assert "operator_required" not in {b["code"] for b in signed_in["blockers"]}
    _, plan = call(env.httpd, "GET", "/api/nodes/worker-1/resume-plan")
    assert not any("沒有操作者" in b for b in plan["blockers"])
    assert any("沒有操作者" in b for b in env.tools.power.resume_plan("worker-1", None)[1]["blockers"])


def test_impact_says_a_pod_without_controller_is_gone_not_rebuilt():
    work = {"known": True, "items": [
        {"owner_kind": "ReplicaSet"}, {"owner_kind": "ReplicaSet"}, {"owner_kind": None},
    ]}
    lines = management._impact(work)
    assert lines[0].startswith("2 個工作會被驅逐，在其他 Node 重建")
    assert "1 個沒有控制器的 Pod 被趕走後不會重建" in lines[1]
    assert management.MOVE_SUMMARY["unmanaged_pod"]


def test_reminder_does_not_promise_a_rebuild_for_a_pod_without_controller():
    managed = management._affected_work_warning([{"owner_kind": "ReplicaSet"}])
    assert "會被終止並在其他節點重建" in managed["text"]
    bare = management._affected_work_warning([{"owner_kind": "ReplicaSet"}, {"owner_kind": None}])
    assert "沒有控制器的會直接消失" in bare["text"] and bare["code"] == "affected_work"
    daemon = management._affected_work_warning([{"owner_kind": None, "drain_exempt": True}])
    assert "直接消失" not in daemon["text"]
