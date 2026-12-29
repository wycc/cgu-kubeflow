"""Work a drain could not move must stop the reboot before anything changes."""

import threading

import pytest
from kubernetes import client
from kubernetes.client import ApiException

from kubeflow_mcp import node_ops
from kubeflow_mcp.node_health import management, power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster, codes
from test_node_health_power import InProcessClient
from test_node_ops import node, pod, reboot, setup  # noqa: F401  (setup is a fixture)


def pdb(name="budget", allowed=0, namespace="students", labels=None):
    return client.V1PodDisruptionBudget(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace),
        spec=client.V1PodDisruptionBudgetSpec(selector=client.V1LabelSelector(match_labels=labels or {"app": "x"})),
        status=client.V1PodDisruptionBudgetStatus(
            disruptions_allowed=allowed, current_healthy=1, desired_healthy=1, expected_pods=1),
    )


def labelled(**kw):
    work = pod(**kw)
    work.metadata.labels = {"app": "x"}
    return work


def with_gpu(work, count="1"):
    work.spec.containers[0].resources = client.V1ResourceRequirements(limits={"nvidia.com/gpu": count})
    return work


def reasons(tool):
    return [b["reason"] for b in tool.preflight("worker-1")["blockers"]]


def assert_stopped(core, tool, ssh):
    result = reboot(tool)
    assert result["reason"] == "preflight_blocked" and result["failed_step"] == "precheck"
    assert core.actions == [] and not core.target.spec.unschedulable
    ssh.assert_not_called()


def test_pdb_without_allowance_stops_before_cordon(setup):
    core, tool, ssh = setup
    core.pods, core.pdbs = [labelled()], [pdb()]
    [blocker] = tool.preflight("worker-1")["blockers"]
    assert blocker == {"target": "students/train", "reason": "disruption_budget_blocks_eviction", "detail": "PDB budget"}
    assert_stopped(core, tool, ssh)


def test_pdb_only_counts_when_it_applies(setup):
    core, tool, _ = setup
    core.pods = [labelled()]
    for budgets in ([pdb(allowed=1)], [pdb(namespace="other")], [pdb(labels={"app": "y"})], []):
        core.pdbs = budgets
        assert reasons(tool) == []
    core.pdbs = [pdb("a", allowed=1), pdb("b", allowed=1)]
    assert reasons(tool) == ["multiple_disruption_budgets"]
    core.pods[0].status.phase = "Pending"  # eviction does not check PDBs
    assert reasons(tool) == []


def test_unreadable_pdbs_stop_the_reboot_but_keep_the_work_list(setup):
    core, tool, ssh = setup
    core.pods, core.pdbs = [pod()], ApiException(status=403, reason="Forbidden")
    report = tool.preflight("worker-1")
    assert report["workloads_known"] and len(report["affected_work"]) == 1
    assert report["blockers"] == [{"reason": "disruption_budgets_unknown", "query": "poddisruptionbudgets",
                                   "api_status": 403, "api_reason": "Forbidden"}]
    assert_stopped(core, tool, ssh)


def test_vm_and_gpu_without_another_home_stop_the_reboot(setup, monkeypatch):
    core, tool, ssh = setup
    core.pods = [pod(owner_kind="VirtualMachineInstance")]
    assert reasons(tool) == ["virtual_machine_running"]
    assert_stopped(core, tool, ssh)
    core.pods = [with_gpu(pod())]
    assert reasons(tool) == []  # worker-2 has a GPU
    core.pods = [with_gpu(pod(), "2")]
    [blocker] = tool.preflight("worker-1")["blockers"]
    assert blocker["reason"] == "no_node_with_required_device" and blocker["detail"] == "nvidia.com/gpu 2"
    assert_stopped(core, tool, ssh)


@pytest.mark.parametrize("labels,taints,change,ok", [
    ({}, [], {"node_selector": {"kubernetes.io/hostname": "worker-1"}}, False),
    ({"disk": "ssd"}, [], {"node_selector": {"disk": "ssd"}}, True),
    ({}, [("k", "v", "NoSchedule")], {}, False),
    ({}, [("k", "v", "PreferNoSchedule")], {}, True),
    ({}, [("k", "v", "NoSchedule")], {"tolerations": [client.V1Toleration(key="k", value="v")]}, True),
    ({}, [("k", "v", "NoSchedule")], {"tolerations": [client.V1Toleration(key="k", value="z")]}, False),
    ({}, [("k", "v", "NoSchedule")], {"tolerations": [client.V1Toleration(operator="Exists")]}, True),
    ({}, [("k", "v", "NoSchedule")],
     {"tolerations": [client.V1Toleration(key="k", operator="Exists", effect="NoExecute")]}, False),
])
def test_placement_rules(setup, monkeypatch, labels, taints, change, ok):
    core, tool, _ = setup
    other = node("worker-2")
    other.metadata.labels = labels
    other.spec.taints = [client.V1Taint(key=k, value=v, effect=e) for k, v, e in taints]
    monkeypatch.setattr(core, "list_node", lambda **kw: type("L", (), {"items": [core.target, other]})())
    work = pod()
    for key, value in change.items():
        setattr(work.spec, key, value)
    core.pods = [work]
    assert reasons(tool) == ([] if ok else ["no_node_matches_placement"])


