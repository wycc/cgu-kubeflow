import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from kubernetes import client
from kubernetes.client import ApiException
from kubernetes.config.config_exception import ConfigException
from urllib3.exceptions import MaxRetryError

from kubeflow_mcp.node_health import cli
from kubeflow_mcp.node_health.collect import collect
from kubeflow_mcp.node_health.evaluate import HealthConfig, UsageTracker, evaluate, load_config
from kubeflow_mcp.node_health.history import ReportStore
from kubeflow_mcp.node_health.report import (
    build_report,
    compare_reports,
    handoff_prompt,
    render_markdown,
)

NOW = datetime(2026, 10, 28, 4, 0, tzinfo=timezone.utc)
CONFIG = HealthConfig(nodes={"gpu-1": 2}, sources=["test"])


def make_node(
    name="gpu-1",
    ready="True",
    gpus="2",
    allocatable_gpus=None,
    unschedulable=False,
    annotations=None,
    heartbeat=NOW,
    conditions=None,
    taints=None,
):
    capacity = {"cpu": "32", "memory": "256Gi", "pods": "110"}
    allocatable = {"cpu": "31", "memory": "250Gi", "pods": "110"}
    if gpus is not None:
        capacity["nvidia.com/gpu"] = gpus
        allocatable["nvidia.com/gpu"] = allocatable_gpus if allocatable_gpus is not None else gpus
    if conditions is None:
        conditions = [
            client.V1NodeCondition(
                type="Ready",
                status=ready,
                reason="KubeletReady" if ready == "True" else "KubeletNotReady",
                last_heartbeat_time=heartbeat,
            ),
            client.V1NodeCondition(type="MemoryPressure", status="False"),
            client.V1NodeCondition(type="DiskPressure", status="False"),
            client.V1NodeCondition(type="PIDPressure", status="False"),
        ]
    return client.V1Node(
        metadata=client.V1ObjectMeta(
            name=name, uid=name + "-uid", labels={"kubernetes.io/hostname": name},
            annotations=annotations,
        ),
        spec=client.V1NodeSpec(unschedulable=unschedulable, taints=taints),
        status=client.V1NodeStatus(
            conditions=conditions, capacity=capacity, allocatable=allocatable
        ),
    )


def make_plugin(
    node="gpu-1", ready=True, restarts=0, waiting=None, namespace="gpu-operator",
    owner_name="nvidia-device-plugin-daemonset", labels=None,
):
    owner = client.V1OwnerReference(
        api_version="apps/v1", kind="DaemonSet", name=owner_name, uid="ds-uid", controller=True,
    )
    state = client.V1ContainerState(
        waiting=client.V1ContainerStateWaiting(reason=waiting) if waiting else None
    )
    return client.V1Pod(
        metadata=client.V1ObjectMeta(
            name=f"{owner_name}-{node}", namespace=namespace, uid=f"{owner_name}-{node}",
            labels=labels or {"app": "nvidia-device-plugin-daemonset"}, owner_references=[owner],
        ),
        spec=client.V1PodSpec(containers=[client.V1Container(name="plugin")], node_name=node),
        status=client.V1PodStatus(
            phase="Running",
            conditions=[client.V1PodCondition(type="Ready", status="True" if ready else "False")],
            container_statuses=[
                client.V1ContainerStatus(
                    name="plugin", image="nvidia", image_id="x", ready=ready,
                    restart_count=restarts, state=state,
                )
            ],
        ),
    )


class ReadOnlyCore:
    """CoreV1Api fake that exposes read calls only; any write attempt fails the test."""

    def __init__(self, nodes=None, pods=None):
        self.nodes = nodes if nodes is not None else [make_node()]
        self.pods = pods if pods is not None else [make_plugin()]
        self.node_error = None
        self.pod_errors = {}

    def list_node(self, **kwargs):
        if self.node_error:
            raise self.node_error
        return SimpleNamespace(items=copy.deepcopy(self.nodes))

    def read_node(self, name, **kwargs):
        if self.node_error:
            raise self.node_error
        for item in self.nodes:
            if item.metadata.name == name:
                return copy.deepcopy(item)
        raise ApiException(status=404, reason="Not Found")

    def list_pod_for_all_namespaces(self, field_selector="", **kwargs):
        if "nodes" in self.pod_errors:
            raise self.pod_errors["nodes"]
        node = dict(part.split("=", 1) for part in field_selector.split(","))["spec.nodeName"]
        return SimpleNamespace(
            items=[copy.deepcopy(p) for p in self.pods if p.spec.node_name == node]
        )

    def list_namespaced_pod(self, namespace, **kwargs):
        if namespace in self.pod_errors:
            raise self.pod_errors[namespace]
        return SimpleNamespace(
            items=[copy.deepcopy(p) for p in self.pods if p.metadata.namespace == namespace]
        )

    def __getattr__(self, name):
        raise AssertionError(f"health check must not call {name}")


