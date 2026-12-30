from __future__ import annotations

import calendar
import os
import re
import shlex
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from kubernetes import client, config
from kubernetes.client import ApiException
from mcp.server.fastmcp import FastMCP

from kubeflow_mcp import workload_ops
from kubeflow_mcp.node_ops import run_operation

APP_NAME = "kubeflow-mcp"
DEFAULT_MONITOR_INTERVAL = 30


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_kube_config() -> None:
    if _parse_env_bool("KUBEFLOW_MCP_INCLUSTER", False):
        config.load_incluster_config()
    else:
        config.load_kube_config()


IMAGE_PULL_REASONS = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"}
STOP_ANNOTATION = workload_ops.STOP_ANNOTATION

_CLIENT_STAMP: Any = object()  # never equal to a real stamp, so the first call loads
_CLIENT_LOCK = threading.Lock()


def _kubeconfig_stamp() -> Optional[Tuple[Any, ...]]:
    """Size and mtime of the kubeconfig files; None in-cluster (the token is reloaded by the client)."""
    if _parse_env_bool("KUBEFLOW_MCP_INCLUSTER", False):
        return None
    paths = os.environ.get("KUBECONFIG") or os.path.expanduser("~/.kube/config")
    stamp = []
    for path in filter(None, paths.split(os.pathsep)):
        try:
            info = os.stat(path)
            stamp.append((path, info.st_mtime_ns, info.st_size))
        except OSError:
            stamp.append((path, None, None))
    return tuple(stamp)


def _ensure_client() -> None:
    # Client certificates are short-lived and renewed in place; reload when the file changes
    # so a long-running MCP never keeps using an expired certificate.
    global _CLIENT_STAMP
    stamp = _kubeconfig_stamp()
    if stamp != _CLIENT_STAMP:
        with _CLIENT_LOCK:
            if stamp != _CLIENT_STAMP:
                _load_kube_config()
                _CLIENT_STAMP = stamp


def _events_api() -> client.EventsV1Api:
    _ensure_client()
    return client.EventsV1Api()


def _core_api() -> client.CoreV1Api:
    _ensure_client()
    return client.CoreV1Api()


def _apps_api() -> client.AppsV1Api:
    _ensure_client()
    return client.AppsV1Api()


def _custom_api() -> client.CustomObjectsApi:
    _ensure_client()
    return client.CustomObjectsApi()


def _to_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _event_key(ev: Dict[str, Any]) -> Tuple[str, str, str, str, str]:
    return (
        ev.get("type") or "",
        ev.get("reason") or "",
        ev.get("message") or "",
        ev.get("involved_kind") or "",
        ev.get("involved_name") or "",
    )


def _collect_events(namespace: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    try:
        resp = _events_api().list_namespaced_event(namespace=namespace)
        for item in resp.items:
            involved = item.regarding
            events.append(
                {
                    "type": item.type,
                    "reason": item.reason,
                    "message": item.note,
                    "involved_kind": getattr(involved, "kind", None),
                    "involved_name": getattr(involved, "name", None),
                    "count": 1,
                    "first_seen": _to_iso(item.event_time),
                    "last_seen": _to_iso(item.event_time),
                }
            )
        return events
    except Exception:
        pass

    try:
        resp = _core_api().list_namespaced_event(namespace=namespace)
    except ApiException:
        return events
    for item in resp.items:
        involved = item.involved_object
        events.append(
            {
                "type": item.type,
                "reason": item.reason,
                "message": item.message,
                "involved_kind": getattr(involved, "kind", None),
                "involved_name": getattr(involved, "name", None),
                "count": item.count or 1,
                "first_seen": _to_iso(item.first_timestamp or item.event_time),
                "last_seen": _to_iso(item.last_timestamp or item.event_time),
            }
        )
    return events


def _dedupe_events(
    events: Iterable[Dict[str, Any]],
    since: Optional[datetime] = None,
    severity: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    bucket: Dict[Tuple[str, str, str, str, str], Dict[str, Any]] = {}
    severity_set = {s.lower() for s in (severity or [])}
    for ev in events:
        if severity_set and (ev.get("type") or "").lower() not in severity_set:
            continue
        last_seen = ev.get("last_seen")
        if since and last_seen:
            try:
                if datetime.fromisoformat(last_seen) < since:
                    continue
            except ValueError:
                pass
        key = _event_key(ev)
        if key not in bucket:
            bucket[key] = dict(ev)
        else:
            bucket[key]["count"] = bucket[key].get("count", 1) + ev.get("count", 1)
            bucket[key]["last_seen"] = max(
                bucket[key].get("last_seen") or "", ev.get("last_seen") or ""
            )
    return sorted(
        bucket.values(),
        key=lambda x: x.get("last_seen") or "",
        reverse=True,
    )


def _list_notebooks(namespace: Optional[str]) -> List[Dict[str, Any]]:
    api = _custom_api()
    group = "kubeflow.org"
    version = "v1"
    plural = "notebooks"
    if not namespace or namespace in {"*", "all"}:
        resp = api.list_cluster_custom_object(group, version, plural)
    else:
        resp = api.list_namespaced_custom_object(group, version, namespace, plural)
    return resp.get("items", [])


def _get_notebook(namespace: str, name: str) -> Optional[Dict[str, Any]]:
    api = _custom_api()
    try:
        return api.get_namespaced_custom_object(
            "kubeflow.org", "v1", namespace, "notebooks", name
        )
    except ApiException:
        return None


def _get_notebook_uid(namespace: str, name: str) -> Optional[str]:
    nb = _get_notebook(namespace, name)
    if not nb:
        return None
    return nb.get("metadata", {}).get("uid")


def _notebook_conditions(nb: Dict[str, Any]) -> List[Dict[str, Any]]:
    conditions = nb.get("status", {}).get("conditions", [])
    return [
        {
            "type": c.get("type"),
            "status": c.get("status"),
            "reason": c.get("reason"),
            "message": c.get("message"),
            "lastTransitionTime": c.get("lastTransitionTime"),
        }
        for c in conditions
    ]


def _find_pod_by_owner(namespace: str, notebook_name: str) -> Optional[client.V1Pod]:
    core = _core_api()
    uid = _get_notebook_uid(namespace, notebook_name)
    try:
        pods = core.list_namespaced_pod(namespace=namespace)
    except ApiException:
        return None

    candidates = []
    for pod in pods.items:
        for owner in pod.metadata.owner_references or []:
            if owner.kind != "Notebook":
                continue
            if uid and owner.uid == uid:
                candidates.append(pod)
            elif owner.name == notebook_name:
                candidates.append(pod)
    if not candidates:
        return None
    for pod in candidates:
        if pod.status.phase == "Running":
            return pod
    return candidates[0]


def _get_pod_for_notebook(namespace: str, name: str) -> Optional[client.V1Pod]:
    core = _core_api()
    try:
        return core.read_namespaced_pod(name=name, namespace=namespace)
    except ApiException:
        pass

    label_selectors = [
        f"notebook-name={name}",
        f"notebook={name}",
    ]
    for selector in label_selectors:
        try:
            pods = core.list_namespaced_pod(namespace=namespace, label_selector=selector)
            if pods.items:
                return pods.items[0]
        except ApiException:
            continue
    return _find_pod_by_owner(namespace, name)


def _container_detail(cs: client.V1ContainerStatus) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "name": cs.name,
        "image": cs.image,
        "ready": cs.ready,
        "restart_count": cs.restart_count,
    }
    st = cs.state
    if st and st.running:
        info["state"] = "running"
    elif st and st.waiting:
        info["state"] = "waiting"
        info["state_reason"] = st.waiting.reason
        info["state_message"] = st.waiting.message
    elif st and st.terminated:
        info["state"] = "terminated"
        info["state_reason"] = st.terminated.reason
        info["state_message"] = st.terminated.message
        info["exit_code"] = st.terminated.exit_code
    else:
        info["state"] = "unknown"
    return info


def _pod_resource_requests(pod: client.V1Pod) -> Dict[str, Optional[str]]:
    result: Dict[str, Optional[str]] = {
        "cpu": None, "memory": None, "nvidia.com/gpu": None,
    }
    for container in pod.spec.containers or []:
        reqs = (container.resources.requests or {}) if container.resources else {}
        for key in result:
            val = reqs.get(key)
            if val is not None:
                result[key] = val
    return result


def _pod_status(pod: Optional[client.V1Pod]) -> Dict[str, Any]:
    if not pod:
        return {"phase": "Unknown", "ready": False, "reason": "PodNotFound"}

    phase = pod.status.phase or "Unknown"
    ready = True
    reason = None
    for status in pod.status.container_statuses or []:
        if not status.ready:
            ready = False
        if status.state and status.state.waiting:
            reason = status.state.waiting.reason
        if status.state and status.state.terminated and status.state.terminated.reason:
            reason = status.state.terminated.reason

    result: Dict[str, Any] = {"phase": phase, "ready": ready}
    if reason:
        result["reason"] = reason
    result["node_name"] = pod.spec.node_name
    result["start_time"] = _to_iso(pod.status.start_time)
    result["containers"] = [
        _container_detail(cs) for cs in (pod.status.container_statuses or [])
    ]
    init_cs = [
        _container_detail(cs) for cs in (pod.status.init_container_statuses or [])
    ]
    if init_cs:
        result["init_containers"] = init_cs
    result["restart_count"] = sum(
        cs.restart_count for cs in (pod.status.container_statuses or [])
    )
    result["resource_requests"] = _pod_resource_requests(pod)
    return result


def _notebook_pvcs(nb: Dict[str, Any]) -> List[str]:
    volumes = (
        nb.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("volumes", [])
    )
    pvcs = []
    for vol in volumes:
        pvc = vol.get("persistentVolumeClaim")
        if pvc and pvc.get("claimName"):
            pvcs.append(pvc["claimName"])
    return pvcs


def _pvc_status(namespace: str, pvc_name: str) -> Dict[str, Any]:
    core = _core_api()
    try:
        pvc = core.read_namespaced_persistent_volume_claim(pvc_name, namespace)
    except ApiException as exc:
        return {"name": pvc_name, "status": "NotFound", "detail": str(exc)}
    status = pvc.status.phase or "Unknown"
    storage_class = pvc.spec.storage_class_name
    volume_name = pvc.spec.volume_name
    return {
        "name": pvc_name,
        "status": status,
        "storageClass": storage_class,
        "volume": volume_name,
    }


def _find_virtual_service(namespace: str, notebook_name: str) -> Optional[Dict[str, Any]]:
    api = _custom_api()
    group = "networking.istio.io"
    version = "v1beta1"
    plural = "virtualservices"
    target_names = [
        f"notebook-{namespace}-{notebook_name}",
        f"notebook-{notebook_name}",
    ]
    for name in target_names:
        try:
            vs = api.get_namespaced_custom_object(
                group, version, namespace, plural, name
            )
            return vs
        except ApiException:
            pass

    try:
        resp = api.list_namespaced_custom_object(group, version, namespace, plural)
    except ApiException:
        return None
    for item in resp.get("items", []):
        name = item.get("metadata", {}).get("name", "")
        if name in target_names or name.endswith(f"-{notebook_name}"):
            return item
    return None


def _service_for_notebook(namespace: str, notebook_name: str) -> Optional[client.V1Service]:
    core = _core_api()
    try:
        return core.read_namespaced_service(notebook_name, namespace)
    except ApiException:
        pass
    label_selectors = [
        f"notebook-name={notebook_name}",
        f"notebook={notebook_name}",
    ]
    for selector in label_selectors:
        try:
            services = core.list_namespaced_service(
                namespace=namespace, label_selector=selector
            )
            if services.items:
                return services.items[0]
        except ApiException:
            continue
    return None


def _endpoints_for_service(namespace: str, service_name: str) -> Optional[client.V1Endpoints]:
    try:
        return _core_api().read_namespaced_endpoints(service_name, namespace)
    except ApiException:
        return None


def _summarize_endpoints(endpoints: Optional[client.V1Endpoints]) -> Dict[str, Any]:
    if not endpoints:
        return {"ready": 0, "notReady": 0}
    ready = 0
    not_ready = 0
    for subset in endpoints.subsets or []:
        ready += len(subset.addresses or [])
        not_ready += len(subset.not_ready_addresses or [])
    return {"ready": ready, "notReady": not_ready}


def _pod_log_excerpt(namespace: str, pod_name: str, container: Optional[str] = None) -> str:
    try:
        return _core_api().read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container=container,
            tail_lines=200,
        )
    except ApiException:
        return ""


