"""GPU holders, idle notebooks, Pod logs and notebook stop/start for kubeflow-mcp.

Data sources checked on this cluster (2026-11):

- GPU holders come from Pod resource requests/limits (`nvidia.com/gpu`); there is no DCGM
  exporter, so GPU utilisation is unknown and every result says so.
- Notebook culling is off (no `notebooks.kubeflow.org/last-activity`), so "idle" is inferred
  from the Pod-level cAdvisor series `container_cpu_usage_seconds_total` (no `container` label).
- Stopping a notebook uses the Kubeflow convention the dashboard UI uses: the
  `kubeflow-resource-stopped` annotation makes the controller scale the StatefulSet to 0 and
  keeps the Notebook and its PVCs; removing it starts the notebook again.

Every function takes its API clients and Prometheus query function as arguments so tests can
pass fakes. Errors come back as `{"status": "FAIL", ...}`; nothing raises to the MCP caller.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from kubernetes.client import ApiException

GPU_RESOURCE = "nvidia.com/gpu"
NOTEBOOK_LABEL = "notebook-name"
STOP_ANNOTATION = "kubeflow-resource-stopped"
STOP_REASON_ANNOTATION = "kubeflow-mcp/stop-reason"
STOP_BY_ANNOTATION = "kubeflow-mcp/stopped-by-tool"
NOTEBOOK_API = ("kubeflow.org", "v1", "notebooks")

MAX_TAIL_LINES = 1000
MAX_LOG_BYTES = 256 * 1024
MAX_SINCE_MINUTES = 7 * 24 * 60
MIN_REASON = 4
MAX_REASON = 200
CPU_STEP = "10m"

GPU_UTILISATION_NOTE = (
    "叢集沒有 DCGM exporter，讀不到 GPU 使用率；這裡只有「誰占用幾張卡」。"
    "CPU 很低不一定代表 GPU 沒在算，停止前請先聯絡使用者。"
)
IDLE_NOTE = (
    "叢集沒有啟用 notebook culling，沒有使用者活動紀錄；閒置是用 Pod 的 CPU 用量推測，"
    "不是事實。停止前請先聯絡使用者。"
)

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")

# Best-effort masking before logs reach the model; it does not make logs safe to share.
_REDACTIONS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "<redacted private key>"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "<redacted jwt>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted aws key>"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{16,})"), "<redacted api key>"),
    (re.compile(
        r"(?i)\b((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization)"
        r"[\"']?\s*[:=]\s*)[\"']?[^\s\"',;]+"
    ), r"\1<redacted>"),
    (re.compile(r"([?&](?:token|key|password|sig|signature)=)[^&\s]+", re.I), r"\1<redacted>"),
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fail(error: str, **extra: Any) -> Dict[str, Any]:
    return {"status": "FAIL", "error": error, **extra}


def _api_error(exc: ApiException, what: str) -> Dict[str, Any]:
    if exc.status == 403:
        return _fail(
            f"權限不足：目前的 Kubernetes 憑證不能{what}",
            reason="forbidden",
            hint="這不是叢集故障；需要管理員授權對應權限後才能使用。",
        )
    if exc.status == 404:
        return _fail(f"找不到：{what}", reason="not_found")
    return _fail(f"Kubernetes API 錯誤（{exc.status} {exc.reason}）：{what}", reason="api_error")


def _check_name(value: Any, label: str, pattern: re.Pattern = _DNS_LABEL, limit: int = 63) -> str:
    if not isinstance(value, str) or len(value) > limit or not pattern.fullmatch(value):
        raise ValueError(f"{label} 不是合法的 Kubernetes 名稱")
    return value


def _quantity(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def pod_gpus(pod: Any) -> int:
    """GPUs a Pod holds: limits win (extended resources must match requests), init containers ignored."""
    total = 0
    for container in pod.spec.containers or []:
        resources = container.resources
        if resources is None:
            continue
        limits = resources.limits or {}
        requests = resources.requests or {}
        total += _quantity(limits.get(GPU_RESOURCE, requests.get(GPU_RESOURCE, 0)))
    return total


def _owner_kind(pod: Any) -> Optional[str]:
    owners = pod.metadata.owner_references or []
    return owners[0].kind if owners else None


def _started_at(pod: Any) -> Optional[datetime]:
    started = pod.status.start_time if pod.status else None
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started


def _hours_since(started: Optional[datetime], now: datetime) -> Optional[float]:
    return round((now - started).total_seconds() / 3600, 1) if started else None


def cpu_by_pod(
    prom: Callable[[str], List[Dict[str, Any]]],
    namespaces: Iterable[str],
    window_hours: int,
) -> Tuple[Dict[Tuple[str, str], Dict[str, float]], Optional[str]]:
    """Average and peak CPU cores per (namespace, pod) over the window, from Pod-level cAdvisor series."""
    names = sorted({_check_name(ns, "namespace") for ns in namespaces})
    if not names:
        return {}, None
    selector = f'namespace=~"{"|".join(names)}"'
    # Pod-level cgroup series have no `container` label on this cluster's kubelet.
    rate = f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{selector}}}[5m]))"
    result: Dict[Tuple[str, str], Dict[str, float]] = {}
    try:
        for key, query in (
            ("avg", f"avg_over_time({rate}[{window_hours}h:{CPU_STEP}])"),
            ("peak", f"max_over_time({rate}[{window_hours}h:{CPU_STEP}])"),
        ):
            for series in prom(query):
                metric = series.get("metric") or {}
                value = series.get("value") or [None, None]
                try:
                    cores = round(float(value[1]), 4)
                except (TypeError, ValueError):
                    continue
                result.setdefault((metric.get("namespace"), metric.get("pod")), {})[key] = cores
    except ValueError as exc:
        return {}, f"Prometheus 查詢失敗：{exc}"
    return result, None


def prometheus_request(
    base_url: Optional[str], endpoint: str, params: Dict[str, Any], timeout: float = 30,
) -> List[Dict[str, Any]]:
    """Read a Prometheus instant or range query only when the operator supplied a URL."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("PROMETHEUS_URL is not configured")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("PROMETHEUS_URL must be an HTTP(S) base URL")
    url = f"{base}/api/v1/{endpoint}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ValueError(f"Prometheus request failed: {exc}") from exc
    if body.get("status") != "success":
        raise ValueError(f"Prometheus error: {body.get('error', body.get('errorType', 'unknown'))}")
    return body.get("data", {}).get("result", [])


