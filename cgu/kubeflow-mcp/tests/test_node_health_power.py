"""Reboot executor and its use by the dashboard. Fakes only: no cluster, SSH or real Node."""

import json
import os
import tempfile
import threading

import pytest

from kubeflow_mcp.node_health import management, power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import (
    ADMIN,
    SECRET,
    FakeSource,
    call,
    cluster,
    codes,
    wait_done,
    with_roles,
)

WORK = {
    "namespace": "students",
    "name": "train",
    "uid": "train-uid",
    "phase": "Running",
    "ready": True,
    "owner": {"kind": "Job", "name": "trainer", "uid": "owner-uid"},
}


class FakeOps:
    """Stands in for node_ops.run_operation; reboot waits on `gate` so tests see it running."""

    def __init__(self):
        self.calls = []
        self.preflight = {
            "status": "OK",
            "eligible": True,
            "result": "healthy",
            "blockers": [],
            "affected_work": [WORK],
            "candidate_nodes": ["worker-2"],
            "findings": {"host": {"status": "OK", "boot_id": "secret-boot-id"}},
        }
        self.reboot_result = {"status": "OK", "result": "rebooted_and_verified"}
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self, factory, operation, node, **kwargs):
        self.calls.append((operation, node, kwargs))
        if operation == "preflight":
            return self.preflight
        for stage in power_executor.STAGES[1:]:
            kwargs["progress"](stage)
        self.gate.wait(5)
        return self.reboot_result


class InProcessClient:
    """ExecutorClient without the socket; requests and replies still go through JSON."""

    def __init__(self, executor):
        self.executor = executor

    def call(self, request):
        return json.loads(json.dumps(self.executor.handle(json.loads(json.dumps(request)))))


class DownClient:
    def call(self, request):
        raise power_executor.ExecutorError("重啟執行器無法連線：FileNotFoundError")


@pytest.fixture
def fake():
    fake = FakeOps()
    executor = power_executor.Executor(lambda: None, ["worker-1"], run_operation=fake)
    return fake, executor


def reboot_request(**overrides):
    request = {
        "op": "reboot", "node": "worker-1", "user": ADMIN, "reason": "kernel update",
        "checkpoint": True, "notified": True, "approved_workload_uids": ["train-uid"],
    }
    request.update(overrides)
    return request


def wait_job(executor, job_id):
    for _ in range(500):
        job = executor.handle({"op": "status", "job": job_id})["job"]
        if job["status"] != "running":
            return job
        threading.Event().wait(0.01)
    raise AssertionError("job did not finish")


# --- Executor -------------------------------------------------------------------


def test_executor_only_touches_allowed_nodes(fake):
    ops, executor = fake
    assert executor.handle({"op": "info"}) == {"ok": True, "allowed_nodes": ["worker-1"], "running": None, "notebook_stop": False}
    assert executor.handle({"op": "preflight", "node": "worker-2"})["error"] == "node_not_allowed"
    assert executor.handle({"op": "reboot", "node": "Bad;rm"})["error"] == "invalid_node"
    assert executor.handle({"op": "shell", "node": "worker-1"})["error"] == "unknown_op"
    assert executor.handle("reboot")["error"] == "bad_request"
    assert ops.calls == []
    with pytest.raises(ValueError):
        power_executor.Executor(lambda: None, ["Bad Name"], run_operation=ops)


def test_executor_preflight_returns_only_what_the_dialog_needs(fake):
    ops, executor = fake
    reply = executor.handle({"op": "preflight", "node": "worker-1"})
    assert reply["ok"] and reply["preflight"]["affected_work"] == [
        {"namespace": "students", "name": "train", "uid": "train-uid", "phase": "Running", "owner_kind": "Job"}
    ]
    assert "secret-boot-id" not in json.dumps(reply)
    ops.preflight = {"status": "FAIL", "reason": "kubernetes_api_error"}
    reply = executor.handle({"op": "preflight", "node": "worker-1"})
    assert {k: reply[k] for k in ("ok", "error", "detail")} == {
        "ok": False, "error": "preflight_failed", "detail": "kubernetes_api_error"
    }
    assert reply["failure"]["target"] == "worker-1" and reply["failure"]["failed_step"] == "precheck"


