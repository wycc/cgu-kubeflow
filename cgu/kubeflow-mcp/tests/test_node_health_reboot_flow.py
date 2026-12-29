"""Admin reboot flow, end to end without a cluster.

Dry-run: the dialog's work list comes from the collector's snapshot. Live: the web API hands the
reboot to the executor, which runs the real node_ops reboot against fake Kubernetes and SSH.
Both cover: work on the Node, no work, missing acknowledgement, and a drain that fails.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from kubeflow_mcp import node_ops as ops
from kubeflow_mcp.node_health import management, power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster, codes, wait_done
from test_node_health_power import InProcessClient
from test_node_ops import BOOT_B, FakeCore, pod

ACK = {"checkpoint": True, "notified": True}
NOW = datetime.now(timezone.utc)


def work(name, **extra):
    item = {"namespace": "students", "name": name, "uid": f"{name}-uid", "phase": "Running",
            "owner_kind": "StatefulSet", "drain_exempt": False, "gpus": 0, "local_volumes": [], "pdb": None}
    item.update(extra)
    return item


class Snapshot:
    """FileWorkloadSource stand-in: the collector's workloads.json."""

    def __init__(self, node_work, age_minutes=1):
        self.data = {"generated_at": (NOW - timedelta(minutes=age_minutes)).isoformat(), "node_work": node_work}

    def snapshot(self):
        return self.data


def dry_run(node_work=None, age_minutes=1, audit=None):
    source = FakeSource(cluster(("worker-1", "True"), ("worker-2", "True")))
    snapshot = Snapshot(node_work, age_minutes) if node_work is not None else None
    return management.PowerOperations(
        source.state, {}, audit or management.AuditLog(), step_seconds=0, hostname="dashboard-host",
        workloads=snapshot,
    )


# --- Dry-run ----------------------------------------------------------------------


def test_dry_run_with_work_shows_it_and_needs_the_acknowledgement():
    audit = management.AuditLog()
    power = dry_run({"worker-1": [work("train-0", gpus=1), work("agent", owner_kind="DaemonSet", drain_exempt=True)],
                     "worker-2": [work("elsewhere")]}, audit=audit)
    plan = power.plan("worker-1", "reboot")
    assert plan["mode"] == "dry-run" and not plan["blockers"]
    assert [w["name"] for w in plan["work"]["items"]] == ["train-0", "agent"] and plan["work"]["known"]
    assert plan["impact"] == [
        "1 個工作會被驅逐，在其他 Node 重建；正在跑的程式會中斷，沒存到持久儲存的內容會遺失",
        "1 個 DaemonSet Pod 不會被驅逐，會跟著關機／重開機中斷，開機後自行恢復",
        "共占用 1 張 GPU 的工作會中斷",
    ]
    assert "affected_work" in codes(plan["warnings"]) and "workloads_unreviewed" not in codes(plan["warnings"])

    uids = ["train-0-uid", "agent-uid"]
    status, body = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", approved=uids)
    assert status == 400 and body["error"] == "ack_required"
    status, body = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", notified=True, approved=uids)
    assert status == 400 and body["error"] == "ack_required"
    status, body = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", approved=uids[:1], **ACK)
    assert status == 409 and body["error"] == "workloads_changed"
    assert power.recent() == [] and audit.recent() == []

    status, op = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", approved=uids, **ACK)
    assert status == 202
    done = wait_done(power, op["id"])
    assert done["status"] == "succeeded" and {s["status"] for s in done["steps"]} == {"simulated"}
    started = next(r for r in audit.recent() if r["event"] == "power_started")
    assert (started["work_count"], started["notified"], started["checkpoint"]) == (2, True, True)


def test_dry_run_without_work_needs_no_acknowledgement():
    power = dry_run({"worker-2": [work("elsewhere")]})
    plan = power.plan("worker-1", "reboot")
    assert plan["work"]["items"] == [] and plan["impact"] == ["這台 Node 上沒有使用者工作"]
    status, op = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1")
    assert status == 202 and wait_done(power, op["id"])["status"] == "succeeded"