def prometheus_query(
    base_url: Optional[str], timeout: float = 30,
) -> Callable[[str], List[Dict[str, Any]]]:
    """Defer missing configuration to query time so the collector can still list workloads."""
    def query(expr: str) -> List[Dict[str, Any]]:
        return prometheus_request(base_url, "query", {"query": expr}, timeout)

    return query


def _running_pods(core: Any, label_selector: Optional[str] = None) -> List[Any]:
    kwargs: Dict[str, Any] = {"field_selector": "status.phase=Running"}
    if label_selector:
        kwargs["label_selector"] = label_selector
    return core.list_pod_for_all_namespaces(**kwargs).items or []


def gpu_usage(core: Any, prom: Callable[[str], List[Dict[str, Any]]], window_hours: int = 24) -> Dict[str, Any]:
    """Which Pods hold GPUs on which Node, how long, and how busy their CPU has been."""
    if not 1 <= int(window_hours) <= 168:
        return _fail("window_hours 必須介於 1 到 168")
    now = _now()
    try:
        nodes = core.list_node().items or []
        pods = _running_pods(core)
    except ApiException as exc:
        return _api_error(exc, "列出全叢集的 Node 與 Pod")

    holders = []
    for pod in pods:
        gpus = pod_gpus(pod)
        if gpus <= 0:
            continue
        started = _started_at(pod)
        labels = pod.metadata.labels or {}
        holders.append({
            "namespace": pod.metadata.namespace,
            "pod": pod.metadata.name,
            "node": pod.spec.node_name,
            "gpus": gpus,
            "notebook": labels.get(NOTEBOOK_LABEL),
            "owner_kind": _owner_kind(pod),
            "started_at": started.isoformat() if started else None,
            "running_hours": _hours_since(started, now),
        })

    warnings: List[str] = []
    cpu, error = cpu_by_pod(prom, {h["namespace"] for h in holders}, int(window_hours))
    if error:
        warnings.append(error)
    for holder in holders:
        usage = cpu.get((holder["namespace"], holder["pod"]))
        holder["cpu_avg_cores"] = usage.get("avg") if usage else None
        holder["cpu_peak_cores"] = usage.get("peak") if usage else None

    node_rows = []
    for node in nodes:
        allocatable = _quantity((node.status.allocatable or {}).get(GPU_RESOURCE, 0))
        held = sum(h["gpus"] for h in holders if h["node"] == node.metadata.name)
        if allocatable or held:
            node_rows.append({
                "node": node.metadata.name,
                "allocatable": allocatable,
                "allocated": held,
                "free": max(allocatable - held, 0),
            })
    holders.sort(key=lambda h: (h["node"] or "", -h["gpus"], h["namespace"], h["pod"]))
    return {
        "status": "OK",
        "window_hours": int(window_hours),
        "nodes": node_rows,
        "holders": holders,
        "gpu_utilisation": None,
        "notes": [GPU_UTILISATION_NOTE],
        "warnings": warnings,
    }


