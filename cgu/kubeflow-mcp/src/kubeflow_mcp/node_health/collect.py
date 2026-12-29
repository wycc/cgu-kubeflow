from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from kubernetes import client
from kubernetes.client import ApiException
from kubernetes.utils import parse_quantity
from urllib3.exceptions import HTTPError

from kubeflow_mcp.node_ops import MAINTENANCE_KEY, _ready

_REQUEST_TIMEOUT = (5, 20)
_DETAIL_LIMIT = 300
# gpu-operator, the k8s-device-plugin Helm chart's usual namespace, and static manifests.
DEFAULT_PLUGIN_NAMESPACES = ("kube-system", "gpu-operator", "nvidia-device-plugin")
DEVICE_PLUGIN_LABELS = (
    ("app", "nvidia-device-plugin-daemonset"),
    ("app.kubernetes.io/name", "nvidia-device-plugin"),
    ("name", "nvidia-device-plugin-ds"),
)
# The Helm chart gives its GPU feature discovery and MPS DaemonSets the same name label.
_COMPANION_DAEMONSETS = ("gpu-feature-discovery", "mps-control-daemon")


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _api_error(source: str, exc: ApiException) -> Dict[str, Any]:
    reason = {401: "unauthorized", 403: "permission_denied"}.get(
        exc.status, "kubernetes_api_error"
    )
    return {"source": source, "reason": reason, "api_status": exc.status, "detail": exc.reason}


def _unreachable(source: str, exc: Exception) -> Dict[str, Any]:
    return {
        "source": source,
        "reason": "kubernetes_api_unreachable",
        "detail": f"{type(exc).__name__}: {exc}"[:_DETAIL_LIMIT],
    }


def _maintenance_summary(raw):
    """The shared report only needs display fields, never raw maintenance annotations."""
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        record = None
    result = {"stage": "unknown"}
    if isinstance(record, dict):
        if record.get("stage") in ("cordoned", "drained", "reboot_requested"):
            result["stage"] = record["stage"]
        if re.fullmatch(r"[a-f0-9-]{36}", str(record.get("operation_id", ""))):
            result["operation_id"] = record["operation_id"]
        if type(record.get("restore_schedulable")) is bool:
            result["restore_schedulable"] = record["restore_schedulable"]
        if record.get("lease_expires_at") == 0:
            result["lease_expires_at"] = 0
    return json.dumps(result)


def _node_record(node: client.V1Node) -> Dict[str, Any]:
    meta = node.metadata
    spec = node.spec or client.V1NodeSpec()
    status = node.status or client.V1NodeStatus()
    info = status.node_info
    return {
        "name": meta.name,
        "uid": meta.uid,
        "labels": dict(meta.labels or {}),
        "maintenance": _maintenance_summary((meta.annotations or {}).get(MAINTENANCE_KEY)),
        "unschedulable": bool(spec.unschedulable),
        "taints": [
            {"key": t.key, "value": t.value, "effect": t.effect} for t in (spec.taints or [])
        ],
        "conditions": [
            {
                "type": c.type,
                "status": c.status,
                "reason": c.reason,
                "message": c.message,
                "last_heartbeat_time": _iso(c.last_heartbeat_time),
                "last_transition_time": _iso(c.last_transition_time),
            }
            for c in (status.conditions or [])
        ],
        "capacity": dict(status.capacity or {}),
        "allocatable": dict(status.allocatable or {}),
        "node_info": {
            "kubelet_version": info.kubelet_version,
            "kernel_version": info.kernel_version,
            "os_image": info.os_image,
            "container_runtime_version": info.container_runtime_version,
        }
        if info
        else None,
    }


def is_device_plugin(pod: client.V1Pod) -> bool:
    owner = next((o for o in (pod.metadata.owner_references or []) if o.controller), None)
    labels = pod.metadata.labels or {}
    return bool(
        owner
        and owner.kind == "DaemonSet"
        and any(labels.get(key) == value for key, value in DEVICE_PLUGIN_LABELS)
        and not any(part in owner.name for part in _COMPANION_DAEMONSETS)
    )