def _rollout_restart(namespace: str, deployment: str) -> Dict[str, Any]:
    body = {
        "spec": {
            "template": {
                "metadata": {
                    "annotations": {
                        "kubeflow-mcp/restarted-at": _utcnow().isoformat()
                    }
                }
            }
        }
    }
    try:
        _apps_api().patch_namespaced_deployment(
            name=deployment, namespace=namespace, body=body
        )
        return {"status": "OK", "target": f"{namespace}/{deployment}"}
    except ApiException as exc:
        return {"status": "FAIL", "error": str(exc), "target": f"{namespace}/{deployment}"}


def _delete_pod(namespace: str, pod_name: str) -> Dict[str, Any]:
    try:
        _core_api().delete_namespaced_pod(name=pod_name, namespace=namespace)
        return {"status": "OK", "target": f"{namespace}/{pod_name}"}
    except ApiException as exc:
        return {"status": "FAIL", "error": str(exc), "target": f"{namespace}/{pod_name}"}


@dataclass
class MonitorState:
    running: bool = False
    thread: Optional[threading.Thread] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    last_status: Dict[str, Any] = field(default_factory=dict)
    last_actions: List[Dict[str, Any]] = field(default_factory=list)


MONITOR_STATE = MonitorState()


DEFAULT_PROFILE = {
    "kubeflow-core": [
        ("kubeflow", "centraldashboard"),
        ("kubeflow", "jupyter-web-app-deployment"),
        ("kubeflow", "notebook-controller-deployment"),
        ("kubeflow", "profiles-deployment"),
        ("kubeflow", "volumes-web-app-deployment"),
        ("istio-system", "istio-ingressgateway"),
        ("auth", "dex"),
        ("auth", "oidc-authservice"),
    ]
}


def _statefulset_health(namespace: str, name: str) -> Dict[str, Any]:
    try:
        sts = _apps_api().read_namespaced_stateful_set(name=name, namespace=namespace)
    except ApiException as exc:
        return {"namespace": namespace, "name": name, "status": "NotFound", "error": str(exc)}
    desired = sts.spec.replicas or 0
    ready = sts.status.ready_replicas or 0
    unavailable = max(desired - ready, 0)
    state = "Healthy" if unavailable == 0 else "Degraded"
    return {
        "namespace": namespace,
        "name": name,
        "kind": "StatefulSet",
        "desired": desired,
        "ready": ready,
        "unavailable": unavailable,
        "status": state,
    }


def _quota_usage(namespace: str) -> Any:
    """Hard limits and current use of the namespace's ResourceQuotas, or why they are unreadable."""
    try:
        quotas = _core_api().list_namespaced_resource_quota(namespace).items
    except ApiException as exc:
        return {"error": f"ResourceQuota unreadable: {exc.status} {exc.reason}"}
    return [
        {
            "name": q.metadata.name,
            "hard": dict(q.status.hard or {}) if q.status else {},
            "used": dict(q.status.used or {}) if q.status else {},
        }
        for q in quotas
    ]


def _deployment_health(namespace: str, name: str) -> Dict[str, Any]:
    try:
        deploy = _apps_api().read_namespaced_deployment(name=name, namespace=namespace)
    except ApiException as exc:
        return {"namespace": namespace, "name": name, "status": "NotFound", "error": str(exc)}

    spec = deploy.spec
    status = deploy.status
    desired = spec.replicas or 0
    available = status.available_replicas or 0
    unavailable = (status.unavailable_replicas or 0) + max(desired - available, 0)
    state = "Healthy" if unavailable == 0 else "Degraded"
    return {
        "namespace": namespace,
        "name": name,
        "desired": desired,
        "available": available,
        "unavailable": unavailable,
        "status": state,
    }