class FakeCustom:
    def __init__(self, usage=None, error=None, pod_usage=None, pod_error=None):
        self.usage = usage if usage is not None else {"gpu-1": {"cpu": "4", "memory": "64Gi"}}
        self.error = error
        # {(namespace, name): {"cpu": "...", "memory": "..."}}
        self.pod_usage = pod_usage or {}
        self.pod_error = pod_error
        self.pod_calls = 0

    def list_cluster_custom_object(self, group, version, plural, **kwargs):
        assert (group, version) == ("metrics.k8s.io", "v1beta1") and plural in {"nodes", "pods"}
        if plural == "pods":
            self.pod_calls += 1
            if self.pod_error:
                raise self.pod_error
            return {
                "items": [
                    {"metadata": {"namespace": ns, "name": name}, "containers": [{"usage": u}]}
                    for (ns, name), u in self.pod_usage.items()
                ]
            }
        if self.error:
            raise self.error
        return {
            "items": [{"metadata": {"name": k}, "usage": v} for k, v in self.usage.items()]
        }

    def __getattr__(self, name):
        raise AssertionError(f"health check must not call {name}")


def run(core=None, custom=None, config=CONFIG, node_names=None, now=NOW, tracker=None):
    core = core or ReadOnlyCore()
    custom = custom if custom is not None else FakeCustom()
    snapshot = collect(core, custom, node_names, now=now, usage_threshold=0.9)
    evaluation = evaluate(snapshot, config, now=now, full_scope=not node_names, tracker=tracker)
    return build_report(snapshot, evaluation, config, node_names=node_names, now=now)


def codes(report, node="gpu-1"):
    return {f["code"]: f for n in report["nodes"] if n["name"] == node for f in n["findings"]}


def node_entry(report, name="gpu-1"):
    return next(n for n in report["nodes"] if n["name"] == name)


# ---- Node health ----


def test_healthy_gpu_node():
    report = run()
    entry = node_entry(report)
    assert report["overall_status"] == "healthy"
    assert entry["findings"] == []
    assert entry["gpu"] == {
        "resource": "nvidia.com/gpu", "expected": 2, "capacity": 2, "allocatable": 2,
        "gpu_node": True, "stale": False, "device_plugin": entry["gpu"]["device_plugin"],
    }
    assert entry["gpu"]["device_plugin"][0]["ready"] is True
    assert entry["resources"]["usage"]["cpu_ratio"] == round(4 / 31, 4)
    assert report["summary"]["gpu"] == {
        "gpu_nodes": 1, "expected_total": 2, "capacity_total": 2, "allocatable_total": 2,
    }
    assert report["incomplete"] is False
    json.dumps(report)


def test_cpu_node_without_gpu_needs_no_device_plugin():
    core = ReadOnlyCore(nodes=[make_node("cpu-1", gpus=None)], pods=[])
    report = run(core, FakeCustom({"cpu-1": {"cpu": "1", "memory": "1Gi"}}), HealthConfig())
    assert node_entry(report, "cpu-1")["status"] == "healthy"
    assert node_entry(report, "cpu-1")["gpu"]["gpu_node"] is False


def test_not_ready_node_is_critical_and_hands_off_to_node_maintenance():
    report = run(ReadOnlyCore(nodes=[make_node(ready="False")]))
    entry = node_entry(report)
    assert entry["status"] == "critical"
    assert codes(report)["node_not_ready"]["evidence"]["reason"] == "KubeletNotReady"
    assert entry["suspected_causes"][0]["cause"] == "kubelet_reports_not_ready"
    assert entry["handoff"] == {
        "skill": "node-maintenance", "first_tool": "observe.node_diagnose", "node_name": "gpu-1",
    }
    assert all(r["auto_executed"] is False for r in entry["recommendations"])
    # A NotReady node naturally lacks metrics; that must not add noise.
    assert "node_metrics_missing" not in codes(report)