def _plugin_record(pod: client.V1Pod) -> Dict[str, Any]:
    statuses = pod.status.container_statuses or []
    return {
        "namespace": pod.metadata.namespace,
        "name": pod.metadata.name,
        "node": pod.spec.node_name,
        "phase": pod.status.phase,
        "ready": _ready(pod),
        "restarts": sum(cs.restart_count or 0 for cs in statuses),
        "waiting_reasons": sorted(
            {
                cs.state.waiting.reason
                for cs in statuses
                if cs.state and cs.state.waiting and cs.state.waiting.reason
            }
        ),
    }


def _collect_nodes(
    core: client.CoreV1Api, node_names: Optional[List[str]], snapshot: Dict[str, Any]
) -> List[client.V1Node]:
    if not node_names:
        return core.list_node(_request_timeout=_REQUEST_TIMEOUT).items
    nodes = []
    for name in node_names:
        try:
            nodes.append(core.read_node(name, _request_timeout=_REQUEST_TIMEOUT))
        except ApiException as exc:
            if exc.status != 404:
                raise
            snapshot["missing_nodes"].append(name)
    return nodes


def _collect_device_plugins(
    core: client.CoreV1Api, namespaces: Iterable[str], snapshot: Dict[str, Any]
) -> None:
    for namespace in sorted(namespaces):
        try:
            pods = core.list_namespaced_pod(namespace, _request_timeout=_REQUEST_TIMEOUT).items
        except ApiException as exc:
            snapshot["data_gaps"].append(_api_error(f"pods/{namespace}", exc))
            continue
        except (HTTPError, OSError) as exc:
            snapshot["data_gaps"].append(_unreachable(f"pods/{namespace}", exc))
            continue
        snapshot["device_plugin_namespaces_checked"].append(namespace)
        snapshot["device_plugin_pods"].extend(_plugin_record(p) for p in pods if is_device_plugin(p))


def _collect_metrics(custom: client.CustomObjectsApi, snapshot: Dict[str, Any]) -> None:
    try:
        payload = custom.list_cluster_custom_object(
            "metrics.k8s.io", "v1beta1", "nodes", _request_timeout=_REQUEST_TIMEOUT
        )
    except ApiException as exc:
        gap = _api_error("metrics.k8s.io/nodes", exc)
        if exc.status == 404:
            gap["reason"] = "metrics_api_unavailable"
        snapshot["data_gaps"].append(gap)
        return
    except (HTTPError, OSError) as exc:
        snapshot["data_gaps"].append(_unreachable("metrics.k8s.io/nodes", exc))
        return
    snapshot["metrics"] = {
        item["metadata"]["name"]: dict(item.get("usage") or {})
        for item in payload.get("items", [])
        if item.get("metadata", {}).get("name")
    }


def _ratio(used: Any, total: Any) -> Optional[float]:
    try:
        total_value = parse_quantity(total)
        return float(parse_quantity(used) / total_value) if total_value else None
    except (ValueError, TypeError):
        return None


def _pod_usage(item: Dict[str, Any]) -> Dict[str, float]:
    cpu = memory = 0.0
    for container in item.get("containers") or []:
        usage = container.get("usage") or {}
        try:
            cpu += float(parse_quantity(usage.get("cpu", "0")))
            memory += float(parse_quantity(usage.get("memory", "0")))
        except (ValueError, TypeError):
            continue
    return {"cpu": cpu, "memory": memory}