def idle_notebooks(
    core: Any,
    prom: Callable[[str], List[Dict[str, Any]]],
    window_hours: int = 24,
    cpu_threshold_cores: float = 0.05,
    peak_threshold_cores: float = 0.2,
    gpu_only: bool = False,
) -> Dict[str, Any]:
    """Running notebooks whose CPU stayed under the thresholds for the whole window.

    A notebook is every Running Pod with its `notebook-name` label: the server Pod (StatefulSet)
    plus, for VM notebooks, the KubeVirt launcher and VNC/RDP bridges. Their CPU is summed, so a
    busy VM is not reported idle just because its server Pod is quiet. Summing peaks
    over-estimates the joint peak, which errs towards "active".
    """
    if not 1 <= int(window_hours) <= 168:
        return _fail("window_hours 必須介於 1 到 168")
    if not 0 < cpu_threshold_cores <= 4 or not 0 < peak_threshold_cores <= 8:
        return _fail("CPU 門檻必須大於 0（平均 ≤ 4 核、尖峰 ≤ 8 核）")
    now = _now()
    try:
        pods = _running_pods(core, NOTEBOOK_LABEL)
    except ApiException as exc:
        return _api_error(exc, "列出全叢集的 notebook Pod")

    groups: Dict[Tuple[str, str], List[Any]] = {}
    for pod in pods:
        groups.setdefault((pod.metadata.namespace, pod.metadata.labels[NOTEBOOK_LABEL]), []).append(pod)
    # Only groups with a server Pod are notebooks; a lone bridge is left over from something else.
    groups = {k: v for k, v in groups.items() if any(_owner_kind(p) == "StatefulSet" for p in v)}
    if gpu_only:
        groups = {k: v for k, v in groups.items() if sum(pod_gpus(p) for p in v) > 0}

    warnings: List[str] = []
    cpu, error = cpu_by_pod(prom, {ns for ns, _ in groups}, int(window_hours))
    if error:
        warnings.append(error)

    rows = []
    for (namespace, notebook), members in groups.items():
        server = next(p for p in members if _owner_kind(p) == "StatefulSet")
        hours = _hours_since(_started_at(server), now)
        usages = [cpu.get((namespace, p.metadata.name)) for p in members]
        known = [u for u in usages if u and "avg" in u and "peak" in u]
        avg = round(sum(u["avg"] for u in known), 4) if known else None
        peak = round(sum(u["peak"] for u in known), 4) if known else None
        launcher = next((p for p in members if _owner_kind(p) == "VirtualMachineInstance"), None)
        vm = launcher is not None
        if not known:
            verdict, why = "unknown", "Prometheus 沒有這個 Notebook 的 CPU 資料"
        elif hours is not None and hours < window_hours:
            verdict, why = "too_new", f"只跑了 {hours} 小時，不到觀察時間 {window_hours} 小時"
        elif avg < cpu_threshold_cores and peak < peak_threshold_cores:
            verdict, why = "likely_idle", (
                f"{window_hours} 小時內平均 {avg} 核、最高 {peak} 核，"
                f"都低於門檻（平均 {cpu_threshold_cores}、最高 {peak_threshold_cores}）"
            )
        else:
            verdict, why = "active", f"{window_hours} 小時內平均 {avg} 核、最高 {peak} 核"
        if known and len(known) < len(members):
            why += f"；{len(members) - len(known)} 個 Pod 沒有 CPU 資料"
        rows.append({
            "namespace": namespace,
            "notebook": notebook,
            "kind": "vm" if vm else "container",
            "pods": sorted(p.metadata.name for p in members),
            # A VM runs (and holds its GPU) where virt-launcher is, not where the notebook Pod is.
            "node": (launcher or server).spec.node_name,
            "gpus": sum(pod_gpus(p) for p in members),
            "running_hours": hours,
            "cpu_avg_cores": avg,
            "cpu_peak_cores": peak,
            "verdict": verdict,
            "evidence": why,
        })
    order = {"likely_idle": 0, "unknown": 1, "too_new": 2, "active": 3}
    rows.sort(key=lambda r: (order[r["verdict"]], -r["gpus"], r["namespace"], r["notebook"]))
    return {
        "status": "OK",
        "window_hours": int(window_hours),
        "thresholds": {"cpu_avg_cores": cpu_threshold_cores, "cpu_peak_cores": peak_threshold_cores},
        "summary": {v: sum(1 for r in rows if r["verdict"] == v) for v in order},
        "idle_gpus": sum(r["gpus"] for r in rows if r["verdict"] == "likely_idle"),
        "notebooks": rows,
        "confidence_basis": "cpu_heuristic",
        "notes": [IDLE_NOTE],
        "warnings": warnings,
    }


