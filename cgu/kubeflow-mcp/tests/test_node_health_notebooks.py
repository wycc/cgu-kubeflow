"""Dashboard GPU / idle-notebook list and the admin's stop-notebook flow. Fakes only."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest

from kubeflow_mcp.node_health import management, notebooks, power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster
from test_node_health_power import InProcessClient
from test_workload_ops import FakeCore, FakeCustom, node, pod, prom_for


def idle_cluster():
    core = FakeCore(
        pods=[
            pod("team-a", "idle-0", "gpu-1", gpus=1, notebook="idle"),
            pod("team-b", "busy-0", "gpu-1", gpus=1, notebook="busy"),
            pod("team-b", "vm-0", "cpu-1", notebook="vm"),
            pod("team-b", "virt-launcher-vm", "cpu-1", notebook="vm", owner="VirtualMachineInstance"),
        ],
        nodes=[node("gpu-1", 2)],
    )
    prom = prom_for({
        ("team-a", "idle-0"): (0.001, 0.01),
        ("team-b", "busy-0"): (1.5, 3.0),
        ("team-b", "vm-0"): (0.001, 0.01),
        ("team-b", "virt-launcher-vm"): (0.001, 0.02),
    })
    return core, prom


def write_snapshot(tmp_path, age_minutes=0, **overrides):
    core, prom = idle_cluster()
    snapshot = notebooks.build_snapshot(core, prom)
    snapshot["generated_at"] = (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()
    snapshot.update(overrides)
    path = tmp_path / notebooks.WORKLOADS_FILE
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return notebooks.FileWorkloadSource(str(path))


def wait_op(ops, op_id):
    for _ in range(500):
        op = ops.get(op_id)
        if op["status"] != "running":
            return op
        threading.Event().wait(0.01)
    raise AssertionError("operation did not finish")


# --- Snapshot ------------------------------------------------------------------


def test_snapshot_lists_gpu_allocation_and_every_notebook_verdict():
    core, prom = idle_cluster()
    snapshot = notebooks.build_snapshot(core, prom)
    assert snapshot["error"] is None
    assert snapshot["gpu_nodes"] == [{"node": "gpu-1", "allocatable": 2, "allocated": 2, "free": 0}]
    verdicts = {(r["namespace"], r["notebook"]): r["verdict"] for r in snapshot["notebooks"]}
    assert verdicts == {("team-a", "idle"): "likely_idle", ("team-b", "busy"): "active",
                        ("team-b", "vm"): "likely_idle"}
    assert snapshot["idle_gpus"] == 1 and snapshot["notes"]


def test_refresher_writes_a_group_readable_file_and_keeps_data_on_failure(tmp_path):
    core, prom = idle_cluster()
    calls = []

    def clients():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("kubeconfig gone")
        return core, None

    refresher = notebooks.WorkloadRefresher(clients, prom, str(tmp_path))
    first = refresher.refresh_once()
    path = tmp_path / notebooks.WORKLOADS_FILE
    assert os.stat(path).st_mode & 0o777 == 0o640
    second = refresher.refresh_once()
    assert second["error"].startswith("RuntimeError") and second["notebooks"] == first["notebooks"]
    assert second["generated_at"] == first["generated_at"]
    assert json.loads(path.read_text())["error"] == second["error"]


# --- Plan and dry-run ---------------------------------------------------------------


def test_plan_takes_the_target_only_from_a_fresh_snapshot(tmp_path):
    audit = management.AuditLog()
    missing = notebooks.NotebookOperations(None, audit).plan("team-a", "idle")
    assert [b["code"] for b in missing["blockers"]] == ["no_snapshot"]

    stale = notebooks.NotebookOperations(write_snapshot(tmp_path, age_minutes=45), audit)
    assert "snapshot_stale" in [b["code"] for b in stale.plan("team-a", "idle")["blockers"]]

    ops = notebooks.NotebookOperations(write_snapshot(tmp_path), audit)
    assert [b["code"] for b in ops.plan("team-a", "other")["blockers"]] == ["not_in_snapshot"]
    idle = ops.plan("team-a", "idle")
    assert idle["mode"] == "dry-run" and idle["blockers"] == []
    assert any("1 張 GPU" in e for e in idle["effects"])
    busy = ops.plan("team-b", "busy")
    assert {"verdict_active", "cpu_heuristic"} <= {w["code"] for w in busy["warnings"]}
    assert "vm" in {w["code"] for w in ops.plan("team-b", "vm")["warnings"]}


def test_stop_needs_name_reason_and_notification_then_dry_runs_and_audits(tmp_path):
    audit = management.AuditLog()
    ops = notebooks.NotebookOperations(write_snapshot(tmp_path), audit, step_seconds=0)
    good = {"user": ADMIN, "reason": "閒置三天已通知", "confirm": "idle", "notified": True}

    def start(**changes):
        args = {**good, **changes}
        return ops.start("team-a", "idle", args["user"], args["reason"], args["confirm"], args["notified"])

    assert start(confirm="idl")[1]["error"] == "confirmation_mismatch"
    assert start(reason="短")[1]["error"] == "reason_required"
    assert start(notified=False)[1]["error"] == "notify_required"
    assert audit.recent() == []

    status, op = start()
    assert status == 202 and op["mode"] == "dry-run"
    done = wait_op(ops, op["id"])
    assert done["status"] == "succeeded" and {s["status"] for s in done["steps"]} == {"simulated"}
    events = [r["event"] for r in reversed(audit.recent())]
    assert events == ["notebook_stop_started", "notebook_stop_finished"]
    assert audit.recent()[0]["target"] == "team-a/idle"


def test_a_notebook_stopped_after_the_list_was_made_cannot_be_stopped_again(tmp_path):
    ops = notebooks.NotebookOperations(write_snapshot(tmp_path, age_minutes=5), management.AuditLog(), step_seconds=0)
    status, op = ops.start("team-a", "idle", ADMIN, "閒置三天已通知", "idle", True)
    assert status == 202 and wait_op(ops, op["id"])["status"] == "succeeded"
    assert "already_stopped" in {b["code"] for b in ops.plan("team-a", "idle")["blockers"]}
    status, body = ops.start("team-a", "idle", ADMIN, "閒置三天已通知", "idle", True)
    assert status == 409 and "already_stopped" in {b["code"] for b in body["plan"]["blockers"]}
    # The next list no longer has it; a fresh list made after the stop clears the block.
    ops.workloads = write_snapshot(tmp_path)
    assert "already_stopped" not in {b["code"] for b in ops.plan("team-a", "idle")["blockers"]}


def test_one_stop_at_a_time_and_blocked_stops_are_audited(tmp_path):
    audit = management.AuditLog()
    ops = notebooks.NotebookOperations(write_snapshot(tmp_path), audit, step_seconds=0.2)
    status, op = ops.start("team-a", "idle", ADMIN, "閒置三天已通知", "idle", True)
    assert status == 202
    status, body = ops.start("team-b", "busy", ADMIN, "測試第二個", "busy", True)
    assert status == 409 and "operation_in_progress" in [b["code"] for b in body["plan"]["blockers"]]
    assert audit.recent()[0]["event"] == "notebook_stop_rejected"
    wait_op(ops, op["id"])


# --- Executor ----------------------------------------------------------------------


class Stopper:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {"status": "OK", "result": "stop_requested", "impact": {"gpus_released": 1}}

    def __call__(self, custom, core, namespace, notebook, **kwargs):
        self.calls.append((namespace, notebook, kwargs))
        return self.result


def executor(stopper, allow=True, core=None):
    return power_executor.Executor(
        lambda: core or FakeCore(), ["worker-1"], run_operation=lambda *a, **k: {},
        custom_factory=FakeCustom, allow_notebook_stop=allow, stop_notebook=stopper,
        pod_wait=0, poll_seconds=0,
    )


def stop_request(**overrides):
    return {"op": "notebook_stop", "namespace": "team-a", "notebook": "idle", "user": ADMIN,
            "reason": "閒置三天已通知", **overrides}


def test_executor_stops_notebooks_only_when_allowed_and_validates_input():
    stopper = Stopper()
    off = executor(stopper, allow=False)
    assert off.handle({"op": "info"})["notebook_stop"] is False
    assert off.handle(stop_request())["error"] == "notebook_stop_disabled"

    on = executor(stopper)
    assert on.handle({"op": "info"})["notebook_stop"] is True
    assert on.handle(stop_request(namespace="kube system"))["error"] == "invalid_target"
    assert on.handle(stop_request(notebook="a;rm -rf"))["error"] == "invalid_target"
    assert on.handle(stop_request(reason="x"))["error"] == "reason_and_user_required"
    assert stopper.calls == []

    reply = on.handle(stop_request())
    assert reply == {"ok": True, "result": {"result": "stop_requested", "gpus_released": 1, "pods_remaining": 0}}
    namespace, name, kwargs = stopper.calls[0]
    assert (namespace, name) == ("team-a", "idle")
    assert kwargs["plan"] is False and kwargs["confirm_stop"] is True and ADMIN in kwargs["stop_reason"]


def test_executor_reports_forbidden_and_pods_still_terminating():
    forbidden = Stopper({"status": "FAIL", "reason": "forbidden", "error": "權限不足"})
    assert executor(forbidden).handle(stop_request()) == {"ok": False, "error": "forbidden", "detail": "權限不足"}
    core = FakeCore(pods=[pod("team-a", "idle-0", gpus=1, notebook="idle")])
    reply = executor(Stopper(), core=core).handle(stop_request())
    assert reply["result"]["pods_remaining"] == 1


def test_helper_pods_that_keep_running_are_not_counted_as_terminating():
    # A VM notebook: the VM and server stop; the vnc-bridge Deployment keeps running by design.
    core = FakeCore(pods=[pod("team-a", "vnc-bridge-idle-7b5496", notebook="idle", owner="ReplicaSet")])
    assert executor(Stopper(), core=core).handle(stop_request())["result"]["pods_remaining"] == 0
    core.pods.append(pod("team-a", "virt-launcher-idle-vm-x", notebook="idle", owner="VirtualMachineInstance"))
    assert executor(Stopper(), core=core).handle(stop_request())["result"]["pods_remaining"] == 1


def test_live_stop_goes_through_the_executor(tmp_path):
    audit = management.AuditLog()
    client = InProcessClient(executor(Stopper()))
    ops = notebooks.NotebookOperations(write_snapshot(tmp_path), audit, executor=client, step_seconds=0)
    assert ops.listing()["mode"] == "executor"
    status, op = ops.start("team-a", "idle", ADMIN, "閒置三天已通知", "idle", True)
    done = wait_op(ops, op["id"])
    assert status == 202 and done["mode"] == "executor" and done["status"] == "succeeded"
    assert "釋放 1 張 GPU" in done["result"] and {s["status"] for s in done["steps"]} == {"done"}

    denied = notebooks.NotebookOperations(
        write_snapshot(tmp_path), audit,
        executor=InProcessClient(executor(Stopper({"status": "FAIL", "reason": "forbidden", "error": "x"}))),
        step_seconds=0,
    )
    _, op = denied.start("team-a", "idle", ADMIN, "閒置三天已通知", "idle", True)
    failed = wait_op(denied, op["id"])
    assert failed["status"] == "failed" and "rbac-notebooks.yaml" in failed["result"]


def test_executor_without_notebook_permission_keeps_dry_run(tmp_path):
    client = InProcessClient(executor(Stopper(), allow=False))
    ops = notebooks.NotebookOperations(write_snapshot(tmp_path), management.AuditLog(), executor=client)
    assert ops.listing()["mode"] == "dry-run"


# --- HTTP ---------------------------------------------------------------------------


@pytest.fixture
def nb_app(tmp_path):
    source = FakeSource(cluster(("worker-1", "True")))
    tools = web.AdminTools.build(
        source, audit=management.AuditLog(), step_seconds=0, workloads=write_snapshot(tmp_path),
    )
    httpd = web.serve(
        source, ReportStore(str(tmp_path / "reports")), "127.0.0.1", 0, None, SECRET,
        admin_user=ADMIN, admin=tools,
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, tools
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/notebooks", None),
    ("GET", "/api/notebooks/plan?namespace=team-a&notebook=idle", None),
    ("POST", "/api/notebooks/stop",
     {"namespace": "team-a", "notebook": "idle", "confirm": "idle", "reason": "閒置三天", "notified": True}),
    ("POST", "/api/notebooks/refresh", {}),
])
def test_team_login_cannot_see_or_stop_notebooks(nb_app, method, path, body):
    httpd, tools = nb_app
    response, payload = call(httpd, method, path, user="node-health", body=body)
    assert response.status == 403 and payload["error"] == "admin_only"
    assert tools.notebooks.recent() == [] and tools.audit.recent() == []


def test_admin_notebook_flow_over_http(nb_app):
    httpd, tools = nb_app
    response, listing = call(httpd, "GET", "/api/notebooks")
    assert response.status == 200 and listing["mode"] == "dry-run" and not listing["stale"]
    assert {r["notebook"] for r in listing["snapshot"]["notebooks"]} == {"idle", "busy", "vm"}

    response, payload = call(httpd, "GET", "/api/notebooks/plan?namespace=Team_A&notebook=idle")
    assert response.status == 400 and payload["error"] == "invalid_notebook"
    response, plan = call(httpd, "GET", "/api/notebooks/plan?namespace=team-a&notebook=idle")
    assert response.status == 200 and plan["blockers"] == []

    body = {"namespace": "team-a", "notebook": "idle", "confirm": "idle", "reason": "閒置三天已通知", "notified": True}
    response, payload = call(httpd, "POST", "/api/notebooks/stop", body=body, headers={"X-Node-Health": ""})
    assert response.status == 403
    response, op = call(httpd, "POST", "/api/notebooks/stop", body=body)
    assert response.status == 202
    assert wait_op(tools.notebooks, op["id"])["status"] == "succeeded"
    assert tools.audit.recent()[0]["user"] == ADMIN


def test_node_workloads_follow_the_reboot_rules_and_mark_pdb_blocked_pods():
    from types import SimpleNamespace as NS

    from kubernetes import client as k8s

    from test_workload_ops import FakeCore, pod

    db = pod("team-a", "db-0", node="worker-1", owner="StatefulSet")
    db.metadata.labels = {"app": "db", "tier": "data"}
    scratch = pod("team-a", "scratch", node="worker-1", owner="ReplicaSet",
                  volumes=[k8s.V1Volume(name="cache", empty_dir=k8s.V1EmptyDirVolumeSource())])
    agent = pod("monitoring", "agent", node="worker-1", owner="DaemonSet",
                volumes=[k8s.V1Volume(name="host", host_path=k8s.V1HostPathVolumeSource(path="/var/log"))])
    system = pod("kube-system", "proxy", node="worker-1", owner="DaemonSet")
    other = pod("team-b", "train", node="worker-2", owner="Job", gpus=2)
    pending = pod("team-b", "queued", node=None, owner="Job")
    core = FakeCore(pods=[db, scratch, agent, system, other, pending])

    def pdb(namespace, name, allowed, **selector):
        return NS(metadata=NS(namespace=namespace, name=name), status=NS(disruptions_allowed=allowed),
                  spec=NS(selector=k8s.V1LabelSelector(**selector)))

    policy = NS(list_pod_disruption_budget_for_all_namespaces=lambda: NS(items=[
        pdb("team-a", "db-pdb", 0, match_labels={"app": "db"},
            match_expressions=[k8s.V1LabelSelectorRequirement(key="tier", operator="In", values=["data"])]),
        pdb("team-a", "web-pdb", 0, match_labels={"app": "web"}),       # selects nothing here
        pdb("team-b", "all", 0),                                          # empty selector: every Pod
        pdb("monitoring", "agent-pdb", 0, match_labels={}),               # DaemonSets are not evicted
        pdb("team-a", "relaxed", 1, match_labels={"app": "db"}),          # allows a disruption
    ]))
    work = notebooks.node_workloads(core, policy)
    assert sorted(work) == ["worker-1", "worker-2"]  # unscheduled Pods have no Node
    by_name = {w["name"]: w for w in work["worker-1"]}
    assert sorted(by_name) == ["agent", "db-0", "scratch"]  # kube-system is not user work
    assert by_name["db-0"]["pdb"] == "db-pdb" and by_name["scratch"]["pdb"] is None
    assert by_name["scratch"]["local_volumes"] == ["cache"]
    assert by_name["agent"]["drain_exempt"] and by_name["agent"]["local_volumes"] == [] and by_name["agent"]["pdb"] is None
    assert work["worker-2"][0]["pdb"] == "all" and work["worker-2"][0]["gpus"] == 2

    def broken():
        raise RuntimeError("forbidden")

    failing = NS(list_pod_disruption_budget_for_all_namespaces=broken)
    snapshot = notebooks.build_snapshot(core, lambda expr: [], policy=failing)
    assert snapshot["node_work"]["worker-1"] and any("PodDisruptionBudget" in w for w in snapshot["warnings"])


# --- Refresh now ------------------------------------------------------------------


def test_refresher_runs_every_five_minutes_and_early_when_asked(tmp_path, monkeypatch):
    from types import SimpleNamespace

    clock = [0.0]
    monkeypatch.setattr(notebooks, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    request = tmp_path / "requests" / notebooks.WORKLOADS_REQUEST_FILE
    refresher = notebooks.WorkloadRefresher(lambda: None, None, str(tmp_path), request_file=str(request))
    runs = []
    refresher.refresh_once = lambda: runs.append(clock[0])
    assert refresher.every == 300

    def at(seconds, ask=False):
        clock[0] = seconds
        if ask:
            request.parent.mkdir(exist_ok=True)
            request.write_text(str(seconds))
            os.utime(request, ns=(int(seconds * 1e9) + 1, int(seconds * 1e9) + 1))
        return refresher.tick()

    assert at(0) and not at(10)
    assert not at(15, ask=True)        # asked, but only 15 s after the last refresh: waits
    assert at(30)                      # 30 s gap reached: the request is served
    assert not at(40)                  # the same request is not served twice
    assert at(100, ask=True)           # a new request, gap long enough: right away
    assert not at(399) and at(400)     # otherwise every 300 s
    assert runs == [0, 30, 100, 400]


def test_web_asks_for_a_refresh_at_most_every_30_seconds(tmp_path, monkeypatch):
    from types import SimpleNamespace

    clock = [1000.0]
    monkeypatch.setattr(notebooks, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert notebooks.FileWorkloadSource(str(tmp_path / "w.json")).request_refresh() == "not_configured"
    request = tmp_path / "requests" / notebooks.WORKLOADS_REQUEST_FILE
    source = notebooks.FileWorkloadSource(str(tmp_path / "w.json"), str(request))
    assert source.request_refresh() == "requested" and request.exists()
    clock[0] += 29
    assert source.request_refresh() == "too_soon"
    clock[0] += 1
    assert source.request_refresh() == "requested"


def test_refresh_over_http(tmp_path):
    source = FakeSource(cluster(("worker-1", "True")))
    snapshot = write_snapshot(tmp_path)
    snapshot.request_file = tmp_path / "requests" / notebooks.WORKLOADS_REQUEST_FILE
    tools = web.AdminTools.build(source, audit=management.AuditLog(), step_seconds=0, workloads=snapshot)
    httpd = web.serve(source, ReportStore(str(tmp_path / "reports")), "127.0.0.1", 0, None, SECRET,
                      admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        response, body = call(httpd, "POST", "/api/notebooks/refresh", body={})
        assert response.status == 202 and body["status"] == "requested" and body["generated_at"]
        assert snapshot.request_file.exists()
        response, body = call(httpd, "POST", "/api/notebooks/refresh", body={})
        assert response.status == 429 and body["status"] == "too_soon"
        snapshot.request_file = None
        assert call(httpd, "POST", "/api/notebooks/refresh", body={})[0].status == 503
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_snapshot_lists_pods_stuck_starting_or_deleting_per_node():
    from datetime import timedelta
    from types import SimpleNamespace as NS

    from kubernetes import client as k8s

    now = notebooks._now()

    def k8s_pod(ns, name, node, phase="Running", created_min=60, deleted_min=None, waiting=None):
        status = [k8s.V1ContainerStatus(name="c", image="i", image_id="", ready=False, restart_count=0,
                                        state=k8s.V1ContainerState(waiting=k8s.V1ContainerStateWaiting(reason=waiting)))
                  ] if waiting else []
        return k8s.V1Pod(
            metadata=k8s.V1ObjectMeta(namespace=ns, name=name,
                                      creation_timestamp=now - timedelta(minutes=created_min),
                                      deletion_timestamp=now - timedelta(minutes=deleted_min) if deleted_min else None),
            spec=k8s.V1PodSpec(node_name=node, containers=[k8s.V1Container(name="c")]),
            status=k8s.V1PodStatus(phase=phase, container_statuses=status))

    core = NS(list_pod_for_all_namespaces=lambda: NS(items=[
        k8s_pod("alice", "ok", "worker-1"),
        k8s_pod("alice", "creating", "worker-1", phase="Pending", waiting="ContainerCreating"),
        k8s_pod("bob", "fresh", "worker-1", phase="Pending", created_min=1),     # too new to call stuck
        k8s_pod("bob", "gone", "worker-2", deleted_min=30),
        k8s_pod("bob", "unscheduled", None, phase="Pending"),                    # on no Node
    ]))
    stuck = notebooks.node_stuck_pods(core)
    assert sorted(stuck) == ["worker-1", "worker-2"]
    assert [p["name"] for p in stuck["worker-1"]["not_starting"]["items"]] == ["creating"]
    assert stuck["worker-1"]["not_starting"]["items"][0]["waiting_reasons"] == ["ContainerCreating"]
    assert stuck["worker-1"]["terminating"]["total"] == 0
    assert stuck["worker-2"]["terminating"]["items"][0]["name"] == "gone"