def _collect_top_pods(
    core: client.CoreV1Api,
    custom: client.CustomObjectsApi,
    threshold: float,
    snapshot: Dict[str, Any],
) -> None:
    """For nodes over the usage threshold, record which Pods use the most CPU / memory.

    Only runs when a node is over the threshold, so healthy clusters pay nothing extra.
    """
    allocatable = {r["name"]: r["allocatable"] for r in snapshot["nodes"]}
    busy = sorted(
        name
        for name, usage in (snapshot["metrics"] or {}).items()
        if name in allocatable
        and any(
            (_ratio(usage.get(key), allocatable[name].get(key)) or 0) >= threshold
            for key in ("cpu", "memory")
        )
    )
    if not busy:
        return
    try:
        payload = custom.list_cluster_custom_object(
            "metrics.k8s.io", "v1beta1", "pods", _request_timeout=_REQUEST_TIMEOUT
        )
    except ApiException as exc:
        snapshot["data_gaps"].append(_api_error("metrics.k8s.io/pods", exc))
        return
    except (HTTPError, OSError) as exc:
        snapshot["data_gaps"].append(_unreachable("metrics.k8s.io/pods", exc))
        return
    usage = {
        (item["metadata"].get("namespace"), item["metadata"].get("name")): _pod_usage(item)
        for item in payload.get("items", [])
        if item.get("metadata")
    }
    for node in busy:
        try:
            pods = core.list_pod_for_all_namespaces(
                field_selector=f"spec.nodeName={node},status.phase=Running",
                _request_timeout=_REQUEST_TIMEOUT,
            ).items
        except ApiException as exc:
            snapshot["data_gaps"].append(_api_error(f"pods/node={node}", exc))
            continue
        except (HTTPError, OSError) as exc:
            snapshot["data_gaps"].append(_unreachable(f"pods/node={node}", exc))
            continue
        snapshot["top_pods"][node] = [
            {
                "namespace": p.metadata.namespace,
                "name": p.metadata.name,
                **usage[(p.metadata.namespace, p.metadata.name)],
            }
            for p in pods
            if (p.metadata.namespace, p.metadata.name) in usage
        ]


def collect(
    core: client.CoreV1Api,
    custom: Optional[client.CustomObjectsApi],
    node_names: Optional[List[str]] = None,
    plugin_namespaces: Iterable[str] = DEFAULT_PLUGIN_NAMESPACES,
    now: Optional[datetime] = None,
    usage_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """Read Nodes, device-plugin Pods and node metrics. Never writes to the cluster.

    Node access failures abort the snapshot (``error``); missing device-plugin or
    metrics data only adds ``data_gaps`` so the rest of the check still runs.
    """
    snapshot: Dict[str, Any] = {
        "collected_at": _iso(now or datetime.now(timezone.utc)),
        "nodes": [],
        "missing_nodes": [],
        "device_plugin_pods": [],
        "device_plugin_namespaces_checked": [],
        "metrics": None,
        "top_pods": {},
        "data_gaps": [],
        "error": None,
    }
    try:
        nodes = _collect_nodes(core, node_names, snapshot)
    except ApiException as exc:
        snapshot["error"] = _api_error("nodes", exc)
        return snapshot
    except (HTTPError, OSError) as exc:
        snapshot["error"] = _unreachable("nodes", exc)
        return snapshot
    snapshot["nodes"] = [_node_record(n) for n in nodes]
    _collect_device_plugins(core, plugin_namespaces, snapshot)
    if custom is None:
        snapshot["data_gaps"].append(
            {"source": "metrics.k8s.io/nodes", "reason": "metrics_collection_disabled"}
        )
    else:
        _collect_metrics(custom, snapshot)
        if usage_threshold is not None and snapshot["metrics"]:
            _collect_top_pods(core, custom, usage_threshold, snapshot)
    return snapshot


def error_snapshot(reason: str, detail: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Snapshot for failures before any API call (e.g. no kubeconfig)."""
    return {
        "collected_at": _iso(now or datetime.now(timezone.utc)),
        "nodes": [],
        "missing_nodes": [],
        "device_plugin_pods": [],
        "device_plugin_namespaces_checked": [],
        "metrics": None,
        "top_pods": {},
        "data_gaps": [],
        "error": {"source": "client", "reason": reason, "detail": detail[:_DETAIL_LIMIT]},
    }
