from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import yaml
from kubernetes.utils import parse_quantity

from kubeflow_mcp.node_health.collect import DEFAULT_PLUGIN_NAMESPACES, DEVICE_PLUGIN_LABELS

GPU_RESOURCE = "nvidia.com/gpu"
DEFAULT_THRESHOLDS = {
    "heartbeat_stale_seconds": 900,
    "cpu_usage_warning": 0.9,
    "memory_usage_warning": 0.9,
    "device_plugin_restart_warning": 5,
    # A usage finding becomes a warning only after this many consecutive checks over threshold.
    "usage_sustain_checks": 5,
}
SEVERITY_RANK = {"info": 1, "warning": 2, "critical": 3}
PRESSURE_CONDITIONS = {
    "MemoryPressure": "memory_pressure",
    "DiskPressure": "disk_pressure",
    "PIDPressure": "pid_pressure",
}
PROBLEM_TAINTS = {
    "node.kubernetes.io/not-ready",
    "node.kubernetes.io/unreachable",
    "node.kubernetes.io/memory-pressure",
    "node.kubernetes.io/disk-pressure",
    "node.kubernetes.io/pid-pressure",
    "node.kubernetes.io/network-unavailable",
}
CORE_RESOURCES = ("cpu", "memory", "pods")
PLUGIN_LABEL_TEXT = tuple(f"{key}={value}" for key, value in DEVICE_PLUGIN_LABELS)
_NAMESPACE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PLUGIN_FAILURE_REASONS = {
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "CreateContainerConfigError",
    "CreateContainerError",
}


USAGE_KEYS = {"high_cpu_usage": ("cpu", "CPU"), "high_memory_usage": ("memory", "記憶體")}
TOP_PODS = 5


class UsageTracker:
    """Consecutive over-threshold checks per (node, resource).

    Only long-running processes (serve / watch) keep one; a one-shot check has no
    history and reports usage as a single sample.
    """

    def __init__(self) -> None:
        self._streaks: Dict[Tuple[str, str], int] = {}

    def update(self, node: str, key: str, over: bool) -> int:
        streak = self._streaks.get((node, key), 0) + 1 if over else 0
        self._streaks[(node, key)] = streak
        return streak


@dataclass
class HealthConfig:
    nodes: Dict[str, int] = field(default_factory=dict)
    patterns: List[Tuple[str, int]] = field(default_factory=list)
    strict: bool = False
    gpu_resource: str = GPU_RESOURCE
    thresholds: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    device_plugin_namespaces: List[str] = field(
        default_factory=lambda: list(DEFAULT_PLUGIN_NAMESPACES)
    )
    sources: List[str] = field(default_factory=list)

    @property
    def has_expectations(self) -> bool:
        return bool(self.nodes or self.patterns)

    def expected_for(self, name: str) -> Optional[int]:
        if name in self.nodes:
            return self.nodes[name]
        for pattern, count in self.patterns:
            if fnmatch.fnmatchcase(name, pattern):
                return count
        return None