@pytest.mark.parametrize("operator,values,ok", [
    ("In", ["worker-2"], True), ("In", ["worker-1"], False), ("NotIn", ["worker-2"], False),
    ("Exists", None, True), ("DoesNotExist", None, False),
])
def test_required_node_affinity(operator, values, ok):
    other = node("worker-2")
    other.metadata.labels = {"host": "worker-2"}
    work = pod()
    work.spec.affinity = client.V1Affinity(node_affinity=client.V1NodeAffinity(
        required_during_scheduling_ignored_during_execution=client.V1NodeSelector(node_selector_terms=[
            client.V1NodeSelectorTerm(match_expressions=[
                client.V1NodeSelectorRequirement(key="host", operator=operator, values=values)])])))
    assert node_ops._placement_allows(work, other) is ok


def test_daemonsets_are_not_moved_so_they_do_not_block(setup):
    core, tool, _ = setup
    core.pods, core.pdbs = [labelled(owner_kind="DaemonSet")], [pdb()]
    assert reasons(tool) == []


@pytest.fixture
def site(setup, tmp_path):
    core, _, ssh = setup
    executor = power_executor.Executor(lambda: core, ["worker-1"], run_operation=node_ops.run_operation)
    tools = web.AdminTools.build(FakeSource(cluster(("worker-1", "True"), ("worker-2", "True"))),
                                 audit=management.AuditLog(), executor=InProcessClient(executor))
    httpd = web.serve(FakeSource(cluster(("worker-1", "True"))), ReportStore(str(tmp_path)), "127.0.0.1", 0, None,
                      SECRET, admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield core, tools, httpd
    httpd.shutdown()
    httpd.server_close()


def test_dialog_names_the_pod_and_groups_the_reason(site):
    core, tools, _ = site
    core.pods, core.pdbs = [labelled()], [pdb()]
    plan = tools.power.plan("worker-1", "reboot")
    [blocker] = [b for b in plan["blockers"] if b["code"] == "preflight_disruption_budget_blocks_eviction"]
    assert "students/train" in blocker["text"] and "PDB budget" in blocker["text"]
    assert blocker["summary"] == "保護規則（PDB）不允許移走"
    assert (blocker["reason"], blocker["target"], blocker["detail"]) == (
        "disruption_budget_blocks_eviction", "students/train", "PDB budget")
    assert "uid" not in blocker and "acknowledgeable" not in blocker  # consent never clears it
    core.pdbs = ApiException(status=403, reason="Forbidden")
    plan = tools.power.plan("worker-1", "reboot")
    assert "preflight_disruption_budgets_unknown" in codes(plan["blockers"])
    assert any("HTTP 403" in b["text"] for b in plan["blockers"]) and plan["work"]["status"] == "ok"


def test_about_a_hundred_pods_fit_in_one_reboot_request(site):
    """gpu-worker-1 runs ~98 Pods; the request was refused at 4 KB before it reached the executor."""
    core, tools, httpd = site
    uids = [f"7eb7a003-1c99-4761-b415-{i:012d}" for i in range(200)]
    body = {"action": "reboot", "confirm": "worker-1", "reason": "維護" * 100, "checkpoint": True, "notified": True,
            "approved_workload_uids": uids, "acknowledged_local_data_uids": uids}
    core.pods = [pod(owner_kind="VirtualMachineInstance")]  # blocked, so nothing starts
    response, reply = call(httpd, "POST", "/api/nodes/worker-1/power", body=body)
    assert response.status == 409 and reply["error"] == "blocked" and core.actions == []
    import json
    request = {"op": "reboot", "node": "worker-1", "user": ADMIN, "reason": "維護" * 150, "checkpoint": True,
               "notified": True, "approved_workload_uids": uids, "acknowledged_local_data_uids": uids}
    assert len(json.dumps(request, ensure_ascii=False).encode()) < power_executor.MAX_REQUEST_BYTES


def test_system_pod_scratch_data_can_be_acknowledged(site):
    """metrics-server: a kube-system Pod with emptyDir is not user work but still needs the ack."""
    core, tools, _ = site
    system = pod(name="metrics-server", namespace="kube-system", owner_kind="ReplicaSet")
    system.spec.volumes = [client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource())]
    core.pods = [system]
    plan = tools.power.plan("worker-1", "reboot")
    assert plan["work"]["items"] == [] and [d["uid"] for d in plan["local_data"]] == ["metrics-server-uid"]
    status, _ = tools.power.start("worker-1", "reboot", ADMIN, "kernel update", "worker-1", True, True,
                                  approved=[], acknowledged=["metrics-server-uid"])
    assert status == 400  # still must be part of what was reviewed
    result = node_ops.NodeOperations(core).reboot(
        "worker-1", plan=False, confirm=True, checkpoint=True, notified=True, reason="kernel update", timeout=20,
        approved_workload_uids=["metrics-server-uid"], acknowledged_local_data_uids=["metrics-server-uid"])
    assert result["status"] == "OK" and core.actions == ["cordon", "evict", "reboot", "uncordon"]