@pytest.mark.parametrize("node_work,age", [(None, 1), ({"worker-1": []}, 45)])
def test_dry_run_without_a_fresh_list_treats_the_node_as_busy(node_work, age):
    power = dry_run(node_work, age)
    plan = power.plan("worker-1", "reboot")
    assert not plan["work"]["known"] and "workloads_unreviewed" in codes(plan["warnings"])
    assert plan["impact"] == ["無法確認這台 Node 上的工作；請當作有使用者工作處理"]
    assert power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1")[1]["error"] == "ack_required"
    assert power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", **ACK)[0] == 202


def test_dry_run_drain_blocked_by_pdb_fails_at_drain():
    power = dry_run({"worker-1": [work("db-0", pdb="db-pdb")]})
    plan = power.plan("worker-1", "reboot")
    assert "pdb_blocks_drain" in codes(plan["warnings"]) and not plan["blockers"]
    status, op = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", approved=["db-0-uid"], **ACK)
    done = wait_done(power, op["id"])
    assert done["status"] == "failed"
    assert {s["id"]: s["status"] for s in done["steps"]} == {
        "precheck": "simulated", "cordon": "simulated", "drain": "failed", "wait_replacements": "pending",
        "power_cycle": "pending", "wait_ready": "pending", "verify_health": "pending", "uncordon": "pending",
    }
    assert "PDB" in done["result"] and "repair.node_resume" in done["result"] and "沒有送出任何指令" in done["result"]


def test_dry_run_stops_at_precheck_when_the_live_preflight_would():
    power = dry_run({"worker-1": [work("scratch", local_volumes=["cache"]), work("bare", owner_kind=None)]})
    plan = power.plan("worker-1", "reboot")
    assert "would_block_live" in codes(plan["warnings"])
    status, op = power.start("worker-1", "reboot", ADMIN, "power work", "worker-1",
                             approved=["scratch-uid", "bare-uid"], **ACK)
    done = wait_done(power, op["id"])
    assert done["status"] == "failed" and done["steps"][0]["status"] == "failed"
    assert {s["status"] for s in done["steps"][1:]} == {"pending"}
    assert "students/scratch" in done["result"] and "students/bare" in done["result"]


def test_control_plane_stays_blocked_and_power_on_needs_no_work_list():
    source = FakeSource(cluster(("cp-1", "True"), ("worker-1", "NotReady")))
    next(n for n in source.report["nodes"] if n["name"] == "cp-1")["roles"] = ["control-plane"]
    power = management.PowerOperations(source.state, {"worker-1": management.BmcEntry(url="https://bmc/")},
                                       management.AuditLog(), step_seconds=0, hostname="dashboard-host")
    assert "control_plane" in codes(power.plan("cp-1", "reboot")["blockers"])
    on = power.plan("worker-1", "power_on")
    assert on["impact"] == [] and on["work"]["known"]
    assert power.start("worker-1", "power_on", ADMIN, "after repair", "worker-1")[0] == 202


# --- Live path: web API → executor → real node_ops against fake Kubernetes and SSH ---