@pytest.mark.parametrize(
    "overrides,error",
    [
        ({"reason": "ok"}, "reason_and_user_required"),
        ({"user": ""}, "reason_and_user_required"),
        ({"approved_workload_uids": "train-uid"}, "invalid_approved_workload_uids"),
        ({"approved_workload_uids": ["bad uid; reboot"]}, "invalid_approved_workload_uids"),
    ],
)
def test_executor_validates_reboot_requests(fake, overrides, error):
    ops, executor = fake
    assert executor.handle(reboot_request(**overrides))["error"] == error
    assert ops.calls == []


def test_executor_runs_one_manual_reboot_at_a_time(fake):
    ops, executor = fake
    ops.gate.clear()
    reply = executor.handle(reboot_request())
    assert reply["ok"] and reply["job"]["status"] == "running"
    assert executor.handle(reboot_request())["error"] == "busy"
    ops.gate.set()
    job = wait_job(executor, reply["job"]["id"])
    assert job["status"] == "succeeded" and job["stage"] == "uncordon"
    operation, node, kwargs = ops.calls[0]
    assert (operation, node) == ("reboot", "worker-1")
    assert kwargs["plan"] is False and kwargs["confirm"] is True
    assert kwargs["require_unhealthy"] is False
    assert kwargs["approved_workload_uids"] == ["train-uid"]
    assert ADMIN in kwargs["reason"] and "kernel update" in kwargs["reason"]


def test_executor_only_waves_through_reviewed_scratch_data(fake):
    ops, executor = fake
    bad = executor.handle(reboot_request(acknowledged_local_data_uids=["other-uid"]))
    assert bad["error"] == "invalid_acknowledged_local_data_uids"
    assert executor.handle({"op": "preflight", "node": "worker-1",
                            "acknowledged_local_data_uids": ["bad uid"]})["error"] == "invalid_acknowledged_local_data_uids"
    assert ops.calls == []
    executor.handle({"op": "preflight", "node": "worker-1", "acknowledged_local_data_uids": ["train-uid"]})
    assert ops.calls[-1][2] == {"allow_notebook_stop": False, "allow_vm_stop": True, "acknowledged_local_data_uids": ["train-uid"]}
    reply = executor.handle(reboot_request(acknowledged_local_data_uids=["train-uid"]))
    wait_job(executor, reply["job"]["id"])
    assert ops.calls[-1][2]["acknowledged_local_data_uids"] == ["train-uid"]


def test_executor_socket_checks_the_peer_uid():
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = os.path.join(directory, "power.sock")
        executor = power_executor.Executor(lambda: None, ["worker-1"], run_operation=FakeOps())
        for allow_uid, allowed in ((os.getuid(), True), (os.getuid() + 1, False)):
            server = power_executor.make_server(executor, path, allow_uid)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            client = power_executor.ExecutorClient(path, timeout=5)
            try:
                if allowed:
                    assert client.call({"op": "info"})["allowed_nodes"] == ["worker-1"]
                else:
                    with pytest.raises(power_executor.ExecutorError):
                        client.call({"op": "info"})
            finally:
                server.shutdown()
                server.server_close()
        missing = power_executor.ExecutorClient(os.path.join(directory, "missing.sock"))
        with pytest.raises(power_executor.ExecutorError):
            missing.call({"op": "info"})


# --- Dashboard with the executor ------------------------------------------------


def power_ops(fake, report=None, audit=None, client=None):
    _, executor = fake
    source = FakeSource(report or cluster(("worker-1", "True"), ("worker-2", "True")))
    return management.PowerOperations(
        source.state, {}, audit or management.AuditLog(), step_seconds=0, hostname="dashboard-host",
        executor=client or InProcessClient(executor), poll_seconds=0.01,
    )


def test_reboot_plan_uses_the_executor_preflight(fake):
    ops, _ = fake
    power = power_ops(fake)
    assert power.modes == {"power_on": "dry-run", "shutdown": "dry-run", "reboot": "ssh"}
    plan = power.plan("worker-1", "reboot")
    assert plan["mode"] == "ssh" and not plan["blockers"]
    assert [s["id"] for s in plan["steps"]] == power_executor.STAGES
    assert plan["live"]["affected_work"][0]["uid"] == "train-uid"
    assert "affected_work" in codes(plan["warnings"])
    assert not {"workloads_unreviewed", "bmc_not_configured"} & codes(plan["warnings"])
    assert power.plan("worker-1", "shutdown")["mode"] == "dry-run"

    ops.preflight["blockers"] = [{
        "reason": "node_local_or_ephemeral_data", "target": "students/train",
        "volumes": ["istio-data", "istio-envoy", "cache", "shm", "tmp"],
    }]
    blocked = power.plan("worker-1", "reboot")
    text = next(b["text"] for b in blocked["blockers"] if b["code"] == "preflight_node_local_or_ephemeral_data")
    assert "emptyDir" in text and "students/train" in text
    assert "istio-data、istio-envoy、cache、shm 等 5 個" in text and "tmp" not in text
    assert "executor_node_not_allowed" in codes(power.plan("worker-2", "reboot")["blockers"])