def _deployment_or_statefulset_health(namespace: str, name: str) -> Dict[str, Any]:
    result = _deployment_health(namespace, name)
    if result.get("status") == "NotFound":
        sts_result = _statefulset_health(namespace, name)
        if sts_result.get("status") != "NotFound":
            return sts_result
    return result


_OIDC_SENSITIVE_KEYS = {"client_secret", "CLIENT_SECRET", "STORE_PATH"}


def _oidc_config_summary(auth_namespace: str) -> Dict[str, Any]:
    core = _core_api()
    configmap_names = ["oidc-authservice-parameters", "oidc-authservice"]
    for cm_name in configmap_names:
        try:
            cm = core.read_namespaced_config_map(cm_name, auth_namespace)
            data = {
                k: ("[redacted]" if k in _OIDC_SENSITIVE_KEYS else v)
                for k, v in (cm.data or {}).items()
            }
            return {"found": True, "configmap": cm_name, "data": data}
        except ApiException:
            continue
    return {"found": False, "detail": "no known oidc-authservice ConfigMap found"}


def _dex_config_summary(auth_namespace: str) -> Dict[str, Any]:
    core = _core_api()
    try:
        cm = core.read_namespaced_config_map("dex", auth_namespace)
    except ApiException:
        return {"found": False, "detail": "dex ConfigMap not found"}
    raw = (cm.data or {}).get("config.yaml") or (cm.data or {}).get("config.yml") or ""
    if not raw:
        return {"found": True, "detail": "dex ConfigMap exists but has no config.yaml key", "keys": list((cm.data or {}).keys())}
    summary: Dict[str, Any] = {"found": True}
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("issuer:"):
            summary["issuer"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("- type:"):
            summary.setdefault("connector_types", []).append(stripped.split(":", 1)[1].strip())
        elif stripped.startswith("- id:") and "connector_types" not in summary:
            summary.setdefault("static_client_ids", []).append(stripped.split(":", 1)[1].strip())
    return summary


def _request_authentications(namespace: str) -> List[Dict[str, Any]]:
    try:
        resp = _custom_api().list_namespaced_custom_object(
            "security.istio.io", "v1beta1", namespace, "requestauthentications"
        )
    except ApiException:
        return []
    items = []
    for item in resp.get("items", []):
        spec = item.get("spec", {})
        items.append({
            "name": item.get("metadata", {}).get("name"),
            "jwt_rules": [
                {"issuer": r.get("issuer"), "jwks_uri": r.get("jwksUri")}
                for r in spec.get("jwtRules", [])
            ],
        })
    return items


def _authorization_policies(namespace: str, name_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    try:
        resp = _custom_api().list_namespaced_custom_object(
            "security.istio.io", "v1beta1", namespace, "authorizationpolicies"
        )
    except ApiException:
        return []
    items = []
    for item in resp.get("items", []):
        item_name = item.get("metadata", {}).get("name", "")
        if name_filter and name_filter not in item_name:
            continue
        spec = item.get("spec", {})
        items.append({
            "name": item_name,
            "action": spec.get("action"),
            "rules_count": len(spec.get("rules", [])),
        })
    return items


def _monitor_loop(profile: str) -> None:
    interval = int(os.getenv("KUBEFLOW_MCP_MONITOR_INTERVAL", DEFAULT_MONITOR_INTERVAL))
    auto_repair = _parse_env_bool("KUBEFLOW_MCP_AUTO_REPAIR", False)
    while not MONITOR_STATE.stop_event.is_set():
        items = []
        actions = []
        for namespace, name in DEFAULT_PROFILE.get(profile, []):
            health = _deployment_health(namespace, name)
            items.append(health)
            if auto_repair and health.get("status") == "Degraded":
                actions.append(_rollout_restart(namespace, name))
        MONITOR_STATE.last_status = {
            "profile": profile,
            "checked_at": _utcnow().isoformat(),
            "items": items,
        }
        if actions:
            MONITOR_STATE.last_actions = actions
        MONITOR_STATE.stop_event.wait(interval)


def _prom_query_range(
    query: str, start: float, end: float, step: int = 3600,
) -> List[Dict[str, Any]]:
    return workload_ops.prometheus_request(
        os.getenv("PROMETHEUS_URL"), "query_range",
        {"query": query, "start": start, "end": end, "step": step},
    )


def _prom_query(query: str) -> List[Dict[str, Any]]:
    return workload_ops.prometheus_request(os.getenv("PROMETHEUS_URL"), "query", {"query": query})


def _build_ns_prom_query(metric: str, namespace: str) -> str:
    ns_escaped = re.escape(namespace)
    return f'sum by (user_namespace) ({metric}{{namespace=~"{ns_escaped}.*"}})'


def _month_boundaries(
    year: Optional[int] = None, month: Optional[int] = None,
) -> Tuple[float, float, int, int]:
    if year is None and month is None:
        now = _utcnow()
        first_of_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_end = first_of_this
        last_month_start = (first_of_this - timedelta(days=1)).replace(day=1)
        return (
            last_month_start.timestamp(),
            last_month_end.timestamp(),
            last_month_start.year,
            last_month_start.month,
        )
    if year is None or month is None:
        raise ValueError("year and month must both be provided, or both omitted")
    if not (1 <= month <= 12):
        raise ValueError(f"month must be 1-12, got {month}")
    start_dt = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end_dt = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_dt = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return (start_dt.timestamp(), end_dt.timestamp(), year, month)


def _compute_billable_usage(
    usage_result: List[Dict[str, Any]],
    cost_rate_result: List[Dict[str, Any]],
    step_seconds: int,
) -> Tuple[float, float]:
    billable_ts: set[float] = set()
    for series in cost_rate_result:
        for ts, val in series.get("values", []):
            if float(val) > 0:
                billable_ts.add(float(ts))

    total_units = 0.0
    for series in usage_result:
        for ts, val in series.get("values", []):
            if float(ts) in billable_ts:
                total_units += float(val)

    billable_hours = total_units * step_seconds / 3600.0
    billable_minutes = total_units * step_seconds / 60.0
    return billable_hours, billable_minutes


mcp = FastMCP(APP_NAME)


@mcp.tool("observe.namespace_recent_events")
def namespace_recent_events(
    namespace: str,
    since_minutes: int = 60,
    severity: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """查詢 namespace 最近的 K8s 事件，適合排查突發異常或確認操作是否生效。"""
    since = _utcnow() - timedelta(minutes=since_minutes)
    events = _collect_events(namespace)
    deduped = _dedupe_events(events, since=since, severity=severity)
    return {"status": "OK", "events": deduped}


@mcp.tool("observe.notebook_overview")
def notebook_overview(namespace: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
    """列出所有 notebook 的 pod 狀態、PVC、映像與 GPU，用於整體健康巡覽。"""
    notebooks = _list_notebooks(namespace)
    rows = []
    for nb in notebooks[:limit]:
        ns = nb.get("metadata", {}).get("namespace", "")
        name = nb.get("metadata", {}).get("name", "")
        nb_status = nb.get("status")
        pod = _get_pod_for_notebook(ns, name)
        pod_info = _pod_status(pod)
        pvcs = [_pvc_status(ns, pvc) for pvc in _notebook_pvcs(nb)]
        creation_ts = nb.get("metadata", {}).get("creationTimestamp")
        containers_spec = (
            nb.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers", [])
        )
        image = containers_spec[0].get("image") if containers_spec else None
        gpu_request = None
        for c in containers_spec:
            gpu_val = (c.get("resources", {}).get("requests") or {}).get("nvidia.com/gpu")
            if gpu_val:
                gpu_request = gpu_val
                break
        rows.append(
            {
                "namespace": ns,
                "name": name,
                "notebook_status": nb_status,
                "pod": pod_info,
                "pvcs": pvcs,
                "created_at": creation_ts,
                "image": image,
                "gpu_request": gpu_request,
            }
        )
    return {"status": "OK", "count": len(rows), "items": rows}


@mcp.tool("observe.notebook_diagnose")
def notebook_diagnose(
    namespace: str, notebook_name: str, include_logs: bool = True
) -> Dict[str, Any]:
    """notebook 無法打開或啟動異常時，診斷 pod、PVC、VirtualService 狀態並回傳可能原因。"""
    findings = []
    suspected = []

    pod = _get_pod_for_notebook(namespace, notebook_name)
    pod_info = _pod_status(pod)
    findings.append({"title": "Pod status", "detail": pod_info})

    service = _service_for_notebook(namespace, notebook_name)
    endpoint_summary: Dict[str, Any] = {"ready": 0, "notReady": 0}
    if service:
        endpoints = _endpoints_for_service(namespace, service.metadata.name)
        endpoint_summary = _summarize_endpoints(endpoints)
        findings.append(
            {
                "title": "Service endpoints",
                "detail": endpoint_summary,
            }
        )
    else:
        findings.append({"title": "Service", "detail": "NotFound"})

    vs = _find_virtual_service(namespace, notebook_name)
    if vs:
        vs_spec = vs.get("spec", {})
        http_routes = []
        for route in vs_spec.get("http", []):
            route_info: Dict[str, Any] = {}
            match = route.get("match")
            if match:
                route_info["match"] = match
            destinations = route.get("route", [])
            if destinations:
                dest = destinations[0].get("destination", {})
                route_info["destination"] = {
                    "host": dest.get("host"),
                    "port": (dest.get("port") or {}).get("number"),
                }
            if route_info:
                http_routes.append(route_info)
        findings.append(
            {
                "title": "VirtualService",
                "detail": {
                    "name": vs.get("metadata", {}).get("name"),
                    "gateways": vs_spec.get("gateways", []),
                    "hosts": vs_spec.get("hosts", []),
                    "http_routes": http_routes,
                },
            }
        )
    else:
        findings.append({"title": "VirtualService", "detail": "NotFound"})

    nb_obj = _get_notebook(namespace, notebook_name)
    nb_conditions: List[Dict[str, Any]] = []
    pvc_details: List[Dict[str, Any]] = []
    if nb_obj:
        nb_conditions = _notebook_conditions(nb_obj)
        if nb_conditions:
            findings.append({"title": "Notebook conditions", "detail": nb_conditions})
        pvc_details = [_pvc_status(namespace, pvc) for pvc in _notebook_pvcs(nb_obj)]
        if pvc_details:
            findings.append({"title": "PVCs", "detail": pvc_details})

    all_events = _collect_events(namespace)
    related_names = {notebook_name}
    if pod:
        related_names.add(pod.metadata.name)
    related_events = [
        ev for ev in all_events if ev.get("involved_name") in related_names
    ]
    if related_events:
        since = _utcnow() - timedelta(minutes=60)
        findings.append({
            "title": "Events",
            "detail": _dedupe_events(related_events, since=since),
        })

    if pod and include_logs:
        log_excerpt = _pod_log_excerpt(namespace, pod.metadata.name)
        if log_excerpt:
            # Mask before slicing so a credential cannot lose its identifying prefix.
            log_excerpt, _ = workload_ops.redact(log_excerpt)
            findings.append({"title": "Pod logs", "detail": log_excerpt[-2000:]})

    # Every container, init containers included: a bad image in an init container also stops
    # the notebook, and ErrImagePull comes before the first ImagePullBackOff.
    if pod:
        statuses = (pod.status.init_container_statuses or []) + (pod.status.container_statuses or [])
        for cs in statuses:
            waiting = cs.state.waiting if cs.state else None
            reason = waiting.reason if waiting else None
            if reason == "CrashLoopBackOff" or reason in IMAGE_PULL_REASONS:
                suspected.append({
                    "cause": reason,
                    "category": "image_pull" if reason in IMAGE_PULL_REASONS else "crash",
                    "evidence": f"Container '{cs.name}' ({cs.image}) waiting: {reason}"
                    + (f" — {waiting.message}" if waiting.message else ""),
                })
    if service and endpoint_summary.get("ready", 0) == 0:
        suspected.append(
            {
                "cause": "Service has no ready endpoints",
                "evidence": "Endpoints ready=0",
            }
        )

    if pod and pod.status.phase == "Pending":
        sched_reason = None
        sched_msg = f"Pod phase={pod.status.phase}"
        for cond in pod.status.conditions or []:
            if cond.type == "PodScheduled" and cond.status == "False":
                sched_reason = cond.reason
                sched_msg = cond.message or sched_msg
                break
        suspected.append({
            "cause": "Pod pending" + (f": {sched_reason}" if sched_reason else ""),
            "category": "scheduling" if sched_reason else "pending",
            "evidence": sched_msg,
        })

    if pod:
        for cs in pod.status.container_statuses or []:
            if (cs.state and cs.state.terminated
                    and cs.state.terminated.reason == "OOMKilled"):
                suspected.append({
                    "cause": "OOMKilled",
                    "evidence": f"Container '{cs.name}' terminated with OOMKilled (exit_code={cs.state.terminated.exit_code})",
                })
                break

    if pod:
        total_restarts = sum(
            cs.restart_count for cs in (pod.status.container_statuses or [])
        )
        if total_restarts >= 5:
            suspected.append({
                "cause": "High restart count",
                "evidence": f"Total container restarts: {total_restarts}",
            })

    for pvc_info in pvc_details:
        if pvc_info.get("status") == "Pending":
            suspected.append({
                "cause": "PVC pending",
                "evidence": f"PVC '{pvc_info.get('name')}' is in Pending state",
            })

    event_reasons_to_flag = {
        "FailedScheduling": ("Scheduling failure", "scheduling"),
        "FailedMount": ("Volume mount failure", "storage"),
        "FailedAttachVolume": ("Volume attach failure", "storage"),
    }
    flagged_reasons: set = set()
    for ev in related_events:
        r = ev.get("reason")
        message = ev.get("message") or ""
        if r == "FailedCreate":
            # The StatefulSet cannot create the Pod: over the namespace quota, or refused.
            r = "QuotaExceeded" if "exceeded quota" in message else "FailedCreate"
        if r in flagged_reasons:
            continue
        if r in event_reasons_to_flag:
            cause, category = event_reasons_to_flag[r]
            suspected.append({"cause": cause, "category": category, "evidence": message or r})
        elif r == "QuotaExceeded":
            suspected.append({"cause": "Quota exceeded", "category": "quota", "evidence": message})
            findings.append({"title": "ResourceQuota", "detail": _quota_usage(namespace)})
        elif r == "FailedCreate":
            suspected.append({"cause": "Pod creation failed", "category": "create", "evidence": message or r})
        else:
            continue
        flagged_reasons.add(r)

    annotations = (nb_obj or {}).get("metadata", {}).get("annotations") or {}
    if STOP_ANNOTATION in annotations:
        # Stopped on purpose (Kubeflow UI or repair.notebook_stop): no Pod is expected.
        reason = annotations.get("kubeflow-mcp/stop-reason")
        suspected.append({
            "cause": "NotebookStopped",
            "category": "stopped",
            "evidence": f"annotation {STOP_ANNOTATION}={annotations[STOP_ANNOTATION]}"
            + (f"; stop reason: {reason}" if reason else ""),
        })
    elif nb_obj and not pod:
        # CR exists but pod was never created
        suspected.append({
            "cause": "PodNotCreated",
            "evidence": "Notebook CR exists but no matching pod found",
        })
    if not nb_obj and not pod:
        suspected.append({
            "cause": "NotebookNotFound",
            "category": "not_found",
            "evidence": f"No Notebook '{notebook_name}' or matching Pod in namespace '{namespace}'; "
            "check the namespace and notebook name",
        })

    # Notebook CR condition Ready=False
    for cond in nb_conditions:
        if cond.get("type") == "Ready" and cond.get("status") != "True":
            suspected.append({
                "cause": f"Notebook not ready: {cond.get('reason', 'unknown')}",
                "evidence": cond.get("message") or "Notebook CR condition Ready != True",
            })
            break

    # Istio sidecar not ready while main container is ready
    if pod and pod.status.container_statuses:
        sidecar_ready = None
        main_ready = False
        for cs in pod.status.container_statuses:
            if cs.name == "istio-proxy":
                sidecar_ready = cs.ready
            else:
                if cs.ready:
                    main_ready = True
        if sidecar_ready is False and main_ready:
            suspected.append({
                "cause": "IstioSidecarNotReady",
                "evidence": "istio-proxy container not ready, but main container is ready",
            })

    # VirtualService missing
    if not vs and nb_obj:
        suspected.append({
            "cause": "MissingVirtualService",
            "evidence": "No VirtualService found for this notebook",
        })

    # Notebook controller health (fallback check)
    ctrl_health = _deployment_health("kubeflow", "notebook-controller-deployment")
    if ctrl_health.get("status") != "Healthy":
        suspected.append({
            "cause": "NotebookControllerDegraded",
            "evidence": ctrl_health,
        })

    return {
        "status": "OK",
        "findings": findings,
        "suspected_causes": suspected,
        # No cause matched: report what was found instead of guessing.
        "undetermined": not suspected,
    }


@mcp.tool("observe.pvc_diagnose")
def pvc_diagnose(namespace: str, pvc_name: str) -> Dict[str, Any]:
    """PVC 無法掛載或卡在 Pending 時，診斷 PV 後端與 mount 事件。"""
    core = _core_api()
    findings = []
    suspected = []

    try:
        pvc = core.read_namespaced_persistent_volume_claim(pvc_name, namespace)
    except ApiException as exc:
        return {"status": "FAIL", "error": str(exc)}

    findings.append(
        {
            "title": "PVC status",
            "detail": {
                "phase": pvc.status.phase,
                "storageClass": pvc.spec.storage_class_name,
                "volume": pvc.spec.volume_name,
            },
        }
    )

    pv_name = pvc.spec.volume_name
    if pv_name:
        try:
            pv = core.read_persistent_volume(pv_name)
            findings.append(
                {
                    "title": "PV",
                    "detail": {
                        "phase": pv.status.phase,
                        "storageClass": pv.spec.storage_class_name,
                    },
                }
            )
        except ApiException as exc:
            findings.append({"title": "PV", "detail": str(exc)})

    events = _collect_events(namespace)
    related_events = [
        ev for ev in events if ev.get("involved_name") == pvc_name
    ]
    if related_events:
        findings.append({"title": "Events", "detail": _dedupe_events(related_events)})

    pods = core.list_namespaced_pod(namespace=namespace)
    mount_issues = []
    for pod in pods.items:
        uses_pvc = False
        for vol in pod.spec.volumes or []:
            pvc_ref = vol.persistent_volume_claim
            if pvc_ref and pvc_ref.claim_name == pvc_name:
                uses_pvc = True
                break
        if not uses_pvc:
            continue
        for ev in events:
            if ev.get("involved_name") == pod.metadata.name and ev.get("reason") in {
                "FailedMount",
                "FailedAttachVolume",
            }:
                mount_issues.append(
                    {"pod": pod.metadata.name, "reason": ev.get("message")}
                )
    if mount_issues:
        findings.append({"title": "Mount issues", "detail": mount_issues})
        suspected.append(
            {
                "cause": "PVC mount failure",
                "evidence": "Pod FailedMount condition",
            }
        )

    return {"status": "OK", "findings": findings, "suspected_causes": suspected}


@mcp.tool("observe.kubeflow_login_diagnose")
def kubeflow_login_diagnose(
    kubeflow_namespace: str = "kubeflow",
    ingress_namespace: str = "istio-system",
    auth_namespace: str = "auth",
) -> Dict[str, Any]:
    """Kubeflow 系統無法登入時，檢查 Istio gateway、dex、centraldashboard 健康狀態。"""
    findings = []
    suspected = []

    # Deployments — oidc-authservice falls back to StatefulSet if not found as Deployment
    standard_deployments = [
        (kubeflow_namespace, "centraldashboard"),
        (kubeflow_namespace, "jupyter-web-app-deployment"),
        (ingress_namespace, "istio-ingressgateway"),
        (auth_namespace, "dex"),
    ]
    for ns, name in standard_deployments:
        findings.append(
            {
                "title": f"Deployment {ns}/{name}",
                "detail": _deployment_health(ns, name),
            }
        )

    oidc_health = _deployment_or_statefulset_health(auth_namespace, "oidc-authservice")
    findings.append({"title": f"oidc-authservice ({auth_namespace})", "detail": oidc_health})

    # OIDC authservice config (non-sensitive)
    oidc_cfg = _oidc_config_summary(auth_namespace)
    findings.append({"title": "OIDC authservice config", "detail": oidc_cfg})

    # dex config summary
    dex_cfg = _dex_config_summary(auth_namespace)
    findings.append({"title": "dex config", "detail": dex_cfg})

    # Istio Gateway spec
    try:
        gw = _custom_api().get_namespaced_custom_object(
            "networking.istio.io", "v1beta1", kubeflow_namespace, "gateways", "kubeflow-gateway"
        )
        gw_spec = gw.get("spec", {})
        servers = [
            {
                "port": s.get("port", {}),
                "hosts": s.get("hosts", []),
                "tls": s.get("tls"),
            }
            for s in gw_spec.get("servers", [])
        ]
        findings.append(
            {
                "title": "Gateway",
                "detail": {
                    "name": gw.get("metadata", {}).get("name"),
                    "selector": gw_spec.get("selector"),
                    "servers": servers,
                },
            }
        )
    except ApiException:
        findings.append({"title": "Gateway", "detail": "NotFound"})
        suspected.append({"cause": "MissingGateway", "evidence": "kubeflow-gateway not found in kubeflow namespace"})

    # RequestAuthentication (OIDC JWT enforcement)
    req_auths = _request_authentications(kubeflow_namespace)
    if req_auths:
        findings.append({"title": "RequestAuthentication", "detail": req_auths})
    else:
        findings.append({"title": "RequestAuthentication", "detail": "none found in kubeflow namespace"})
        suspected.append({"cause": "MissingRequestAuthentication", "evidence": "No RequestAuthentication in kubeflow namespace — OIDC JWT not enforced by Istio"})

    # AuthorizationPolicy
    auth_policies = _authorization_policies(kubeflow_namespace)
    findings.append({"title": "AuthorizationPolicy", "detail": auth_policies or "none found"})

    # oidc-authservice service + endpoints
    try:
        _core_api().read_namespaced_service("oidc-authservice", auth_namespace)
        ep = _endpoints_for_service(auth_namespace, "oidc-authservice")
        ep_summary = _summarize_endpoints(ep)
        findings.append({"title": "oidc-authservice service endpoints", "detail": ep_summary})
        if ep_summary.get("ready", 0) == 0:
            suspected.append({"cause": "OIDCServiceNoReadyEndpoints", "evidence": f"oidc-authservice service has no ready endpoints: {ep_summary}"})
    except ApiException:
        findings.append({"title": "oidc-authservice service", "detail": "NotFound"})
        suspected.append({"cause": "OIDCServiceMissing", "evidence": "oidc-authservice Service not found in auth namespace"})

    for ns in {kubeflow_namespace, ingress_namespace, auth_namespace}:
        events = _collect_events(ns)
        warnings = _dedupe_events(events, severity=["Warning"])
        if warnings:
            findings.append({"title": f"Warnings in {ns}", "detail": warnings[:20]})

    for finding in findings:
        detail = finding.get("detail", {})
        if isinstance(detail, dict) and detail.get("status") == "Degraded":
            suspected.append(
                {
                    "cause": f"{finding.get('title')} degraded",
                    "evidence": detail,
                }
            )

    # OIDC-specific config issue detection
    if oidc_cfg.get("found"):
        provider = oidc_cfg.get("data", {}).get("OIDC_PROVIDER") or oidc_cfg.get("data", {}).get("oidc_provider")
        if not provider:
            suspected.append({"cause": "OIDCProviderNotConfigured", "evidence": "OIDC_PROVIDER not set in oidc-authservice config"})
    if dex_cfg.get("found") and not dex_cfg.get("issuer"):
        suspected.append({"cause": "DexIssuerMissing", "evidence": "dex ConfigMap found but no issuer URL parsed"})

    return {"status": "OK", "findings": findings, "suspected_causes": suspected}


def _parse_groups(group_annotation: str) -> List[str]:
    """將逗號分隔的 group annotation 拆成列表，去除空白。"""
    if not group_annotation:
        return []
    return [g.strip() for g in group_annotation.split(",") if g.strip()]


def _profile_to_account(p: Dict[str, Any]) -> Dict[str, Any]:
    """將 Profile CR 轉成帳號資訊 dict。"""
    meta = p.get("metadata", {})
    ann = meta.get("annotations") or {}
    spec = p.get("spec", {})
    owner = spec.get("owner", {})
    groups = _parse_groups(ann.get("group", ""))
    manager_group_raw = ann.get("manager-group", "")
    manager_groups = _parse_groups(manager_group_raw)
    return {
        "name": meta.get("name"),
        "owner_email": owner.get("name"),
        "groups": groups,
        "is_manager": ann.get("manager") == "manager",
        "manager_groups": manager_groups,
        "quota": {
            "cpu": ann.get("cpu"),
            "gpu": ann.get("gpu"),
            "memory_gi": ann.get("memory"),
        },
        "delete_date": ann.get("delete_date"),
        "created_at": meta.get("creationTimestamp"),
    }


@mcp.tool("observe.account_info")
def account_info(profile_name: str) -> Dict[str, Any]:
    """查詢指定帳號（Kubeflow Profile）的詳細資料，包含擁有者 email、群組、manager 權限與資源配額。"""
    _ensure_client()
    try:
        profile = _custom_api().get_cluster_custom_object(
            "kubeflow.org", "v1", "profiles", profile_name
        )
    except ApiException as exc:
        return {"status": "FAIL", "error": f"Profile '{profile_name}' not found: {exc}"}

    return {"status": "OK", "account": _profile_to_account(profile)}


@mcp.tool("observe.group_accounts")
def group_accounts(group_name: str) -> Dict[str, Any]:
    """列出指定群組內所有帳號，包含各帳號的 manager 狀態與配額。群組名稱大小寫不敏感。"""
    _ensure_client()
    try:
        resp = _custom_api().list_cluster_custom_object("kubeflow.org", "v1", "profiles")
    except ApiException as exc:
        return {"status": "FAIL", "error": str(exc)}

    group_lower = group_name.lower()
    members = []
    managers = []

    for p in resp.get("items", []):
        acct = _profile_to_account(p)
        matched = any(g.lower() == group_lower for g in acct["groups"])
        if not matched:
            continue
        is_manager_of_group = any(g.lower() == group_lower for g in acct["manager_groups"])
        row = {**acct, "is_manager_of_group": is_manager_of_group}
        if is_manager_of_group:
            managers.append(row)
        else:
            members.append(row)

    return {
        "status": "OK",
        "group": group_name,
        "total": len(managers) + len(members),
        "manager_count": len(managers),
        "member_count": len(members),
        "managers": managers,
        "members": members,
    }


@mcp.tool("observe.monthly_report")
def monthly_report(
    namespace: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> Dict[str, Any]:
    """查詢指定 namespace 的月度資源使用報告（CPU/GPU 使用量與費用 NTD）。

    使用 Prometheus v71 指標計算 billable usage。
    預設查詢上個月；可指定 year + month 查詢特定月份。
    """
    try:
        start, end, r_year, r_month = _month_boundaries(year, month)
    except ValueError as exc:
        return {"status": "FAIL", "error": str(exc)}

    warnings: List[str] = []
    step = 3600

    try:
        cpu_cores_result = _prom_query_range(
            _build_ns_prom_query("cgu_namespace_billable_cpu_cores", namespace),
            start, end, step,
        )
        gpu_cards_result = _prom_query_range(
            _build_ns_prom_query("cgu:namespace_billable_gpu_cards_total", namespace),
            start, end, step,
        )
        cpu_rate_result = _prom_query_range(
            _build_ns_prom_query("cgu_namespace_billable_cpu_cost_per_minute", namespace),
            start, end, step,
        )
        gpu_rate_result = _prom_query_range(
            _build_ns_prom_query("cgu_namespace_billable_gpu_cost_per_minute", namespace),
            start, end, step,
        )
    except ValueError as exc:
        return {"status": "FAIL", "error": str(exc)}

    cpu_cost_per_min: Optional[float] = None
    gpu_cost_per_min: Optional[float] = None
    try:
        cm = _core_api().read_namespaced_config_map(
            "node-resource-monitor-config-v71", "cgu",
        )
        cm_data = cm.data or {}
        cpu_cost_per_min = float(cm_data["cpuCostPerMinute"])
        gpu_cost_per_min = float(cm_data["gpuCostPerMinute"])
    except ApiException as exc:
        warnings.append(f"ConfigMap read failed: {exc.reason}")
    except (KeyError, ValueError, TypeError) as exc:
        warnings.append(f"ConfigMap parse error: {exc}")

    if not cpu_cores_result and not gpu_cards_result:
        warnings.append("Prometheus returned no data for this namespace")

    cpu_hours, cpu_billable_min = _compute_billable_usage(
        cpu_cores_result, cpu_rate_result, step,
    )
    gpu_hours, gpu_billable_min = _compute_billable_usage(
        gpu_cards_result, gpu_rate_result, step,
    )

    cpu_avg_cores = 0.0
    if cpu_hours > 0:
        days_in_month = calendar.monthrange(r_year, r_month)[1]
        cpu_avg_cores = cpu_hours / (days_in_month * 24)

    gpu_avg_cards = 0.0
    if gpu_hours > 0:
        days_in_month = calendar.monthrange(r_year, r_month)[1]
        gpu_avg_cards = gpu_hours / (days_in_month * 24)

    cpu_cost = cpu_billable_min * cpu_cost_per_min if cpu_cost_per_min is not None else None
    gpu_cost = gpu_billable_min * gpu_cost_per_min if gpu_cost_per_min is not None else None

    if cpu_cost is not None and gpu_cost is not None:
        total_cost = cpu_cost + gpu_cost
    else:
        total_cost = None
        if cpu_cost_per_min is None or gpu_cost_per_min is None:
            warnings.append("Cost unavailable: ConfigMap rate missing")

    start_dt = datetime.fromtimestamp(start, tz=timezone.utc)
    end_dt = datetime.fromtimestamp(end, tz=timezone.utc)

    return {
        "status": "OK",
        "namespace": namespace,
        "period": {
            "year": r_year,
            "month": r_month,
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
        },
        "data_source": "Prometheus v71",
        "cpu": {
            "billable_hours": round(cpu_hours, 2),
            "average_cores": round(cpu_avg_cores, 4),
            "cost": round(cpu_cost, 2) if cpu_cost is not None else None,
        },
        "gpu": {
            "billable_hours": round(gpu_hours, 2),
            "average_cards": round(gpu_avg_cards, 4),
            "cost": round(gpu_cost, 2) if gpu_cost is not None else None,
        },
        "total_cost": round(total_cost, 2) if total_cost is not None else None,
        "warnings": warnings,
    }


@mcp.tool("repair.monitor_start")
def monitor_start(profile: str = "kubeflow-core") -> Dict[str, Any]:
    """啟動背景監控，定期檢查核心系統服務健康狀態，可選自動修復降級的 deployment。"""
    if MONITOR_STATE.running:
        return {"status": "OK", "detail": "already running"}
    MONITOR_STATE.running = True
    MONITOR_STATE.stop_event.clear()
    thread = threading.Thread(target=_monitor_loop, args=(profile,), daemon=True)
    MONITOR_STATE.thread = thread
    thread.start()
    return {"status": "OK", "detail": f"started profile {profile}"}


@mcp.tool("repair.monitor_stop")
def monitor_stop() -> Dict[str, Any]:
    """停止背景監控。"""
    if not MONITOR_STATE.running:
        return {"status": "OK", "detail": "not running"}
    MONITOR_STATE.stop_event.set()
    if MONITOR_STATE.thread and MONITOR_STATE.thread.is_alive():
        MONITOR_STATE.thread.join(timeout=5)
    MONITOR_STATE.running = False
    return {"status": "OK", "detail": "stopped"}


@mcp.tool("repair.monitor_status")
def monitor_status() -> Dict[str, Any]:
    """查看監控目前的運行狀態與最近一次的檢查結果。"""
    return {
        "status": "OK",
        "running": MONITOR_STATE.running,
        "last_status": MONITOR_STATE.last_status,
        "last_actions": MONITOR_STATE.last_actions,
    }


@mcp.tool("repair.rollout_restart")
def repair_rollout_restart(namespace: str, deployment: str, plan: bool = True) -> Dict[str, Any]:
    """重啟指定 deployment，用於修復服務降級。預設為 plan 模式（不實際執行），傳入 plan=false 才會真正重啟。"""
    if plan:
        return {
            "status": "PLAN",
            "target": f"{namespace}/{deployment}",
            "detail": "would patch deployment template annotation",
        }
    return _rollout_restart(namespace, deployment)


@mcp.tool("repair.delete_pod")
def repair_delete_pod(namespace: str, pod_name: str, plan: bool = True) -> Dict[str, Any]:
    """刪除 pod 以觸發重啟，用於修復卡住的 notebook pod。預設為 plan 模式（不實際執行），傳入 plan=false 才會真正刪除。"""
    if plan:
        return {
            "status": "PLAN",
            "target": f"{namespace}/{pod_name}",
            "detail": "would delete pod to trigger restart",
        }
    return _delete_pod(namespace, pod_name)


_IMAGE_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$")
_PURGE_STATUS_RE = re.compile(r"PURGE_STATUS=(\S+)\s+RUNTIME=(\S+)\s+ERROR=(.*)")
_PURGE_NAMESPACE = "kube-system"
_PURGE_TERMINAL_STATES = {"removed", "already_absent", "failed", "pod_failed"}


def _validate_image_ref(image_ref: str) -> None:
    if not image_ref or not isinstance(image_ref, str):
        raise ValueError("image_ref must be a non-empty string")
    if len(image_ref) > 255:
        raise ValueError("image_ref is too long")
    if "*" in image_ref:
        raise ValueError("wildcard is not allowed in image_ref")
    if not _IMAGE_REF_RE.match(image_ref):
        raise ValueError(
            "invalid image_ref. Allowed characters: letters, numbers, '.', '_', '/', ':', '@', '-'"
        )


def _build_purge_script(image_ref: str) -> str:
    image_ref_quoted = shlex.quote(image_ref)
    return f"""set +e

IMAGE_REF={image_ref_quoted}
RUNTIME=""
STATUS=""
ERROR=""

if command -v crictl >/dev/null 2>&1 && crictl info >/dev/null 2>&1; then
    RUNTIME="crictl"

    if crictl inspecti "$IMAGE_REF" >/dev/null 2>&1; then
        if crictl rmi "$IMAGE_REF" >/tmp/rmi.out 2>&1; then
            STATUS="removed"
        else
            STATUS="failed"
            ERROR="$(cat /tmp/rmi.out | tr '\\n' ' ' | cut -c1-500)"
        fi
    else
        STATUS="already_absent"
    fi

elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    RUNTIME="docker"

    if docker image inspect "$IMAGE_REF" >/dev/null 2>&1; then
        if docker rmi -f "$IMAGE_REF" >/tmp/rmi.out 2>&1; then
            STATUS="removed"
        else
            STATUS="failed"
            ERROR="$(cat /tmp/rmi.out | tr '\\n' ' ' | cut -c1-500)"
        fi
    else
        STATUS="already_absent"
    fi

else
    RUNTIME="none"
    STATUS="failed"
    ERROR="no_supported_runtime"
fi

echo "PURGE_STATUS=$STATUS RUNTIME=$RUNTIME ERROR=$ERROR"

sleep infinity
"""


def _create_purge_daemonset(suffix: str, image_ref: str) -> str:
    name = f"image-purge-{suffix}"
    script = _build_purge_script(image_ref)
    labels = {
        "managed-by": "kubeflow-mcp",
        "purpose": "image-purge",
        "image-purge-id": suffix,
    }

    container = client.V1Container(
        name="purger",
        image="ubuntu:22.04",
        image_pull_policy="IfNotPresent",
        command=["nsenter", "--mount=/proc/1/ns/mnt", "--", "sh", "-c", script],
        security_context=client.V1SecurityContext(privileged=True),
    )

    pod_spec = client.V1PodSpec(
        containers=[container],
        host_pid=True,
        tolerations=[client.V1Toleration(operator="Exists")],
        restart_policy="Always",
    )

    template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(labels=labels),
        spec=pod_spec,
    )

    daemonset = client.V1DaemonSet(
        api_version="apps/v1",
        kind="DaemonSet",
        metadata=client.V1ObjectMeta(name=name, labels=labels),
        spec=client.V1DaemonSetSpec(
            selector=client.V1LabelSelector(match_labels={"image-purge-id": suffix}),
            template=template,
        ),
    )

    _apps_api().create_namespaced_daemon_set(namespace=_PURGE_NAMESPACE, body=daemonset)
    return name


def _delete_purge_daemonset(name: str) -> None:
    _apps_api().delete_namespaced_daemon_set(
        name=name,
        namespace=_PURGE_NAMESPACE,
        propagation_policy="Background",
    )


def _safe_read_pod_log(pod_name: str) -> Optional[str]:
    try:
        return _core_api().read_namespaced_pod_log(
            name=pod_name,
            namespace=_PURGE_NAMESPACE,
        )
    except ApiException as exc:
        if exc.status in (400, 404):
            return None
        return None
    except Exception:
        return None


def _parse_purge_status(log_text: str) -> Optional[Dict[str, Any]]:
    match = _PURGE_STATUS_RE.search(log_text or "")
    if not match:
        return None
    return {
        "status": match.group(1),
        "runtime_used": match.group(2),
        "error": match.group(3).strip(),
    }


def _poll_purge_results(
    suffix: str,
    target_nodes: List[str],
    timeout_seconds: int,
) -> Dict[str, Dict[str, Any]]:
    deadline = time.time() + timeout_seconds
    results: Dict[str, Dict[str, Any]] = {}
    label_selector = f"image-purge-id={suffix}"

    while time.time() < deadline:
        try:
            pods = _core_api().list_namespaced_pod(
                namespace=_PURGE_NAMESPACE,
                label_selector=label_selector,
            ).items
        except ApiException:
            time.sleep(2)
            continue

        for pod in pods:
            node_name = pod.spec.node_name
            if not node_name:
                continue
            if results.get(node_name, {}).get("status") in _PURGE_TERMINAL_STATES:
                continue

            phase = pod.status.phase
            if phase == "Pending":
                results[node_name] = {
                    "node_name": node_name,
                    "status": "pending",
                    "runtime_used": None,
                    "error": None,
                }
            elif phase == "Running":
                log = _safe_read_pod_log(pod.metadata.name)
                if log is None:
                    results[node_name] = {
                        "node_name": node_name,
                        "status": "running_no_status",
                        "runtime_used": None,
                        "error": None,
                    }
                else:
                    parsed = _parse_purge_status(log)
                    if parsed:
                        results[node_name] = {"node_name": node_name, **parsed}
                    else:
                        results[node_name] = {
                            "node_name": node_name,
                            "status": "running_no_status",
                            "runtime_used": None,
                            "error": None,
                        }
            elif phase == "Failed":
                results[node_name] = {
                    "node_name": node_name,
                    "status": "pod_failed",
                    "runtime_used": None,
                    "error": "daemonset pod failed",
                }

        if target_nodes and all(
            results.get(n, {}).get("status") in _PURGE_TERMINAL_STATES
            for n in target_nodes
        ):
            break

        time.sleep(2)

    for node in target_nodes:
        if (
            node not in results
            or results[node].get("status") not in _PURGE_TERMINAL_STATES
        ):
            results[node] = {
                "node_name": node,
                "status": "timed_out",
                "runtime_used": None,
                "error": "timeout waiting for purge status",
            }

    return results


_PURGE_SCOPE_NOTE = (
    "This tool only removes cached images from nodes. "
    "It does not restart Pods, Deployments, or Notebook workloads."
)


def _build_purge_plan_response(image_ref: str, target_nodes: List[str]) -> Dict[str, Any]:
    return {
        "action": "purge_image",
        "plan": True,
        "image_ref": image_ref,
        "target_namespace": _PURGE_NAMESPACE,
        "target_nodes": target_nodes,
        "will_create_daemonset": True,
        "will_delete_image_cache": True,
        "will_restart_workload": False,
        "note": _PURGE_SCOPE_NOTE,
    }


def _build_purge_execute_response(
    image_ref: str,
    daemonset_name: str,
    results: Dict[str, Dict[str, Any]],
    target_nodes: List[str],
    cleanup_error: Optional[str],
) -> Dict[str, Any]:
    per_node = [results[n] for n in target_nodes if n in results]
    summary = {
        "removed": 0,
        "already_absent": 0,
        "failed": 0,
        "pod_failed": 0,
        "timed_out": 0,
    }
    for r in per_node:
        status = r.get("status")
        if status in summary:
            summary[status] += 1

    response: Dict[str, Any] = {
        "action": "purge_image",
        "plan": False,
        "image_ref": image_ref,
        "daemonset_name": daemonset_name,
        "namespace": _PURGE_NAMESPACE,
        "timed_out": summary["timed_out"] > 0,
        "summary": summary,
        "per_node": per_node,
        "note": _PURGE_SCOPE_NOTE,
    }
    if cleanup_error:
        response["cleanup_error"] = cleanup_error
    return response


def _purge_image_impl(
    image_ref: str,
    plan: bool,
    timeout_seconds: int,
) -> Dict[str, Any]:
    _validate_image_ref(image_ref)

    try:
        target_nodes = [n.metadata.name for n in _core_api().list_node().items]
    except ApiException as exc:
        return {
            "status": "FAIL",
            "action": "purge_image",
            "error": f"list_node failed: {exc}",
        }

    if plan:
        return _build_purge_plan_response(image_ref, target_nodes)

    suffix = uuid.uuid4().hex[:8]
    daemonset_name = f"image-purge-{suffix}"
    cleanup_error: Optional[str] = None
    results: Dict[str, Dict[str, Any]] = {}

    try:
        try:
            _create_purge_daemonset(suffix, image_ref)
        except ApiException as exc:
            return {
                "status": "FAIL",
                "action": "purge_image",
                "error": f"create DaemonSet failed: {exc}",
            }

        results = _poll_purge_results(suffix, target_nodes, timeout_seconds)
    finally:
        try:
            _delete_purge_daemonset(daemonset_name)
        except ApiException as exc:
            cleanup_error = f"{exc}"
        except Exception as exc:
            cleanup_error = f"{exc}"

    return _build_purge_execute_response(
        image_ref, daemonset_name, results, target_nodes, cleanup_error
    )


@mcp.tool("repair.purge_image")
def repair_purge_image(
    image_ref: str,
    plan: bool = True,
    timeout_seconds: int = 180,
) -> Dict[str, Any]:
    """跨所有 K8s 節點刪除指定 container image cache。預設 plan=True 僅預覽。

    僅清除節點上的 image cache：不會重啟 Pod、Deployment 或 Notebook workload。
    Running 中的 Pod 不會自動換成新版 image。
    """
    try:
        return _purge_image_impl(
            image_ref=image_ref,
            plan=plan,
            timeout_seconds=timeout_seconds,
        )
    except ValueError as exc:
        return {"status": "FAIL", "action": "purge_image", "error": str(exc)}


@mcp.tool("observe.node_diagnose")
def node_diagnose(node_name: str) -> Dict[str, Any]:
    """Read Node conditions/events, GPU registration, SSH GPU probe and host service health."""
    return run_operation(_core_api, "diagnose", node_name)


@mcp.tool("observe.node_maintenance_preflight")
def node_maintenance_preflight(node_name: str) -> Dict[str, Any]:
    """Inspect affected work, local storage and drain blockers; remind users to checkpoint."""
    return run_operation(_core_api, "preflight", node_name)


@mcp.tool("repair.node_auto_repair")
def repair_node_auto_repair(
    node_name: str, plan: bool = True, timeout_seconds: int = 60,
) -> Dict[str, Any]:
    """Repair allowlisted failed services/device-plugin only; never reboot or evict user work."""
    return run_operation(_core_api, "auto_repair", node_name, plan=plan, timeout=timeout_seconds)


@mcp.tool("repair.node_reboot")
def repair_node_reboot(
    node_name: str, plan: bool = True, confirm_reboot: bool = False,
    checkpoint_confirmed: bool = False, users_notified: bool = False,
    reboot_reason: str = "", timeout_seconds: int = 600,
    approved_workload_uids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Approved worker maintenance: cordon, PDB-aware drain, verify replacements, reboot, verify, uncordon.

    Obtain explicit human reboot approval and checkpoint/notification confirmation for affected
    user work before setting confirmation flags. Failures keep the Node cordoned for node_resume.
    """
    return run_operation(_core_api, "reboot", node_name, plan=plan, confirm=confirm_reboot,
                         checkpoint=checkpoint_confirmed, notified=users_notified,
                         reason=reboot_reason, timeout=timeout_seconds,
                         approved_workload_uids=approved_workload_uids)


@mcp.tool("repair.node_resume")
def repair_node_resume(
    node_name: str, plan: bool = True, confirm_resume: bool = False,
) -> Dict[str, Any]:
    """Verify persistent maintenance state and host health before restoring original scheduling."""
    return run_operation(_core_api, "resume", node_name, plan=plan, confirm=confirm_resume)


@mcp.tool("observe.gpu_usage")
def gpu_usage(window_hours: int = 24) -> Dict[str, Any]:
    """誰占用 GPU：每台 Node 的 GPU 配置數與剩餘數、占用 GPU 的 Pod／Notebook、已跑多久、觀察期間的 CPU 平均與尖峰。

    叢集沒有 DCGM exporter，所以沒有 GPU 使用率；CPU 低不代表 GPU 閒置。
    """
    return workload_ops.gpu_usage(_core_api(), _prom_query, window_hours)


@mcp.tool("observe.idle_notebooks")
def idle_notebooks(
    window_hours: int = 24,
    cpu_threshold_cores: float = 0.05,
    peak_threshold_cores: float = 0.2,
    gpu_only: bool = False,
) -> Dict[str, Any]:
    """找出可能閒置的 Notebook：觀察期間 CPU 平均與尖峰都低於門檻（verdict=likely_idle）。

    叢集沒有使用者活動紀錄，結果是推測（confidence_basis=cpu_heuristic）；停止前要先聯絡使用者。
    gpu_only=true 只看占用 GPU 的 Notebook。
    """
    return workload_ops.idle_notebooks(
        _core_api(), _prom_query, window_hours, cpu_threshold_cores, peak_threshold_cores, gpu_only,
    )


@mcp.tool("observe.pod_logs")
def pod_logs(
    namespace: str,
    pod_name: str,
    container: Optional[str] = None,
    tail_lines: int = 200,
    since_minutes: Optional[int] = None,
    previous: bool = False,
) -> Dict[str, Any]:
    """讀任一 Pod 的 log（最多 1000 行、256KB），並附重啟次數與上次結束原因。

    previous=true 讀上一次（崩潰前）的 log。明顯的密碼、token 會被遮蔽，但這只是盡力而為，
    回報時不要整段貼出 log。權限不足時回傳 reason=forbidden。
    """
    return workload_ops.pod_logs(
        _core_api(), namespace, pod_name, container, tail_lines, since_minutes, previous,
    )


@mcp.tool("repair.notebook_stop")
def repair_notebook_stop(
    namespace: str,
    notebook_name: str,
    plan: bool = True,
    confirm_stop: bool = False,
    stop_reason: str = "",
) -> Dict[str, Any]:
    """停止 Notebook 以釋放 GPU（Kubeflow 的 kubeflow-resource-stopped annotation）；Notebook 與 PVC 保留。

    預設 plan=true 只列出影響。這是 L2：Pod 會被刪除、沒存檔的內容會遺失。先通知使用者並取得操作者
    明確同意，再以 plan=false、confirm_stop=true、stop_reason 執行。
    """
    return workload_ops.notebook_stop(
        _custom_api(), _core_api(), namespace, notebook_name, plan, confirm_stop, stop_reason,
    )


@mcp.tool("repair.notebook_start")
def repair_notebook_start(
    namespace: str, notebook_name: str, plan: bool = True, confirm_start: bool = False,
) -> Dict[str, Any]:
    """重新啟動已停止的 Notebook（移除 stop annotation）。預設 plan=true；執行需 plan=false、confirm_start=true。"""
    return workload_ops.notebook_start(_custom_api(), namespace, notebook_name, plan, confirm_start)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