def test_unreachable_gpu_node_blames_outage_not_device_plugin():
    # Ready=Unknown: the kubelet stopped reporting, so GPU numbers are frozen old values.
    core = ReadOnlyCore(nodes=[make_node("gpu-worker-1", ready="Unknown", gpus="1")], pods=[])
    report = run(core, FakeCustom({}), HealthConfig())
    entry = node_entry(report, "gpu-worker-1")
    causes = {c["cause"] for c in entry["suspected_causes"]}
    assert "gpu_status_unverifiable_node_not_ready" in causes
    assert "device_plugin_pod_failure" not in causes
    actions = [r["action"] for r in entry["recommendations"]]
    assert len(actions) == len(set(actions))
    assert "gpu_host_check" not in actions and "read_device_plugin_logs" not in actions
    missing = codes(report, "gpu-worker-1")["device_plugin_missing"]["evidence"]
    assert missing["namespaces_checked"] == ["gpu-operator", "kube-system", "nvidia-device-plugin"]
    assert entry["gpu"]["stale"] is True
    text = render_markdown(report)
    assert "| 未設定 / 1 / 1（舊值） |" in text
    assert "| GPU 預期 / capacity / allocatable | 未設定 / 1 / 1 |" in text


HELM_LABELS = {"app.kubernetes.io/instance": "nvdp", "app.kubernetes.io/name": "nvidia-device-plugin"}


def test_pleg_not_ready_with_helm_device_plugin():
    # Reproduces the live gpu-worker-1 state: kubelet still reporting, PLEG unhealthy, device plugin
    # installed by the Helm chart in nvidia-device-plugin next to GPU feature discovery.
    conditions = [
        client.V1NodeCondition(
            type="Ready", status="False", reason="KubeletNotReady", last_heartbeat_time=NOW,
            message="PLEG is not healthy: pleg was last seen active 3m52s ago; threshold is 3m0s",
        )
    ]
    pods = [
        make_plugin("gpu-worker-1", namespace="nvidia-device-plugin",
                    owner_name="nvdp-nvidia-device-plugin", labels=HELM_LABELS),
        make_plugin("gpu-worker-1", ready=False, namespace="nvidia-device-plugin",
                    owner_name="nvdp-nvidia-device-plugin-gpu-feature-discovery", labels=HELM_LABELS),
    ]
    core = ReadOnlyCore(nodes=[make_node("gpu-worker-1", gpus="1", conditions=conditions)], pods=pods)
    report = run(core, FakeCustom({}), HealthConfig(nodes={"gpu-worker-1": 1}))
    entry = node_entry(report, "gpu-worker-1")
    assert set(codes(report, "gpu-worker-1")) == {"node_not_ready"}
    assert [p["name"] for p in entry["gpu"]["device_plugin"]] == ["nvdp-nvidia-device-plugin-gpu-worker-1"]
    assert entry["suspected_causes"][0]["cause"] == "container_runtime_unhealthy"
    assert entry["gpu"]["stale"] is False
    assert "| 1 / 1 / 1 | Ready |" in render_markdown(report)


def test_feature_discovery_alone_is_not_a_device_plugin():
    pods = [make_plugin(namespace="nvidia-device-plugin", labels=HELM_LABELS,
                        owner_name="nvdp-nvidia-device-plugin-gpu-feature-discovery")]
    report = run(ReadOnlyCore(pods=pods))
    assert "device_plugin_missing" in codes(report)


def test_plugin_namespaces_are_configurable(tmp_path):
    path = tmp_path / "expected.yaml"
    path.write_text("device_plugin_namespaces: [gpu-system]\n")
    config = load_config(str(path))
    core = ReadOnlyCore(pods=[make_plugin(namespace="gpu-system")])
    snapshot = collect(core, FakeCustom(), plugin_namespaces=config.device_plugin_namespaces, now=NOW)
    assert snapshot["device_plugin_namespaces_checked"] == ["gpu-system"]
    assert len(snapshot["device_plugin_pods"]) == 1


def test_ready_unknown_does_not_report_every_condition_unknown():
    conditions = [
        client.V1NodeCondition(type=t, status="Unknown", reason="NodeStatusUnknown")
        for t in ("Ready", "MemoryPressure", "DiskPressure", "PIDPressure")
    ]
    report = run(ReadOnlyCore(nodes=[make_node(conditions=conditions)]))
    assert set(codes(report)) == {"node_ready_unknown"}


def test_pressure_network_and_taints():
    conditions = [
        client.V1NodeCondition(type="Ready", status="True", last_heartbeat_time=NOW),
        client.V1NodeCondition(type="DiskPressure", status="True", reason="KubeletHasDiskPressure"),
        client.V1NodeCondition(type="NetworkUnavailable", status="True"),
    ]
    taints = [client.V1Taint(key="node.kubernetes.io/disk-pressure", effect="NoSchedule")]
    report = run(ReadOnlyCore(nodes=[make_node(conditions=conditions, taints=taints)]))
    found = codes(report)
    assert found["disk_pressure"]["severity"] == "warning"
    assert found["network_unavailable"]["severity"] == "critical"
    assert found["problem_taints"]["severity"] == "info"
    causes = {c["cause"] for c in node_entry(report)["suspected_causes"]}
    assert {"node_resource_pressure", "cni_not_ready"} <= causes