def redact(text: str) -> Tuple[str, int]:
    count = 0
    for pattern, replacement in _REDACTIONS:
        text, n = pattern.subn(replacement, text)
        count += n
    return text, count


def pod_logs(
    core: Any,
    namespace: str,
    pod_name: str,
    container: Optional[str] = None,
    tail_lines: int = 200,
    since_minutes: Optional[int] = None,
    previous: bool = False,
) -> Dict[str, Any]:
    """The last lines of one container's log, with obvious secrets masked."""
    try:
        _check_name(namespace, "namespace")
        _check_name(pod_name, "Pod 名稱", _DNS_SUBDOMAIN, 253)
        if container is not None:
            _check_name(container, "container 名稱")
    except ValueError as exc:
        return _fail(str(exc))
    if not 1 <= int(tail_lines) <= MAX_TAIL_LINES:
        return _fail(f"tail_lines 必須介於 1 到 {MAX_TAIL_LINES}")
    if since_minutes is not None and not 1 <= int(since_minutes) <= MAX_SINCE_MINUTES:
        return _fail(f"since_minutes 必須介於 1 到 {MAX_SINCE_MINUTES}")

    target = f"{namespace}/{pod_name}"
    try:
        pod = core.read_namespaced_pod(pod_name, namespace)
    except ApiException as exc:
        return _api_error(exc, f"讀取 Pod {target}")
    containers = [c.name for c in pod.spec.containers or []]
    if container is None:
        notebook = (pod.metadata.labels or {}).get(NOTEBOOK_LABEL)
        container = notebook if notebook in containers else containers[0]
    elif container not in containers:
        return _fail(f"Pod {target} 沒有 container {container}", containers=containers)
    statuses = {s.name: s for s in (pod.status.container_statuses or [])} if pod.status else {}
    status = statuses.get(container)
    last = status.last_state.terminated if status and status.last_state else None

    kwargs: Dict[str, Any] = {
        "name": pod_name, "namespace": namespace, "container": container,
        "tail_lines": int(tail_lines), "limit_bytes": MAX_LOG_BYTES, "previous": bool(previous),
    }
    if since_minutes is not None:
        kwargs["since_seconds"] = int(since_minutes) * 60
    try:
        text = core.read_namespaced_pod_log(**kwargs) or ""
    except ApiException as exc:
        if previous and exc.status == 400:
            return _fail(f"{target} 的 {container} 沒有上一次執行的 log（沒有重啟過）", reason="no_previous")
        return _api_error(exc, f"讀取 {target} 的 log")
    text, masked = redact(text)
    lines = text.splitlines()
    return {
        "status": "OK",
        "target": target,
        "container": container,
        "containers": containers,
        "previous": bool(previous),
        "phase": pod.status.phase if pod.status else None,
        "node": pod.spec.node_name,
        "restart_count": status.restart_count if status else None,
        "last_termination": {
            "reason": last.reason, "exit_code": last.exit_code,
            "finished_at": last.finished_at.isoformat() if last.finished_at else None,
        } if last else None,
        "line_count": len(lines),
        "truncated": len(text.encode("utf-8")) >= MAX_LOG_BYTES,
        "masked_secrets": masked,
        "log": text,
    }


def _notebook(custom: Any, namespace: str, name: str) -> Dict[str, Any]:
    return custom.get_namespaced_custom_object(*NOTEBOOK_API[:2], namespace, NOTEBOOK_API[2], name)


def _impact(core: Any, namespace: str, name: str) -> Dict[str, Any]:
    pods = core.list_namespaced_pod(namespace, label_selector=f"{NOTEBOOK_LABEL}={name}").items or []
    now = _now()
    return {
        "pods": [
            {
                "pod": p.metadata.name,
                "phase": p.status.phase if p.status else None,
                "node": p.spec.node_name,
                "gpus": pod_gpus(p),
                "running_hours": _hours_since(_started_at(p), now),
            }
            for p in pods
        ],
        "gpus_released": sum(pod_gpus(p) for p in pods if _owner_kind(p) == "StatefulSet"),
    }