def _gpu_count(value: Any, where: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{where} must be a nonnegative integer")
    return value


def load_config(path: Optional[str] = None, inventory_path: Optional[str] = None) -> HealthConfig:
    """Load the expected-GPU list (YAML or JSON).

    ``inventory_path`` is the existing node-maintenance inventory
    (``KUBEFLOW_MCP_NODE_CONFIG``); its ``gpu_expected`` values are used for
    nodes the expected-GPU file does not list.
    """
    config = HealthConfig()
    if inventory_path:
        with open(inventory_path, encoding="utf-8") as stream:
            inventory = json.load(stream)
        if not isinstance(inventory, dict):
            raise ValueError("Node inventory must be an object")
        for name, entry in inventory.items():
            if isinstance(entry, dict) and "gpu_expected" in entry:
                config.nodes[name] = _gpu_count(entry["gpu_expected"], f"{name}.gpu_expected")
        config.sources.append(inventory_path)
    if not path:
        return config
    with open(path, encoding="utf-8") as stream:
        raw = yaml.safe_load(stream) or {}
    if not isinstance(raw, dict):
        raise ValueError("Expected-GPU config must be a mapping")
    unknown = set(raw) - {
        "nodes", "patterns", "strict", "gpu_resource", "thresholds", "device_plugin_namespaces",
    }
    if unknown:
        raise ValueError(f"Unknown expected-GPU config keys: {sorted(unknown)}")
    nodes = raw.get("nodes") or {}
    patterns = raw.get("patterns") or {}
    if not isinstance(nodes, dict) or not isinstance(patterns, dict):
        raise ValueError("nodes and patterns must be mappings of name to GPU count")
    for name, count in nodes.items():
        config.nodes[str(name)] = _gpu_count(count, f"nodes.{name}")
    config.patterns = [
        (str(pattern), _gpu_count(count, f"patterns.{pattern}"))
        for pattern, count in patterns.items()
    ]
    strict = raw.get("strict", False)
    if not isinstance(strict, bool):
        raise ValueError("strict must be true or false")
    config.strict = strict
    resource = raw.get("gpu_resource", GPU_RESOURCE)
    if not isinstance(resource, str) or not resource:
        raise ValueError("gpu_resource must be a resource name")
    config.gpu_resource = resource
    thresholds = raw.get("thresholds") or {}
    if not isinstance(thresholds, dict) or set(thresholds) - set(DEFAULT_THRESHOLDS):
        raise ValueError(f"thresholds may only contain {sorted(DEFAULT_THRESHOLDS)}")
    for key, value in thresholds.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"thresholds.{key} must be a positive number")
        config.thresholds[key] = value
    namespaces = raw.get("device_plugin_namespaces", config.device_plugin_namespaces)
    if (
        not isinstance(namespaces, list)
        or not namespaces
        or any(not isinstance(n, str) or not _NAMESPACE_RE.fullmatch(n) for n in namespaces)
    ):
        raise ValueError("device_plugin_namespaces must be a non-empty list of namespace names")
    config.device_plugin_namespaces = namespaces
    config.sources.append(path)
    return config


def _finding(
    code: str, severity: str, category: str, message: str, node: Optional[str], **evidence: Any
) -> Dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "category": category,
        "node": node,
        "message": message,
        "evidence": evidence,
    }