def test_cordoned_node_is_warning_without_repair():
    report = run(ReadOnlyCore(nodes=[make_node(unschedulable=True)]))
    entry = node_entry(report)
    assert entry["status"] == "warning"
    assert "node_cordoned" in codes(report)
    detail = " ".join(r["detail"] for r in entry["recommendations"])
    assert "不要直接 uncordon" in detail and "plan=true" in detail


def test_managed_maintenance_cordon_is_informational():
    report = run(
        ReadOnlyCore(
            nodes=[
                make_node(
                    unschedulable=True,
                    annotations={"kubeflow-mcp/maintenance": '{"stage":"drained"}'},
                )
            ]
        )
    )
    assert codes(report)["node_under_managed_maintenance"]["severity"] == "info"
    assert node_entry(report)["status"] == "healthy"


# ---- GPU resources ----


@pytest.mark.parametrize(
    "gpus,allocatable,expected_code,severity",
    [
        ("1", None, "gpu_capacity_below_expected", "critical"),
        (None, None, "gpu_resource_missing", "critical"),
        ("2", "1", "gpu_allocatable_below_capacity", "warning"),
        ("2", "0", "gpu_allocatable_below_capacity", "critical"),
        ("4", None, "gpu_capacity_above_expected", "warning"),
    ],
)
def test_gpu_resource_anomalies(gpus, allocatable, expected_code, severity):
    report = run(ReadOnlyCore(nodes=[make_node(gpus=gpus, allocatable_gpus=allocatable)]))
    assert codes(report)[expected_code]["severity"] == severity


def test_gpu_loss_with_healthy_plugin_points_to_driver_or_hardware():
    report = run(ReadOnlyCore(nodes=[make_node(gpus="1")]))
    causes = {c["cause"] for c in node_entry(report)["suspected_causes"]}
    assert "gpu_lost_at_driver_or_hardware_level" in causes
    assert any("observe.node_diagnose('gpu-1')" in r["detail"] for r in node_entry(report)["recommendations"])


def test_gpu_node_outside_expected_list_respects_strict_mode():
    core = ReadOnlyCore(nodes=[make_node("gpu-9")], pods=[make_plugin("gpu-9")])
    custom = FakeCustom({"gpu-9": {"cpu": "1", "memory": "1Gi"}})
    lenient = run(core, custom, HealthConfig(nodes={"gpu-9-other": 0}))
    strict = run(core, custom, HealthConfig(nodes={"gpu-9-other": 0}, strict=True))
    assert codes(lenient, "gpu-9")["gpu_node_not_in_expected_list"]["severity"] == "info"
    assert codes(strict, "gpu-9")["gpu_node_not_in_expected_list"]["severity"] == "warning"


def test_expected_gpu_node_missing_only_for_full_scope():
    config = HealthConfig(nodes={"gpu-1": 2, "gpu-2": 8})
    full = run(config=config)
    assert full["cluster_findings"][0]["code"] == "expected_gpu_node_missing"
    assert full["overall_status"] == "critical"
    partial = run(config=config, node_names=["gpu-1"])
    assert partial["cluster_findings"] == []


def test_unknown_node_in_targeted_check():
    report = run(node_names=["gpu-404"])
    assert report["cluster_findings"][0]["code"] == "node_not_found"
    assert report["nodes"] == []


# ---- Device plugin ----


def test_device_plugin_missing():
    report = run(ReadOnlyCore(pods=[]))
    assert codes(report)["device_plugin_missing"]["severity"] == "critical"


def test_device_plugin_crashloop_with_gpu_missing():
    core = ReadOnlyCore(
        nodes=[make_node(gpus="0")],
        pods=[make_plugin(ready=False, restarts=12, waiting="CrashLoopBackOff")],
    )
    report = run(core)
    plugin = codes(report)["device_plugin_not_ready"]
    assert plugin["evidence"]["pods"][0]["waiting_reasons"] == ["CrashLoopBackOff"]
    causes = {c["cause"] for c in node_entry(report)["suspected_causes"]}
    assert "device_plugin_failure_gpu_not_registered" in causes


def test_device_plugin_restarting_but_ready_is_warning():
    report = run(ReadOnlyCore(pods=[make_plugin(restarts=7)]))
    assert codes(report)["device_plugin_restarting"]["severity"] == "warning"


def test_kube_system_device_plugin_is_recognized():
    report = run(ReadOnlyCore(pods=[make_plugin(namespace="kube-system")]))
    assert codes(report) == {}