@pytest.fixture
def live(monkeypatch, tmp_path):
    core = FakeCore()
    entry = {"host": "10.0.0.1", "user": "nodeops", "services": ["kubelet"], "gpu_expected": 1}
    ticks = iter(range(1_000_000))
    # Only node_ops's clock is fake: drain and wait loops finish at once, the dashboard polls normally.
    monkeypatch.setattr(ops, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda s: None, time=time.time))
    monkeypatch.setattr(ops, "_inventory", lambda name: entry)

    def host_checks(entry, expected):
        boot = core.target.status.node_info.boot_id
        return {"status": "OK", "boot_id": boot,
                "services": {"kubelet": {"active": True, "returncode": 0, "output": "active"}},
                "gpu": {"status": "healthy", "count": 1}}

    def ssh(entry, command):
        if command[-1] == "reboot":
            core.actions.append("reboot")
            core.target.status.node_info.boot_id = BOOT_B
        return {"returncode": 0, "output": ""}

    monkeypatch.setattr(ops, "_host_checks", host_checks)
    monkeypatch.setattr(ops, "_ssh", ssh)
    executor = power_executor.Executor(lambda: core, ["worker-1"], timeout=600)
    source = FakeSource(cluster(("worker-1", "True"), ("worker-2", "True")))
    tools = web.AdminTools.build(source, step_seconds=0, executor=InProcessClient(executor),
                                 audit=management.AuditLog())
    tools.power.poll_seconds = 0.01
    httpd = web.serve(source, ReportStore(str(tmp_path / "reports")), "127.0.0.1", 0, None, SECRET,
                      admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield core, httpd, tools
    httpd.shutdown()
    httpd.server_close()


def reboot(httpd, **extra):
    body = {"action": "reboot", "confirm": "worker-1", "reason": "kernel update", **extra}
    return call(httpd, "POST", "/api/nodes/worker-1/power", body=body)


def test_live_with_work(live):
    core, httpd, tools = live
    core.pods = [pod()]
    _, plan = call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot")
    assert plan["mode"] == "ssh" and not plan["blockers"]
    assert plan["work"]["source"] == "executor" and [w["uid"] for w in plan["work"]["items"]] == ["train-uid"]
    assert plan["impact"][0].startswith("1 個工作會被驅逐")

    response, body = reboot(httpd, approved_workload_uids=["train-uid"])
    assert response.status == 400 and body["error"] == "ack_required"
    assert core.actions == []
    response, op = reboot(httpd, approved_workload_uids=["train-uid"], **ACK)
    assert response.status == 202
    done = wait_done(tools.power, op["id"])
    assert done["status"] == "succeeded", done["result"]
    assert core.actions == ["cordon", "evict", "reboot", "uncordon"]
    assert core.target.status.node_info.boot_id == BOOT_B


def test_live_without_work(live):
    core, httpd, tools = live
    _, plan = call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot")
    assert plan["work"]["items"] == [] and plan["impact"] == ["這台 Node 上沒有使用者工作"]
    response, op = reboot(httpd)
    assert response.status == 202
    assert wait_done(tools.power, op["id"])["status"] == "succeeded"
    assert core.actions == ["cordon", "reboot", "uncordon"]


def test_live_new_work_after_the_review_needs_a_fresh_one(live):
    core, httpd, _ = live
    _, plan = call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot")
    assert plan["work"]["items"] == []  # what the dialog showed
    core.pods = [pod()]  # work arrives before the admin submits
    response, body = reboot(httpd, approved_workload_uids=[], **ACK)
    assert response.status == 409 and body["error"] == "workloads_changed"
    assert core.actions == []


def test_live_drain_failure_keeps_the_node_cordoned(live):
    core, httpd, tools = live
    core.pods = [pod()]
    core.pdb_blocked = True
    response, op = reboot(httpd, approved_workload_uids=["train-uid"], **ACK)
    assert response.status == 202
    done = wait_done(tools.power, op["id"])
    assert done["status"] == "failed"
    assert "Drain timed out" in done["result"] and "repair.node_resume" in done["result"]
    assert "reboot" not in core.actions and core.target.spec.unschedulable is True
    finished = tools.audit.recent()[0]
    assert finished["event"] == "power_finished" and finished["result"] == "failed"


def test_team_login_cannot_plan_or_start_a_reboot(live):
    core, httpd, tools = live
    core.pods = [pod()]
    assert call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot", user="nodeuser")[0].status == 403
    response, body = call(httpd, "POST", "/api/nodes/worker-1/power", user="nodeuser",
                          body={"action": "reboot", "confirm": "worker-1", "reason": "kernel update",
                                "approved_workload_uids": ["train-uid"], **ACK})
    assert response.status == 403 and body["error"] == "admin_only"
    assert core.actions == [] and tools.power.recent() == []


# --- "我已知悉": the admin accepts losing a Pod's scratch data -------------------------


def scratch_pod(host_path=False):
    from kubernetes import client as k8s

    work = pod()
    work.spec.volumes = [
        k8s.V1Volume(name="certs", empty_dir=k8s.V1EmptyDirVolumeSource(medium="Memory")),
        k8s.V1Volume(name="data", host_path=k8s.V1HostPathVolumeSource(path="/data"))
        if host_path else k8s.V1Volume(name="tmp", empty_dir=k8s.V1EmptyDirVolumeSource()),
    ]
    return work


def test_live_acknowledged_scratch_data_lets_the_reboot_run(live):
    core, httpd, tools = live
    core.pods = [scratch_pod()]
    _, plan = call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot")
    blocker = next(b for b in plan["blockers"] if b["code"] == "preflight_node_local_or_ephemeral_data")
    assert blocker["uid"] == "train-uid" and blocker["acknowledgeable"] is True
    assert plan["local_data"] == [{"uid": "train-uid", "target": "students/train", "volumes": ["certs", "tmp"],
                                   "acknowledgeable": True, "acknowledged": False}]

    approved = {"approved_workload_uids": ["train-uid"], **ACK}
    response, body = reboot(httpd, **approved)
    assert response.status == 409 and body["error"] == "blocked"
    response, body = reboot(httpd, acknowledged_local_data_uids=["other-uid"], **approved)
    assert response.status == 400 and body["error"] == "invalid_acknowledged_local_data_uids"
    assert core.actions == []

    response, op = reboot(httpd, acknowledged_local_data_uids=["train-uid"], **approved)
    assert response.status == 202 and op["acknowledged_local_data"] == ["students/train"]
    done = wait_done(tools.power, op["id"])
    assert done["status"] == "succeeded", done["result"]
    assert core.actions == ["cordon", "evict", "reboot", "uncordon"]
    started = next(r for r in tools.audit.recent() if r["event"] == "power_started")
    assert started["acknowledged_local_data"] == ["students/train"]


def test_live_hostpath_data_cannot_be_acknowledged(live):
    core, httpd, _ = live
    core.pods = [scratch_pod(host_path=True)]
    _, plan = call(httpd, "GET", "/api/nodes/worker-1/power-plan?action=reboot")
    assert plan["local_data"][0]["acknowledgeable"] is False
    response, body = reboot(httpd, approved_workload_uids=["train-uid"],
                            acknowledged_local_data_uids=["train-uid"], **ACK)
    assert response.status == 409 and body["error"] == "blocked"
    assert core.actions == []


def test_dry_run_acknowledgement_lets_the_simulation_finish():
    item = work("openldap-2", local_volumes=["certs", "secret-certs"], local_acknowledgeable=True)
    host = work("cache", local_volumes=["data"], local_acknowledgeable=False)
    power = dry_run({"worker-1": [item, host]})
    plan = power.plan("worker-1", "reboot", ["openldap-2-uid", "cache-uid"])
    assert [(d["target"], d["acknowledgeable"], d["acknowledged"]) for d in plan["local_data"]] == [
        ("students/openldap-2", True, True), ("students/cache", False, False)]

    uids = ["openldap-2-uid", "cache-uid"]
    status, op = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1",
                             approved=uids, acknowledged=uids, **ACK)
    done = wait_done(power, op["id"])
    assert done["status"] == "failed" and "students/cache" in done["result"]  # hostPath still stops it
    assert "openldap-2" not in done["result"]

    power = dry_run({"worker-1": [item]})
    status, op = power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1",
                             approved=["openldap-2-uid"], acknowledged=["openldap-2-uid"], **ACK)
    assert wait_done(power, op["id"])["status"] == "succeeded"
    assert op["acknowledged_local_data"] == ["students/openldap-2"]