def _quantity(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return parse_quantity(value)
    except (ValueError, TypeError):
        return None


def _int_quantity(value: Any) -> Optional[int]:
    parsed = _quantity(value)
    return int(parsed) if parsed is not None else None


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _condition_findings(
    record: Dict[str, Any], config: HealthConfig, now: datetime
) -> List[Dict[str, Any]]:
    name = record["name"]
    conditions = {c["type"]: c for c in record["conditions"]}
    findings = []
    ready = conditions.get("Ready")
    if ready is None:
        findings.append(
            _finding(
                "ready_condition_missing",
                "warning",
                "monitoring_data",
                "Node 沒有 Ready condition，無法判斷 kubelet 狀態",
                name,
            )
        )
    elif ready["status"] == "False":
        findings.append(
            _finding(
                "node_not_ready",
                "critical",
                "node_condition",
                "Node 為 NotReady",
                name,
                reason=ready["reason"],
                condition_message=ready["message"],
                since=ready["last_transition_time"],
            )
        )
    elif ready["status"] != "True":
        findings.append(
            _finding(
                "node_ready_unknown",
                "critical",
                "node_condition",
                "Node Ready 狀態為 Unknown，kubelet 可能已停止回報",
                name,
                reason=ready["reason"],
                condition_message=ready["message"],
                since=ready["last_transition_time"],
            )
        )
    ready_true = ready is not None and ready["status"] == "True"
    for condition_type, code in PRESSURE_CONDITIONS.items():
        condition = conditions.get(condition_type)
        if condition is None:
            continue
        if condition["status"] == "True":
            findings.append(
                _finding(
                    code,
                    "warning",
                    "node_condition",
                    f"Node 回報 {condition_type}",
                    name,
                    reason=condition["reason"],
                    condition_message=condition["message"],
                )
            )
        elif condition["status"] != "False" and ready_true:
            # When Ready is not True every condition becomes Unknown; that is already reported.
            findings.append(
                _finding(
                    "condition_unknown",
                    "warning",
                    "monitoring_data",
                    f"{condition_type} 狀態為 {condition['status']}",
                    name,
                    condition=condition_type,
                )
            )
    network = conditions.get("NetworkUnavailable")
    if network is not None and network["status"] == "True":
        findings.append(
            _finding(
                "network_unavailable",
                "critical",
                "node_condition",
                "Node 回報 NetworkUnavailable",
                name,
                reason=network["reason"],
                condition_message=network["message"],
            )
        )
    heartbeat = _parse_time(ready["last_heartbeat_time"]) if ready else None
    limit = config.thresholds["heartbeat_stale_seconds"]
    if ready_true and heartbeat is not None and (now - heartbeat).total_seconds() > limit:
        findings.append(
            _finding(
                "stale_heartbeat",
                "warning",
                "monitoring_data",
                "Ready condition 的 heartbeat 過舊，狀態可能不是最新",
                name,
                last_heartbeat_time=ready["last_heartbeat_time"],
                threshold_seconds=limit,
            )
        )
    return findings


def _scheduling_findings(
    record: Dict[str, Any], has_critical: bool
) -> List[Dict[str, Any]]:
    name = record["name"]
    findings = []
    if record["unschedulable"]:
        if record["maintenance"]:
            findings.append(
                _finding(
                    "node_under_managed_maintenance",
                    "info",
                    "scheduling",
                    "Node 由 kubeflow-mcp 維護流程 cordon 中",
                    name,
                    maintenance=record["maintenance"],
                )
            )
        else:
            findings.append(
                _finding(
                    "node_cordoned",
                    "warning",
                    "scheduling",
                    "Node 已 cordon（unschedulable），新的 Pod 不會排到這台",
                    name,
                )
            )
    taints = [t for t in record["taints"] if t["key"] in PROBLEM_TAINTS]
    if taints:
        findings.append(
            _finding(
                "problem_taints",
                "info" if has_critical else "warning",
                "scheduling",
                "Node 帶有系統異常 taint",
                name,
                taints=taints,
            )
        )
    return findings


def _top_pods(pods: List[Dict[str, Any]], key: str, node_used: float) -> List[Dict[str, Any]]:
    ranked = sorted(pods, key=lambda p: p[key], reverse=True)[:TOP_PODS]
    return [
        {
            "namespace": p["namespace"],
            "name": p["name"],
            "usage": round(p[key], 3) if key == "cpu" else int(p[key]),
            "share_of_node": round(p[key] / node_used, 4) if node_used else None,
        }
        for p in ranked
        if p[key] > 0
    ]


def _resource_findings(
    record: Dict[str, Any],
    metrics: Optional[Dict[str, Dict[str, str]]],
    config: HealthConfig,
    ready_true: bool,
    top_pods: Optional[List[Dict[str, Any]]] = None,
    tracker: Optional[UsageTracker] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    name = record["name"]
    findings = []
    missing = sorted(
        f"{section}.{key}"
        for section in ("capacity", "allocatable")
        for key in CORE_RESOURCES
        if _quantity(record[section].get(key)) is None
    )
    if missing:
        findings.append(
            _finding(
                "resource_data_missing",
                "warning",
                "monitoring_data",
                "Node 缺少 capacity/allocatable 資源資訊",
                name,
                missing=missing,
            )
        )
    usage: Dict[str, Any] = {"available": False}
    if metrics is not None:
        node_usage = metrics.get(name)
        if node_usage is None:
            if ready_true:
                findings.append(
                    _finding(
                        "node_metrics_missing",
                        "warning",
                        "monitoring_data",
                        "metrics API 沒有這台 Node 的用量資料",
                        name,
                    )
                )
        else:
            usage = {"available": True, "raw": node_usage}
            for key, code, label in (
                ("cpu", "high_cpu_usage", "CPU"),
                ("memory", "high_memory_usage", "記憶體"),
            ):
                used = _quantity(node_usage.get(key))
                total = _quantity(record["allocatable"].get(key))
                if used is None or not total:
                    continue
                ratio = float(used / total)
                usage[f"{key}_ratio"] = round(ratio, 4)
                threshold = config.thresholds[f"{key}_usage_warning"]
                over = ratio >= threshold
                streak = tracker.update(name, key, over) if tracker else int(over)
                if not over:
                    continue
                required = int(config.thresholds["usage_sustain_checks"])
                sustained = tracker is not None and streak >= required
                if sustained:
                    message = f"{label} 用量 {ratio:.0%}，已連續 {streak} 次檢查超過門檻 {threshold:.0%}"
                elif tracker is not None:
                    message = (
                        f"{label} 用量 {ratio:.0%} 超過門檻 {threshold:.0%}"
                        f"（連續 {streak}/{required} 次，尚未判定為持續）"
                    )
                else:
                    message = f"{label} 用量 {ratio:.0%} 超過門檻 {threshold:.0%}（單次取樣，無法判斷是否持續）"
                findings.append(
                    _finding(
                        code,
                        "warning" if sustained else "info",
                        "resource",
                        message,
                        name,
                        ratio=round(ratio, 4),
                        threshold=threshold,
                        consecutive_checks=streak,
                        required_checks=required,
                        sustained=sustained,
                        tracked=tracker is not None,
                        top_pods=_top_pods(top_pods, key, float(used))
                        if top_pods is not None
                        else None,
                    )
                )
    return findings, usage


def _gpu_findings(
    record: Dict[str, Any],
    plugin_pods: List[Dict[str, Any]],
    plugin_namespaces: List[str],
    config: HealthConfig,
    status_current: bool,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    name = record["name"]
    plugin_data_available = bool(plugin_namespaces)
    resource = config.gpu_resource
    capacity = _int_quantity(record["capacity"].get(resource))
    allocatable = _int_quantity(record["allocatable"].get(resource))
    expected = config.expected_for(name)
    findings = []
    if expected is None:
        if capacity and config.has_expectations:
            findings.append(
                _finding(
                    "gpu_node_not_in_expected_list",
                    "warning" if config.strict else "info",
                    "gpu",
                    "Node 有 GPU 但不在預期 GPU 清單中",
                    name,
                    capacity=capacity,
                )
            )
    elif expected > 0 and capacity is None:
        findings.append(
            _finding(
                "gpu_resource_missing",
                "critical",
                "gpu",
                f"預期 {expected} 張 GPU，但 Node 沒有 {resource} 資源",
                name,
                expected=expected,
            )
        )
    elif capacity is not None and capacity < expected:
        findings.append(
            _finding(
                "gpu_capacity_below_expected",
                "critical",
                "gpu",
                f"GPU capacity {capacity} 少於預期 {expected}",
                name,
                expected=expected,
                capacity=capacity,
            )
        )
    elif capacity is not None and capacity > expected:
        findings.append(
            _finding(
                "gpu_capacity_above_expected",
                "warning",
                "gpu",
                f"GPU capacity {capacity} 多於預期 {expected}，預期清單可能過時",
                name,
                expected=expected,
                capacity=capacity,
            )
        )
    if capacity:
        if allocatable is None or allocatable < capacity:
            findings.append(
                _finding(
                    "gpu_allocatable_below_capacity",
                    "critical" if not allocatable else "warning",
                    "gpu",
                    f"GPU allocatable {allocatable or 0} 少於 capacity {capacity}",
                    name,
                    capacity=capacity,
                    allocatable=allocatable,
                )
            )
    gpu_node = bool((expected or 0) > 0 or capacity)
    own_pods = [p for p in plugin_pods if p["node"] == name]
    if gpu_node:
        if not plugin_data_available:
            findings.append(
                _finding(
                    "device_plugin_status_unknown",
                    "warning",
                    "monitoring_data",
                    "無法讀取 NVIDIA device plugin Pod，GPU 註冊狀態只能部分判斷",
                    name,
                )
            )
        elif not own_pods:
            findings.append(
                _finding(
                    "device_plugin_missing",
                    "critical",
                    "device_plugin",
                    "GPU Node 上找不到 NVIDIA device plugin Pod",
                    name,
                    namespaces_checked=plugin_namespaces,
                    labels_matched=list(PLUGIN_LABEL_TEXT),
                )
            )
        elif not any(p["ready"] for p in own_pods):
            findings.append(
                _finding(
                    "device_plugin_not_ready",
                    "critical",
                    "device_plugin",
                    "NVIDIA device plugin Pod 不是 Ready",
                    name,
                    pods=own_pods,
                )
            )
        else:
            limit = config.thresholds["device_plugin_restart_warning"]
            restarting = [
                p
                for p in own_pods
                if p["restarts"] >= limit or set(p["waiting_reasons"]) & PLUGIN_FAILURE_REASONS
            ]
            if restarting:
                findings.append(
                    _finding(
                        "device_plugin_restarting",
                        "warning",
                        "device_plugin",
                        f"NVIDIA device plugin 重啟次數達 {limit} 次以上或有失敗狀態",
                        name,
                        pods=restarting,
                    )
                )
    gpu = {
        "resource": resource,
        "expected": expected,
        "capacity": capacity,
        "allocatable": allocatable,
        "gpu_node": gpu_node,
        # Only a kubelet that stopped reporting (Ready=Unknown / old heartbeat) leaves old values.
        "stale": gpu_node and not status_current,
        "device_plugin": own_pods if plugin_data_available else None,
    }
    return findings, gpu


def _cause(cause: str, confidence: float, based_on: List[str], description: str) -> Dict[str, Any]:
    return {
        "cause": cause,
        # Hand-assigned per rule to rank causes; not calibrated against outcomes.
        "confidence": confidence,
        "confidence_basis": "heuristic_rule",
        "based_on": based_on,
        "description": description,
    }


def _usage_cause(finding: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    key, label = USAGE_KEYS[finding["code"]]
    evidence = finding["evidence"]
    pods = evidence.get("top_pods")
    # A single sample may be a short spike, so it ranks lower than sustained usage.
    penalty = 0.0 if evidence.get("sustained") else 0.2
    unit = "核" if key == "cpu" else "GiB"

    def amount(pod: Dict[str, Any]) -> str:
        value = pod["usage"] if key == "cpu" else pod["usage"] / 1024**3
        return f"{value:.1f} {unit}"

    if pods and (pods[0]["share_of_node"] or 0) >= 0.5:
        top = pods[0]
        target = f"{top['namespace']}/{top['name']}"
        cause = _cause(
            f"single_workload_dominates_{key}",
            0.75 - penalty,
            [finding["code"]],
            f"{label}用量主要來自 {target}（{amount(top)}，佔這台節點 {top['share_of_node']:.0%}）",
        )
        rec = _recommendation(
            f"review_top_{key}_pod",
            f"確認 {target} 的{label}用量是否符合預期（例如訓練或資料前處理）；"
            "不符合時再和負責人討論 requests/limits 或排程",
        )
    elif pods:
        listed = "、".join(f"{p['namespace']}/{p['name']}（{amount(p)}）" for p in pods[:3])
        cause = _cause(
            f"many_workloads_{key}",
            0.6 - penalty,
            [finding["code"]],
            f"{label}用量分散在多個 Pod，前幾名：{listed}",
        )
        rec = _recommendation(
            f"review_{key}_requests",
            f"比較前幾名 Pod 的 {key} requests 與實際用量，確認節點是否被超額排程",
        )
    else:
        cause = _cause(
            f"high_{key}_usage_source_unknown",
            0.5 - penalty,
            [finding["code"]],
            f"節點{label}負載偏高；沒有 Pod 用量資料，無法判斷來源",
        )
        rec = _recommendation(
            f"find_top_{key}_pods",
            f"唯讀執行 kubectl top pods -A --sort-by={key} 找出用量來源",
        )
    if not evidence.get("sustained"):
        cause["description"] += "；目前只是單次或尚未持續的超標，可能是短暫高峰"
    return cause, rec


def _recommendation(action: str, detail: str, skill: Optional[str] = None) -> Dict[str, Any]:
    return {"action": action, "detail": detail, "skill": skill, "auto_executed": False}


def _not_ready_cause(finding: Dict[str, Any]) -> Dict[str, Any]:
    """Interpret Ready=False, where the kubelet is still reporting and says why."""
    evidence = finding["evidence"]
    lowered = f"{evidence.get('reason') or ''} {evidence.get('condition_message') or ''}".lower()
    if "pleg" in lowered:
        return _cause(
            "container_runtime_unhealthy",
            0.75,
            ["node_not_ready"],
            "kubelet 仍在回報，但 PLEG 不健康：container runtime（containerd）回應過慢或卡住，"
            "常見於 runtime 異常、容器數量過多或磁碟 I/O 壅塞",
        )
    if "networkpluginnotready" in lowered or "cni" in lowered or "network plugin" in lowered:
        return _cause(
            "cni_not_ready", 0.75, ["node_not_ready"], "kubelet 回報網路外掛（CNI）未就緒"
        )
    if "container runtime" in lowered:
        return _cause(
            "container_runtime_down", 0.8, ["node_not_ready"], "kubelet 回報 container runtime 停止"
        )
    return _cause(
        "kubelet_reports_not_ready",
        0.6,
        ["node_not_ready"],
        "kubelet 仍在回報但判定 NotReady，原因請看 condition message",
    )


def diagnose(
    findings: List[Dict[str, Any]], node: Optional[str]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Map findings to suspected causes and recommendations. Never performs actions."""
    by_code = {f["code"]: f for f in findings}
    present = set(by_code)
    causes = []
    recs = []
    target = node or "<node>"
    not_ready = sorted(present & {"node_not_ready", "node_ready_unknown"})
    if "node_ready_unknown" in present:
        causes.append(
            _cause(
                "kubelet_stopped_reporting",
                0.8,
                ["node_ready_unknown"],
                "kubelet 停止回報（Ready=Unknown）：節點網路中斷、kubelet 停止或主機當機；"
                "目前只有 API 證據，需主機層確認",
            )
        )
    elif "node_not_ready" in present:
        causes.append(_not_ready_cause(by_code["node_not_ready"]))
    if not_ready:
        recs.append(
            _recommendation(
                "node_diagnose",
                f"載入 node-maintenance，先呼叫 observe.node_diagnose('{target}') 取得 kubelet/"
                "containerd 服務狀態與 Node events；主機檢查 unavailable 時不可推論需要 reboot",
                "node-maintenance",
            )
        )
    pressure = sorted(present & set(PRESSURE_CONDITIONS.values()))
    if pressure:
        causes.append(
            _cause(
                "node_resource_pressure",
                0.8,
                pressure,
                "kubelet 回報資源壓力，可能開始驅逐 Pod",
            )
        )
        recs.append(
            _recommendation(
                "inspect_pressure",
                "檢查節點磁碟（image cache、容器 log）、記憶體與 PID 用量，找出佔用來源後再決定處置",
            )
        )
    if "network_unavailable" in present:
        causes.append(
            _cause("cni_not_ready", 0.7, ["network_unavailable"], "CNI 尚未在這台 Node 就緒")
        )
        recs.append(
            _recommendation(
                "inspect_cni",
                f"唯讀檢查 {target} 上的 CNI DaemonSet Pod 狀態與 log",
            )
        )
    if "node_cordoned" in present:
        causes.append(
            _cause(
                "manual_cordon_or_interrupted_maintenance",
                0.5,
                ["node_cordoned"],
                "Node 被人工 cordon，或維護流程未完成",
            )
        )
        recs.append(
            _recommendation(
                "confirm_cordon_owner",
                "先向維運人員確認 cordon 原因；不要直接 uncordon。若是 kubeflow-mcp 維護中斷，"
                "依 node-maintenance 使用 repair.node_resume(plan=true) 預覽",
                "node-maintenance",
            )
        )
    gpu_missing = sorted(present & {"gpu_resource_missing", "gpu_capacity_below_expected"})
    plugin_bad = sorted(present & {"device_plugin_missing", "device_plugin_not_ready"})
    gpu_related = gpu_missing + plugin_bad + sorted(present & {"gpu_allocatable_below_capacity"})
    if "node_ready_unknown" in present and gpu_related:
        # A kubelet that stopped reporting leaves Pod and Node status frozen, so GPU and plugin
        # evidence is most likely a consequence of the outage, not an independent fault.
        causes.append(
            _cause(
                "gpu_status_unverifiable_node_not_ready",
                0.7,
                not_ready + gpu_related,
                "kubelet 已停止回報；device plugin 異常多半是節點失聯的結果，"
                "GPU capacity/allocatable 是最後一次回報的舊值，無法證明 GPU 仍正常",
            )
        )
        recs[0]["detail"] += "；節點恢復後再比對 nvidia-smi 與 device plugin，確認 GPU 是否正常註冊"
        gpu_missing = plugin_bad = []
    elif not_ready and gpu_related:
        causes.append(
            _cause(
                "gpu_issue_secondary_to_node_not_ready",
                0.6,
                not_ready + gpu_related,
                "Node NotReady 期間，device plugin 與 GPU 註冊可能受同一個 kubelet/runtime 問題影響",
            )
        )
        recs[0]["detail"] += "；節點恢復後再比對 nvidia-smi 與 device plugin，確認 GPU 是否正常註冊"
        gpu_missing = plugin_bad = []
    elif gpu_missing and plugin_bad:
        causes.append(
            _cause(
                "device_plugin_failure_gpu_not_registered",
                0.8,
                gpu_missing + plugin_bad,
                "device plugin 異常，GPU 沒有註冊到 kubelet",
            )
        )
    elif gpu_missing:
        causes.append(
            _cause(
                "gpu_lost_at_driver_or_hardware_level",
                0.6,
                gpu_missing,
                "device plugin 正常但 GPU 數量不足，可能是 driver、GPU 掉卡或預期清單錯誤",
            )
        )
    elif plugin_bad:
        causes.append(
            _cause(
                "device_plugin_pod_failure",
                0.8,
                plugin_bad,
                "device plugin Pod 異常；GPU capacity 目前仍在，但新的分配可能失敗",
            )
        )
    if "gpu_allocatable_below_capacity" in present and not not_ready:
        causes.append(
            _cause(
                "gpu_marked_unhealthy",
                0.7,
                ["gpu_allocatable_below_capacity"],
                "device plugin 將部分 GPU 標為 unhealthy（常見於 Xid/ECC 錯誤）",
            )
        )
    if not not_ready and gpu_related:
        recs.append(
            _recommendation(
                "gpu_host_check",
                f"載入 node-maintenance，呼叫 observe.node_diagnose('{target}') 比對 nvidia-smi "
                "與 device plugin 證據；可用 repair.node_auto_repair(plan=true) 預覽，"
                "實際執行需操作者同意",
                "node-maintenance",
            )
        )
    if "device_plugin_missing" in plugin_bad:
        recs.append(
            _recommendation(
                "check_device_plugin_daemonset",
                "唯讀確認 device plugin DaemonSet 是否涵蓋這台 Node（nodeSelector、tolerations），"
                "以及 plugin 是否裝在其他 namespace 或使用不同 label；健診只認 "
                f"{'、'.join(PLUGIN_LABEL_TEXT)}（可用 device_plugin_namespaces 設定 namespace）",
            )
        )
    if "device_plugin_not_ready" in plugin_bad or (
        "device_plugin_restarting" in present and not not_ready
    ):
        recs.append(
            _recommendation(
                "read_device_plugin_logs",
                "唯讀查看 device plugin Pod 的 describe 與 log（kubectl describe/logs）",
            )
        )
    outdated = sorted(present & {"gpu_capacity_above_expected", "gpu_node_not_in_expected_list"})
    if outdated:
        causes.append(
            _cause(
                "expected_gpu_list_outdated",
                0.6,
                outdated,
                "實際 GPU 數與預期清單不符，清單可能需要更新",
            )
        )
        recs.append(
            _recommendation(
                "update_expected_gpus",
                "確認硬體實際數量後更新 expected-gpus 設定",
            )
        )
    gaps = sorted(
        present
        & {
            "ready_condition_missing",
            "condition_unknown",
            "stale_heartbeat",
            "resource_data_missing",
            "node_metrics_missing",
            "device_plugin_status_unknown",
        }
    )
    if gaps:
        causes.append(
            _cause(
                "monitoring_data_incomplete",
                0.5,
                gaps,
                "監控資料不足；這不代表節點故障，只表示這部分無法判斷",
            )
        )
        recs.append(
            _recommendation(
                "restore_monitoring",
                "確認 metrics-server、kubelet 狀態回報與健診 ServiceAccount 權限",
            )
        )
    for code in sorted(present & set(USAGE_KEYS)):
        cause, rec = _usage_cause(by_code[code])
        causes.append(cause)
        recs.append(rec)
    if "expected_gpu_node_missing" in present or "node_not_found" in present:
        causes.append(
            _cause(
                "node_removed_or_renamed",
                0.6,
                sorted(present & {"expected_gpu_node_missing", "node_not_found"}),
                "Node 已不在叢集中（被移除、改名或尚未加入）",
            )
        )
        recs.append(
            _recommendation(
                "confirm_node_inventory",
                "確認節點是否被移除；若名稱變更請更新預期 GPU 清單",
            )
        )
    return causes, recs


def _status(findings: List[Dict[str, Any]]) -> str:
    rank = max((SEVERITY_RANK[f["severity"]] for f in findings), default=0)
    return {3: "critical", 2: "warning"}.get(rank, "healthy")


def evaluate(
    snapshot: Dict[str, Any],
    config: HealthConfig,
    now: Optional[datetime] = None,
    full_scope: bool = True,
    tracker: Optional[UsageTracker] = None,
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    if snapshot["error"]:
        return {
            "overall_status": "unknown",
            "nodes": [],
            "cluster_findings": [],
            "cluster_suspected_causes": [],
            "cluster_recommendations": [],
        }
    nodes = []
    for record in sorted(snapshot["nodes"], key=lambda r: r["name"]):
        findings = _condition_findings(record, config, now)
        has_critical = any(f["severity"] == "critical" for f in findings)
        findings += _scheduling_findings(record, has_critical)
        ready = next((c for c in record["conditions"] if c["type"] == "Ready"), None)
        ready_true = ready is not None and ready["status"] == "True"
        resource_findings, usage = _resource_findings(
            record,
            snapshot["metrics"],
            config,
            ready_true,
            snapshot.get("top_pods", {}).get(record["name"]),
            tracker,
        )
        status_current = (
            ready is not None
            and ready["status"] in ("True", "False")
            and not any(f["code"] == "stale_heartbeat" for f in findings)
        )
        gpu_findings, gpu = _gpu_findings(
            record,
            snapshot["device_plugin_pods"],
            snapshot["device_plugin_namespaces_checked"],
            config,
            status_current,
        )
        findings += resource_findings + gpu_findings
        causes, recs = diagnose(findings, record["name"])
        status = _status(findings)
        nodes.append(
            {
                "name": record["name"],
                "status": status,
                "ready": ready["status"] if ready else None,
                "unschedulable": record["unschedulable"],
                "maintenance": record["maintenance"],
                "roles": sorted(
                    key.split("/", 1)[1]
                    for key in record["labels"]
                    if key.startswith("node-role.kubernetes.io/")
                ),
                "conditions": record["conditions"],
                "taints": record["taints"],
                "node_info": record["node_info"],
                "resources": {
                    "capacity": record["capacity"],
                    "allocatable": record["allocatable"],
                    "usage": usage,
                },
                "gpu": gpu,
                "findings": findings,
                "suspected_causes": causes,
                "recommendations": recs,
                "handoff": {
                    "skill": "node-maintenance",
                    "first_tool": "observe.node_diagnose",
                    "node_name": record["name"],
                }
                if status == "critical"
                else None,
            }
        )
    cluster_findings = [
        _finding("node_not_found", "critical", "node_condition", "指定的 Node 不存在", name)
        for name in snapshot["missing_nodes"]
    ]
    if full_scope:
        present = {r["name"] for r in snapshot["nodes"]}
        cluster_findings += [
            _finding(
                "expected_gpu_node_missing",
                "critical",
                "gpu",
                f"預期 GPU 清單中的 Node 不在叢集中（預期 {count} 張 GPU）",
                name,
                expected=count,
            )
            for name, count in sorted(config.nodes.items())
            if count > 0 and name not in present
        ]
    causes, recs = diagnose(cluster_findings, None)
    statuses = [n["status"] for n in nodes] + [_status(cluster_findings)]
    overall = max(statuses, key=lambda s: {"healthy": 0, "warning": 2, "critical": 3}[s])
    return {
        "overall_status": overall,
        "nodes": nodes,
        "cluster_findings": cluster_findings,
        "cluster_suspected_causes": causes,
        "cluster_recommendations": recs,
    }