def test_plugin_namespace_forbidden_is_a_data_gap_not_a_failure():
    core = ReadOnlyCore()
    forbidden = ApiException(status=403, reason="Forbidden")
    core.pod_errors = {
        "gpu-operator": forbidden, "kube-system": forbidden, "nvidia-device-plugin": forbidden,
    }
    report = run(core)
    assert "device_plugin_missing" not in codes(report)
    assert codes(report)["device_plugin_status_unknown"]["category"] == "monitoring_data"
    assert {g["reason"] for g in report["data_gaps"]} == {"permission_denied"}
    assert report["incomplete"] is True


def test_one_plugin_namespace_forbidden_still_uses_the_other():
    core = ReadOnlyCore()
    core.pod_errors = {"kube-system": ApiException(status=403, reason="Forbidden")}
    report = run(core)
    assert codes(report) == {}
    assert report["data_gaps"][0]["source"] == "pods/kube-system"


# ---- API access ----


def test_api_unreachable_produces_unknown_report():
    core = ReadOnlyCore()
    core.node_error = MaxRetryError(None, "/api/v1/nodes", "connection refused")
    report = run(core)
    assert report["overall_status"] == "unknown"
    assert report["error"]["reason"] == "kubernetes_api_unreachable"
    assert report["nodes"] == []
    assert "健診失敗" in render_markdown(report)


@pytest.mark.parametrize("status,reason", [(403, "permission_denied"), (401, "unauthorized")])
def test_node_permission_errors(status, reason):
    core = ReadOnlyCore()
    core.node_error = ApiException(status=status, reason="Forbidden")
    report = run(core)
    assert report["error"]["reason"] == reason
    assert report["overall_status"] == "unknown"


# ---- Monitoring data ----


def test_metrics_api_missing_is_reported_as_gap():
    report = run(custom=FakeCustom(error=ApiException(status=404, reason="Not Found")))
    assert report["overall_status"] == "healthy"
    assert report["data_gaps"] == [
        {"source": "metrics.k8s.io/nodes", "reason": "metrics_api_unavailable",
         "api_status": 404, "detail": "Not Found"}
    ]
    assert node_entry(report)["resources"]["usage"] == {"available": False}


def test_node_absent_from_metrics_and_stale_heartbeat():
    old = NOW - timedelta(hours=1)
    report = run(ReadOnlyCore(nodes=[make_node(heartbeat=old)]), FakeCustom({}))
    found = codes(report)
    assert found["node_metrics_missing"]["category"] == "monitoring_data"
    assert found["stale_heartbeat"]["severity"] == "warning"
    causes = {c["cause"] for c in node_entry(report)["suspected_causes"]}
    assert "monitoring_data_incomplete" in causes


def test_missing_ready_condition_and_resources():
    node = make_node(conditions=[])
    node.status.capacity = {}
    node.status.allocatable = {}
    report = run(ReadOnlyCore(nodes=[node], pods=[]), config=HealthConfig())
    found = codes(report)
    assert "ready_condition_missing" in found
    assert len(found["resource_data_missing"]["evidence"]["missing"]) == 6


def make_workload(name, node="gpu-1", namespace="team-a"):
    return client.V1Pod(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace, uid=name),
        spec=client.V1PodSpec(containers=[client.V1Container(name="c")], node_name=node),
        status=client.V1PodStatus(phase="Running"),
    )


def busy_cluster(pod_cpu):
    pods = [make_plugin()] + [make_workload(n) for n in pod_cpu]
    usage = {("team-a", n): {"cpu": c, "memory": "1Gi"} for n, c in pod_cpu.items()}
    custom = FakeCustom({"gpu-1": {"cpu": "30", "memory": "100Gi"}}, pod_usage=usage)
    return ReadOnlyCore(pods=pods), custom


def test_single_sample_high_usage_is_only_info():
    core, custom = busy_cluster({"train": "24", "etl": "4"})
    report = run(core, custom)
    finding = codes(report)["high_cpu_usage"]
    assert finding["severity"] == "info" and node_entry(report)["status"] == "healthy"
    assert "單次取樣" in finding["message"]
    assert finding["evidence"]["tracked"] is False
    assert "high_memory_usage" not in codes(report)