def notebook_stop(
    custom: Any,
    core: Any,
    namespace: str,
    notebook_name: str,
    plan: bool = True,
    confirm_stop: bool = False,
    stop_reason: str = "",
) -> Dict[str, Any]:
    """Plan or apply the Kubeflow stop annotation; the Notebook and its PVCs are kept."""
    try:
        _check_name(namespace, "namespace")
        _check_name(notebook_name, "Notebook 名稱", _DNS_SUBDOMAIN, 253)
    except ValueError as exc:
        return _fail(str(exc))
    target = f"{namespace}/{notebook_name}"
    try:
        notebook = _notebook(custom, namespace, notebook_name)
    except ApiException as exc:
        return _api_error(exc, f"讀取 Notebook {target}")
    annotations = (notebook.get("metadata") or {}).get("annotations") or {}
    if STOP_ANNOTATION in annotations:
        return {"status": "OK", "target": target, "result": "already_stopped",
                "stopped_at": annotations[STOP_ANNOTATION]}
    try:
        impact = _impact(core, namespace, notebook_name)
    except ApiException as exc:
        return _api_error(exc, f"列出 {target} 的 Pod")
    effects = [
        "Notebook 的 Pod 會被刪除，正在跑的程式和沒存檔的內容會遺失。",
        "Notebook 設定和 workspace PVC 會保留；使用者可以在 Kubeflow 介面按「啟動」恢復。",
    ]
    if impact["gpus_released"]:
        effects.append(f"會釋放 {impact['gpus_released']} 張 GPU。")
    reason = " ".join(str(stop_reason or "").split())[:MAX_REASON]
    if plan:
        return {
            "status": "PLAN",
            "target": target,
            "impact": impact,
            "effects": effects,
            "requires": "先通知使用者；確認後以 plan=false、confirm_stop=true，並填寫 stop_reason（至少 4 個字）執行。",
            "risk": "L2",
        }
    if not confirm_stop or len(reason) < MIN_REASON:
        return _fail("停止 Notebook 需要 confirm_stop=true 與 stop_reason（至少 4 個字）", target=target)
    patch = {"metadata": {"annotations": {
        STOP_ANNOTATION: _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        STOP_REASON_ANNOTATION: reason,
        STOP_BY_ANNOTATION: "true",
    }}}
    try:
        custom.patch_namespaced_custom_object(*NOTEBOOK_API[:2], namespace, NOTEBOOK_API[2], notebook_name, patch)
    except ApiException as exc:
        return _api_error(exc, f"修改 Notebook {target}")
    return {
        "status": "OK",
        "target": target,
        "result": "stop_requested",
        "impact": impact,
        "verify": "Pod 通常一分鐘內結束；用 observe.gpu_usage 或 observe.notebook_diagnose 確認。",
    }


def notebook_start(
    custom: Any,
    namespace: str,
    notebook_name: str,
    plan: bool = True,
    confirm_start: bool = False,
) -> Dict[str, Any]:
    """Plan or remove the stop annotation so the controller starts the notebook again."""
    try:
        _check_name(namespace, "namespace")
        _check_name(notebook_name, "Notebook 名稱", _DNS_SUBDOMAIN, 253)
    except ValueError as exc:
        return _fail(str(exc))
    target = f"{namespace}/{notebook_name}"
    try:
        notebook = _notebook(custom, namespace, notebook_name)
    except ApiException as exc:
        return _api_error(exc, f"讀取 Notebook {target}")
    annotations = (notebook.get("metadata") or {}).get("annotations") or {}
    if STOP_ANNOTATION not in annotations:
        return {"status": "OK", "target": target, "result": "already_running"}
    if plan:
        return {
            "status": "PLAN",
            "target": target,
            "stopped_at": annotations[STOP_ANNOTATION],
            "stop_reason": annotations.get(STOP_REASON_ANNOTATION),
            "effects": ["Notebook 會重新建立 Pod；需要 GPU 時要等有空的 GPU 才排得上。"],
            "requires": "確認後以 plan=false、confirm_start=true 執行。",
            "risk": "L1",
        }
    if not confirm_start:
        return _fail("啟動 Notebook 需要 confirm_start=true", target=target)
    patch = {"metadata": {"annotations": {
        STOP_ANNOTATION: None, STOP_REASON_ANNOTATION: None, STOP_BY_ANNOTATION: None,
    }}}
    try:
        custom.patch_namespaced_custom_object(*NOTEBOOK_API[:2], namespace, NOTEBOOK_API[2], notebook_name, patch)
    except ApiException as exc:
        return _api_error(exc, f"修改 Notebook {target}")
    return {"status": "OK", "target": target, "result": "start_requested"}