def test_local_blockers_skip_the_executor(fake):
    ops, _ = fake
    report = with_roles(cluster(("cp-1", "True"), ("worker-1", "True")), "cp-1", ["control-plane"])
    plan = power_ops(fake, report).plan("cp-1", "reboot")
    assert "control_plane" in codes(plan["blockers"]) and plan["live"] is None
    assert ops.calls == []


def test_live_reboot_needs_acknowledgement_and_the_reviewed_workloads(fake):
    ops, _ = fake
    power = power_ops(fake)

    def start(**kw):
        return power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", **kw)

    status, body = start(approved=["train-uid"])
    assert status == 400 and body["error"] == "ack_required"
    status, body = start(checkpoint=True, notified=True, approved=[])
    assert status == 409 and body["error"] == "workloads_changed"
    assert [c[0] for c in ops.calls] == ["preflight", "preflight"]


def test_live_reboot_mirrors_executor_progress_and_audits(fake):
    ops, executor = fake
    audit = management.AuditLog()
    power = power_ops(fake, audit=audit)
    status, op = power.start(
        "worker-1", "reboot", ADMIN, "kernel update", "worker-1",
        checkpoint=True, notified=True, approved=["train-uid"],
    )
    assert status == 202 and op["mode"] == "ssh"
    done = wait_done(power, op["id"])
    assert done["status"] == "succeeded" and {s["status"] for s in done["steps"]} == {"done"}
    assert done["executor_job"].startswith("job-")
    finished = audit.recent()[0]
    assert finished["event"] == "power_finished" and finished["mode"] == "ssh"
    assert finished["executor_job"] == done["executor_job"]
    _, _, kwargs = ops.calls[-1]
    assert kwargs["checkpoint"] is True and kwargs["notified"] is True


def test_failed_live_reboot_points_to_node_resume(fake):
    ops, _ = fake
    ops.reboot_result = {
        "status": "FAIL", "reason": "Drain timed out (PDB, termination, or API throttling); no reboot",
        "result": "maintenance_incomplete", "recovery_tool": "repair.node_resume",
    }
    power = power_ops(fake)
    _, op = power.start(
        "worker-1", "reboot", ADMIN, "kernel update", "worker-1",
        checkpoint=True, notified=True, approved=["train-uid"],
    )
    done = wait_done(power, op["id"])
    assert done["status"] == "failed"
    assert "Drain timed out" in done["result"] and "repair.node_resume" in done["result"]
    assert done["timed_out"] and "timeout" in {s["status"] for s in done["steps"]}


def test_unreachable_executor_blocks_reboot(fake):
    plan = power_ops(fake, client=DownClient()).plan("worker-1", "reboot")
    assert "executor_unavailable" in codes(plan["blockers"])


def test_overview_and_http_flow_with_executor(fake, tmp_path):
    ops, executor = fake
    source = FakeSource(cluster(("worker-1", "True"), ("worker-2", "True")))
    tools = web.AdminTools.build(source, step_seconds=0, executor=InProcessClient(executor))
    tools.power.poll_seconds = 0.01
    httpd = web.serve(
        source, ReportStore(str(tmp_path / "reports")), "127.0.0.1", 0, None, SECRET,
        admin_user=ADMIN, admin=tools,
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        _, overview = call(httpd, "GET", "/api/admin")
        assert overview["power_modes"]["reboot"] == "ssh"
        assert overview["executor"] == {"configured": True, "error": None, "allowed_nodes": ["worker-1"]}
        body = {"action": "reboot", "confirm": "worker-1", "reason": "kernel update",
                "checkpoint": True, "notified": True, "approved_workload_uids": ["train-uid"]}
        response, _ = call(httpd, "POST", "/api/nodes/worker-1/power", user="node-health", body=body)
        assert response.status == 403
        response, op = call(httpd, "POST", "/api/nodes/worker-1/power", body=body)
        assert response.status == 202
        assert wait_done(tools.power, op["id"])["status"] == "succeeded"
    finally:
        httpd.shutdown()
        httpd.server_close()