def test_sustained_high_usage_escalates_to_warning_and_resets():
    tracker = UsageTracker()
    core, custom = busy_cluster({"train": "24"})
    for i in range(4):
        report = run(core, custom, tracker=tracker)
        assert codes(report)["high_cpu_usage"]["severity"] == "info"
        assert f"連續 {i + 1}/5 次" in codes(report)["high_cpu_usage"]["message"]
    report = run(core, custom, tracker=tracker)
    finding = codes(report)["high_cpu_usage"]
    assert finding["severity"] == "warning" and finding["evidence"]["sustained"] is True
    assert node_entry(report)["status"] == "warning"
    calm = FakeCustom({"gpu-1": {"cpu": "4", "memory": "1Gi"}})
    run(core, calm, tracker=tracker)  # one normal sample resets the streak
    assert codes(run(core, custom, tracker=tracker))["high_cpu_usage"]["evidence"]["consecutive_checks"] == 1


def test_top_pods_explain_high_usage():
    core, custom = busy_cluster({"train": "24", "etl": "4", "idle": "0"})
    report = run(core, custom)
    pods = codes(report)["high_cpu_usage"]["evidence"]["top_pods"]
    assert [p["name"] for p in pods] == ["train", "etl"]  # zero-usage pods are dropped
    assert pods[0]["share_of_node"] == round(24 / 30, 4)
    cause = node_entry(report)["suspected_causes"][0]
    assert cause["cause"] == "single_workload_dominates_cpu"
    assert "team-a/train" in cause["description"] and "短暫高峰" in cause["description"]
    assert cause["confidence"] == pytest.approx(0.55)  # not sustained: ranked lower
    assert cause["confidence_basis"] == "heuristic_rule"
    assert any("team-a/train" in r["detail"] for r in node_entry(report)["recommendations"])
    text = render_markdown(report)
    assert "team-a/train：24.0 核，佔節點 80%" in text and "未經統計校準" in text


def test_spread_usage_lists_several_pods():
    core, custom = busy_cluster({"a": "10", "b": "10", "c": "9"})
    cause = node_entry(run(core, custom))["suspected_causes"][0]
    assert cause["cause"] == "many_workloads_cpu" and "team-a/a" in cause["description"]


def test_top_pods_unavailable_is_a_gap_and_says_source_unknown():
    core, _ = busy_cluster({"train": "24"})
    custom = FakeCustom({"gpu-1": {"cpu": "30", "memory": "1Gi"}},
                        pod_error=ApiException(status=403, reason="Forbidden"))
    report = run(core, custom)
    assert report["data_gaps"][0]["source"] == "metrics.k8s.io/pods"
    assert codes(report)["high_cpu_usage"]["evidence"]["top_pods"] is None
    assert node_entry(report)["suspected_causes"][0]["cause"] == "high_cpu_usage_source_unknown"


def test_handoff_prompt_carries_evidence_and_approval_rules():
    core, custom = busy_cluster({"train": "24"})
    report = run(core, custom)
    prompt = handoff_prompt(report, "gpu-1")
    assert "Node 健診報告 20261028T040000Z" in prompt
    assert "high_cpu_usage" in prompt and "top team-a/train：24.0 核" in prompt
    assert "（證據不足，僅供參考）" in prompt
    assert 'observe.node_diagnose("gpu-1")' in prompt
    assert "plan=true" in prompt and "一律先問我" in prompt
    assert "history_signals" in prompt
    with pytest.raises(KeyError):
        handoff_prompt(report, "missing")


def test_handoff_prompt_includes_node_timeline():
    report = run(ReadOnlyCore(nodes=[make_node(ready="False")]))
    events = [
        {"at": "2026-10-28T06:22:02+00:00", "kind": "status", "node": "gpu-1",
         "text": "gpu-1 狀態 healthy → critical"},
        {"at": "2026-10-28T06:19:08+00:00", "kind": "status", "node": "gpu-1",
         "text": "gpu-1 狀態 critical → healthy"},
        {"at": "2026-10-28T06:10:00+00:00", "kind": "status", "node": "other",
         "text": "other 狀態 healthy → warning"},
    ]
    prompt = handoff_prompt(report, "gpu-1", events)
    assert "狀態變化 2 次" in prompt
    assert "gpu-1 狀態 healthy → critical" in prompt and "other" not in prompt
    assert handoff_prompt(report, "gpu-1", []).count("近期變化") == 0


def test_pod_metrics_are_only_read_when_a_node_is_busy():
    custom = FakeCustom()
    run(custom=custom)
    assert custom.pod_calls == 0


def test_high_usage():
    report = run(custom=FakeCustom({"gpu-1": {"cpu": "30", "memory": "100Gi"}}))
    assert "high_cpu_usage" in codes(report)
    assert "high_memory_usage" not in codes(report)


# ---- Config ----


def test_load_config_yaml_patterns_and_inventory(tmp_path):
    expected = tmp_path / "expected.yaml"
    expected.write_text(
        "strict: true\nnodes:\n  gpu-1: 4\npatterns:\n  'dgx-*': 8\n"
        "thresholds:\n  device_plugin_restart_warning: 3\n"
    )
    inventory = tmp_path / "nodes.json"
    inventory.write_text(json.dumps({"gpu-1": {"gpu_expected": 2}, "gpu-2": {"gpu_expected": 1}}))
    config = load_config(str(expected), str(inventory))
    assert config.expected_for("gpu-1") == 4  # explicit file overrides inventory
    assert config.expected_for("gpu-2") == 1
    assert config.expected_for("dgx-07") == 8
    assert config.expected_for("cpu-1") is None
    assert config.strict and config.thresholds["device_plugin_restart_warning"] == 3


@pytest.mark.parametrize(
    "text",
    ["nodes:\n  a: -1\n", "nodes:\n  a: two\n", "unknown: 1\n", "thresholds:\n  bogus: 1\n",
     "strict: maybe\n", "- a\n", "device_plugin_namespaces: []\n",
     "device_plugin_namespaces: [Bad_NS]\n"],
)
def test_load_config_rejects_invalid(tmp_path, text):
    path = tmp_path / "bad.yaml"
    path.write_text(text)
    with pytest.raises(ValueError):
        load_config(str(path))


# ---- Reports & history ----


def test_report_comparison_new_resolved_persisting():
    old = run(ReadOnlyCore(nodes=[make_node(unschedulable=True, gpus="1")]))
    later = NOW + timedelta(hours=4)
    new = run(ReadOnlyCore(nodes=[make_node(heartbeat=later)], pods=[]), now=later)
    diff = compare_reports(old, new)
    assert {f["code"] for f in diff["resolved_findings"]} == {
        "node_cordoned", "gpu_capacity_below_expected",
    }
    assert {f["code"] for f in diff["new_findings"]} == {"device_plugin_missing"}
    assert diff["gpu_changes"] == [
        {"node": "gpu-1", "capacity": [1, 2], "allocatable": [1, 2]}
    ]
    assert diff["node_status_changes"] == []  # critical before and after


def test_partial_report_comparison_ignores_unchecked_nodes():
    nodes = [make_node(), make_node("gpu-2", ready="False")]
    pods = [make_plugin(), make_plugin("gpu-2")]
    config = HealthConfig(nodes={"gpu-1": 2, "gpu-2": 2})
    full = run(ReadOnlyCore(nodes, pods), FakeCustom(), config)
    partial = run(ReadOnlyCore(nodes, pods), FakeCustom(), config, node_names=["gpu-1"],
                  now=NOW + timedelta(hours=1))
    diff = compare_reports(full, partial)
    assert diff["scope"] == "shared_nodes_only"
    assert diff["resolved_findings"] == [] and diff["nodes_removed"] == []


def test_store_save_latest_list_compare_and_prune(tmp_path):
    store = ReportStore(str(tmp_path))
    first = run(ReadOnlyCore(nodes=[make_node(ready="False")]))
    store.save(first)
    second = run(now=NOW + timedelta(hours=4))
    second_with_diff = build_report(
        collect(ReadOnlyCore(), FakeCustom(), now=NOW + timedelta(hours=4)),
        evaluate(collect(ReadOnlyCore(), FakeCustom(), now=NOW), CONFIG, now=NOW),
        CONFIG, now=NOW + timedelta(hours=4), previous=store.previous_full(),
    )
    assert second_with_diff["comparison"]["overall_status"] == {"from": "critical", "to": "healthy"}
    store.save(second)
    partial = run(node_names=["gpu-1"], now=NOW + timedelta(hours=5))
    store.save(partial)
    assert store.latest()["report_id"] == second["report_id"]  # partial does not replace latest
    assert [r["report_id"] for r in store.list()] == [
        partial["report_id"], second["report_id"], first["report_id"],
    ]
    assert store.previous_full(before=second["report_id"])["report_id"] == first["report_id"]
    assert (tmp_path / "latest.md").read_text().startswith("# Node 健診報告")
    removed = store.prune(1, now=NOW + timedelta(days=1, hours=2))
    assert removed == [first["report_id"]]


def test_failed_reports_are_never_used_as_comparison_baseline(tmp_path):
    store = ReportStore(str(tmp_path))
    good = run()
    store.save(good)
    core = ReadOnlyCore()
    core.node_error = MaxRetryError(None, "/api/v1/nodes", "down")
    store.save(run(core, now=NOW + timedelta(hours=4)))
    assert store.latest()["overall_status"] == "unknown"
    assert store.previous_full()["report_id"] == good["report_id"]


def test_duplicate_report_ids_get_a_suffix(tmp_path):
    store = ReportStore(str(tmp_path))
    store.save(run())
    duplicate = run()
    store.save(duplicate)
    assert duplicate["report_id"].endswith("-1")
    assert len(store.report_ids()) == 2


def test_markdown_contains_attention_table_and_gaps():
    core = ReadOnlyCore(nodes=[make_node(), make_node("gpu-2", gpus="1")],
                        pods=[make_plugin(), make_plugin("gpu-2")])
    report = run(core, FakeCustom(error=ApiException(status=403, reason="Forbidden")),
                 HealthConfig(nodes={"gpu-1": 2, "gpu-2": 2}))
    text = render_markdown(report)
    assert "### gpu-2 — 🔴 異常" in text
    assert "| gpu-1 | 🟢 正常 | True | 可排程 | 2 / 2 / 2 | Ready | 0 |" in text
    assert "## 資料缺口" in text and "不會自動執行" in text


# ---- CLI ----


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    # The CLI uses the real clock, so the heartbeat must be current too.
    core = ReadOnlyCore(nodes=[make_node(heartbeat=datetime.now(timezone.utc))])
    monkeypatch.setattr(cli, "_load_clients", lambda args: (core, FakeCustom()))
    monkeypatch.delenv("KUBEFLOW_MCP_NODE_CONFIG", raising=False)
    monkeypatch.delenv("NODE_HEALTH_LOG_JSON", raising=False)
    expected = tmp_path / "expected.yaml"
    expected.write_text("nodes:\n  gpu-1: 2\n")
    monkeypatch.setenv("NODE_HEALTH_EXPECTED_GPUS", str(expected))
    return SimpleNamespace(core=core, dir=str(tmp_path / "reports"))


def test_cli_check_latest_compare_and_ingest(cli_env, capsys, tmp_path):
    base = ["--report-dir", cli_env.dir]
    assert cli.main(base + ["check", "--log-json"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("node-health ") and "HEALTHY" in out
    log_line = next(line for line in out.splitlines() if line.startswith(cli.LOG_MARKER))

    cli_env.core.nodes = [make_node(ready="False")]
    assert cli.main(base + ["check", "--fail-on", "critical"]) == 1
    capsys.readouterr()
    assert cli.main(base + ["compare", "--output", "json"]) == 0
    diff = json.loads(capsys.readouterr().out)
    assert [f["code"] for f in diff["new_findings"]] == ["node_not_ready"]

    assert cli.main(base + ["latest", "--output", "markdown"]) == 0
    assert "🔴 異常" in capsys.readouterr().out

    other = str(tmp_path / "operator-copy")
    logs = tmp_path / "job.log"
    logs.write_text("some log line\n" + log_line + "\n")
    assert cli.main(["--report-dir", other, "ingest", str(logs)]) == 0
    assert cli.main(["--report-dir", other, "ingest", str(logs)]) == 0  # idempotent
    assert len(ReportStore(other).report_ids()) == 1


def test_cli_exit_code_2_when_api_unreachable(cli_env, capsys):
    cli_env.core.node_error = MaxRetryError(None, "/api/v1/nodes", "refused")
    assert cli.main(["--report-dir", cli_env.dir, "check"]) == 2
    assert "UNKNOWN (kubernetes_api_unreachable" in capsys.readouterr().out


def test_cli_missing_kubeconfig_is_structured(monkeypatch, tmp_path, capsys):
    def no_config(args):
        raise ConfigException("Invalid kube-config file. No configuration found.")

    monkeypatch.setattr(cli, "_load_clients", no_config)
    assert cli.main(["--report-dir", str(tmp_path), "check", "--output", "json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["error"]["reason"] == "kubernetes_configuration_unavailable"


def test_cli_rejects_bad_node_names_and_config(cli_env, monkeypatch, tmp_path):
    assert cli.main(["--report-dir", cli_env.dir, "check", "--node", "bad;rm -rf"]) == 3
    bad = tmp_path / "bad.yaml"
    bad.write_text("nodes:\n  a: -2\n")
    monkeypatch.setenv("NODE_HEALTH_EXPECTED_GPUS", str(bad))
    assert cli.main(["--report-dir", cli_env.dir, "check"]) == 3


def test_cli_no_save_writes_nothing(cli_env, tmp_path):
    assert cli.main(["--report-dir", cli_env.dir, "check", "--no-save"]) == 0
    assert not (tmp_path / "reports").exists()


def test_cli_ingest_rejects_garbage(tmp_path):
    garbage = tmp_path / "x.log"
    garbage.write_text("not a report")
    assert cli.main(["--report-dir", str(tmp_path), "ingest", str(garbage)]) == 3
