from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kubernetes import client
from kubernetes.client import ApiException
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils import parse_quantity
from urllib3.exceptions import HTTPError

from kubeflow_mcp.maintenance_workloads import STOP, Controllers, capacity_blockers, fingerprint


MAINTENANCE_KEY = "kubeflow-mcp/maintenance"
SERVICES = {"kubelet", "containerd", "docker", "nvidia-persistenced"}
SYSTEM_NAMESPACES = {"kube-system", "gpu-operator"}
CHECKPOINT_REMINDER = (
    "Drain terminates and recreates Pods; it does not migrate running processes. "
    "Notify affected users and save checkpoints to persistent shared storage. "
    "Verify that training can resume from the saved checkpoint before maintenance."
)
_MUTATION_LOCK = threading.Lock()
_REQUEST_TIMEOUT = (5, 20)
# Maintenance-record writes retried on 409 Conflict (about 5 s of backoff in total).
_STATE_ATTEMPTS = 5
# History signals: evidence about recent behaviour that never changes `result`, because
# reboot/resume verification waits for result == "healthy" and Node events linger ~1h.
FLAPPING_MIN_NOT_READY = 2
RECENT_RECOVERY = timedelta(minutes=30)
STUCK_POD_AGE = timedelta(minutes=5)
STUCK_POD_MIN = 2
# Keep MCP output readable; totals and per-namespace counts carry the rest.
POD_LIST_LIMIT = 20
STARTING_REASONS = {
    "ContainerCreating",
    "PodInitializing",
    "CreateContainerError",
    "CreateContainerConfigError",
    "RunContainerError",
}
EVENT_WINDOW_NOTE = (
    "count 是同一筆事件從 first_time 起的累計次數；持續發生的事件會一直被更新而不過期，"
    "停止發生約 1 小時後才會消失"
)


class KubernetesQueryError(ApiException):
    """A failed API read, labelled with what was read ("pods", "node", ...), so a refused Pod
    list can be told apart from other failures. Subclass of ApiException: existing handlers
    keep working."""

    def __init__(self, query: str, exc: ApiException):
        super().__init__(status=exc.status, reason=exc.reason)
        self.query = query


def _api_error(exc: ApiException) -> Dict[str, Any]:
    return {
        "query": getattr(exc, "query", None),
        "api_status": exc.status,
        "api_reason": exc.reason,
    }


def _query_failure(name: str, exc: ApiException) -> Dict[str, Any]:
    """Preflight could not read what it needs: the state is unknown, nothing may change."""
    error = _api_error(exc)
    return {
        "status": "FAIL",
        "target": name,
        "reason": "preflight_query_failed",
        "failed_step": "precheck",
        "error": error,
        "eligible": False,
        # None, not []: an empty list would read as "no user work on this Node".
        "affected_work": None,
        "workloads_known": error["query"] != "pods",
        "blockers": [
            {
                "reason": "workloads_unknown" if error["query"] == "pods" else "kubernetes_query_failed",
                **error,
            }
        ],
        "actions": [],
        "fallback_used": False,
    }


def _internal_ip(node: client.V1Node) -> Optional[str]:
    return next(
        (a.address for a in (node.status.addresses or []) if a.type == "InternalIP"), None
    )


def _inventory(node_name: str) -> Optional[Dict[str, Any]]:
    path = os.getenv("KUBEFLOW_MCP_NODE_CONFIG")
    if not path:
        return None
    with open(path, encoding="utf-8") as stream:
        inventory = json.load(stream)
    entry = inventory.get(node_name)
    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise ValueError("Node inventory entry must be an object")
    for key, pattern in (
        ("host", r"[A-Za-z0-9][A-Za-z0-9.:-]*"),
        ("user", r"[A-Za-z_][A-Za-z0-9_-]*"),
    ):
        if not isinstance(entry.get(key), str) or not re.fullmatch(pattern, entry[key]):
            raise ValueError(f"Invalid inventory {key}")
    for key, default in (("services", ["kubelet", "containerd"]), ("auto_restart_services", [])):
        values = entry.get(key, default)
        if not isinstance(values, list) or any(value not in SERVICES for value in values):
            raise ValueError(f"{key} must contain only supported services")
        entry[key] = values
    if not set(entry["auto_restart_services"]).issubset(entry["services"]):
        raise ValueError("Auto-restart services must also be monitored")
    expected = entry.get("gpu_expected")
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ValueError("gpu_expected must be a nonnegative integer")
    if "kubelet" not in entry["services"] or not {"docker", "containerd"}.intersection(entry["services"]):
        raise ValueError("Node inventory must monitor kubelet and its container runtime")
    return entry


def _ssh(entry: Dict[str, Any], command: List[str]) -> Dict[str, Any]:
    # SSH invokes a remote shell even with shell=False; quote each fixed argument.
    args = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ConnectionAttempts=1",
        f"{entry['user']}@{entry['host']}",
        shlex.join(command),
    ]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
        return {"returncode": result.returncode, "output": result.stdout.strip()[:4000]}
    except (OSError, subprocess.TimeoutExpired):
        return {"returncode": 255, "output": "", "error": "ssh_unavailable_or_timeout"}


def _host_checks(entry: Optional[Dict[str, Any]], expected: int) -> Dict[str, Any]:
    if entry is None:
        return {"status": "unavailable", "reason": "node_not_in_inventory"}
    target = f"{entry.get('user')}@{entry.get('host')}"
    note = entry.get("_observe", lambda _: None)
    note("透過 SSH 讀取 Boot ID")
    boot = _ssh(entry, ["cat", "/proc/sys/kernel/random/boot_id"])
    services = {}
    for service in entry["services"]:
        note(f"透過 SSH 檢查 {service} 服務")
        result = _ssh(entry, ["systemctl", "is-active", service])
        services[service] = {
            **result,
            "active": result["returncode"] == 0 and result["output"] == "active",
        }
    gpu = {"status": "not_expected", "count": 0}
    if expected > 0:
        note(f"檢查 nvidia-smi，預期 {expected} 張 GPU")
        result = _ssh(entry, ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"])
        devices = [
            line.strip()
            for line in result["output"].splitlines()
            if line.strip().startswith("GPU-")
        ]
        gpu = {
            "status": "healthy"
            if result["returncode"] == 0 and len(devices) == expected
            else "unhealthy",
            "count": len(devices),
            "expected": expected,
            "returncode": result["returncode"],
        }
    boot_id = boot["output"] if boot["returncode"] == 0 else None
    try:
        uuid.UUID(boot_id or "")
    except ValueError:
        boot_id = None
    failure = None
    if not boot_id:
        failure = boot.get("error") or (
            f"boot_id_unreadable:returncode={boot['returncode']}"
            if boot["returncode"] != 0
            else "boot_id_not_a_uuid"
        )
    return {
        "status": "OK" if boot_id else "unavailable",
        "ssh_target": target,
        **({"reason": failure} if failure else {}),
        "boot_id": boot_id,
        "services": services,
        "gpu": gpu,
    }


def _owner(pod: client.V1Pod) -> Optional[client.V1OwnerReference]:
    return next((item for item in (pod.metadata.owner_references or []) if item.controller), None)


def _ignored(pod: client.V1Pod) -> bool:
    owner = _owner(pod)
    return bool(
        (owner and owner.kind == "DaemonSet")
        or (pod.metadata.annotations or {}).get("kubernetes.io/config.mirror")
    )


def _live(pod: client.V1Pod) -> bool:
    return pod.status.phase not in {"Succeeded", "Failed"}


def _ready(pod: client.V1Pod) -> bool:
    return (
        pod.metadata.deletion_timestamp is None
        and pod.status.phase == "Running"
        and any(
            item.type == "Ready" and item.status == "True" for item in (pod.status.conditions or [])
        )
    )


def _user_work(pod: client.V1Pod) -> bool:
    return _live(pod) and pod.metadata.namespace not in SYSTEM_NAMESPACES


def _device_plugin(pod: client.V1Pod) -> bool:
    owner = _owner(pod)
    labels = pod.metadata.labels or {}
    return bool(
        pod.metadata.namespace in SYSTEM_NAMESPACES
        and owner
        and owner.kind == "DaemonSet"
        and (
            labels.get("app") == "nvidia-device-plugin-daemonset"
            or labels.get("app.kubernetes.io/name") == "nvidia-device-plugin"
        )
    )


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _waiting_reasons(pod: client.V1Pod) -> List[str]:
    statuses = (pod.status.container_statuses or []) + (pod.status.init_container_statuses or [])
    return sorted(
        {
            cs.state.waiting.reason
            for cs in statuses
            if cs.state and cs.state.waiting and cs.state.waiting.reason
        }
    )


def _event_time(event: Any) -> Optional[datetime]:
    return (
        event.last_timestamp
        or event.event_time
        or event.first_timestamp
        or (event.metadata.creation_timestamp if event.metadata else None)
    )


def _ready_history(node: client.V1Node, events: List[Any], now: datetime) -> Dict[str, Any]:
    ready = next((c for c in (node.status.conditions or []) if c.type == "Ready"), None)
    not_ready = [e for e in events if e.reason == "NodeNotReady"]
    occurrences = sum(e.count or 1 for e in not_ready)
    firsts = [e.first_timestamp or _event_time(e) for e in not_ready]
    first = min((t for t in firsts if t), default=None)
    days = (now - first).total_seconds() / 86400 if first else 0
    return {
        "ready_status": ready.status if ready else None,
        "ready_since": _iso(ready.last_transition_time) if ready else None,
        "not_ready_occurrences": occurrences,
        "not_ready_first_time": _iso(first),
        "not_ready_last_time": _iso(_event_time(not_ready[-1])) if not_ready else None,
        # Below one day the average is not meaningful.
        "not_ready_per_day": round(occurrences / days, 1) if days >= 1 else None,
        "not_ready_events": [
            {
                "first_time": _iso(e.first_timestamp),
                "last_time": _iso(_event_time(e)),
                "count": e.count or 1,
            }
            for e in not_ready[-10:]
        ],
        "note": EVENT_WINDOW_NOTE,
    }


def _pod_group(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "total": len(items),
        "by_namespace": dict(Counter(item["namespace"] for item in items).most_common()),
        "items": items[:POD_LIST_LIMIT],
    }


def _stuck_terminating(pods: List[client.V1Pod], now: datetime) -> List[Dict[str, Any]]:
    """Pods whose deletion deadline (deletionTimestamp already includes the grace period)
    passed long ago: the kubelet/runtime is not finishing cleanup on this node."""
    stuck = []
    for pod in pods:
        deadline = pod.metadata.deletion_timestamp
        if deadline is not None and now - deadline >= STUCK_POD_AGE:
            stuck.append(
                {
                    "namespace": pod.metadata.namespace,
                    "name": pod.metadata.name,
                    "phase": pod.status.phase,
                    "terminating_seconds": int((now - deadline).total_seconds()),
                    "waiting_reasons": _waiting_reasons(pod),
                }
            )
    return sorted(stuck, key=lambda item: item["terminating_seconds"], reverse=True)


def _stuck_pods(pods: List[client.V1Pod], now: datetime) -> List[Dict[str, Any]]:
    """Pods already bound to this node that have not started for a while."""
    stuck = []
    for pod in pods:
        created = pod.metadata.creation_timestamp
        # Deleting pods are reported separately by _stuck_terminating.
        if pod.metadata.deletion_timestamp is not None or created is None:
            continue
        reasons = _waiting_reasons(pod)
        starting = pod.status.phase == "Pending" or (
            pod.status.phase == "Running" and set(reasons) & STARTING_REASONS
        )
        if starting and now - created >= STUCK_POD_AGE:
            stuck.append(
                {
                    "namespace": pod.metadata.namespace,
                    "name": pod.metadata.name,
                    "phase": pod.status.phase,
                    "age_seconds": int((now - created).total_seconds()),
                    "waiting_reasons": reasons,
                }
            )
    return stuck


def _history_signals(
    history: Dict[str, Any],
    stuck: List[Dict[str, Any]],
    now: datetime,
    terminating: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    signals = []
    count = history["not_ready_occurrences"]
    if count >= FLAPPING_MIN_NOT_READY:
        rate = history["not_ready_per_day"]
        signals.append(
            {
                "signal": "node_ready_flapping",
                "confidence": 0.7,
                "confidence_basis": "heuristic_rule",
                "detail": f"自 {history['not_ready_first_time']} 起 NodeNotReady {count} 次"
                + (f"（平均每天 {rate} 次）" if rate else "")
                + f"，最近一次 {history['not_ready_last_time']}，目前 Ready={history['ready_status']}；"
                "單次 Ready 不代表節點已穩定，NotReady 的原因看 Ready condition 的 message",
            }
        )
    elif count and history["ready_status"] == "True" and history["ready_since"]:
        if now - datetime.fromisoformat(history["ready_since"]) <= RECENT_RECOVERY:
            signals.append(
                {
                    "signal": "recently_recovered_from_not_ready",
                    "confidence": 0.6,
                    "confidence_basis": "heuristic_rule",
                    "detail": f"Node 在 {history['ready_since']} 才恢復 Ready，之前曾 NotReady",
                }
            )
    if len(stuck) >= STUCK_POD_MIN:
        signals.append(
            {
                "signal": "pods_stuck_starting_on_node",
                "confidence": 0.6,
                "confidence_basis": "heuristic_rule",
                "detail": f"{len(stuck)} 個 Pod 已排到這台 Node，超過 5 分鐘仍未啟動；"
                "可能是 container runtime 異常的症狀，也可能是各自的 image／設定問題，"
                "用這些 Pod 的 events（FailedCreatePodSandBox、context deadline exceeded 等）區分",
            }
        )
    terminating = terminating or []
    if len(terminating) >= STUCK_POD_MIN:
        top = Counter(item["namespace"] for item in terminating).most_common(3)
        longest = terminating[0]["terminating_seconds"]
        signals.append(
            {
                "signal": "pods_stuck_terminating_on_node",
                "confidence": 0.75,
                "confidence_basis": "heuristic_rule",
                "detail": f"{len(terminating)} 個 Pod 刪除期限已過 5 分鐘以上仍未結束"
                f"（最久 {longest // 86400} 天 {longest % 86400 // 3600} 小時；"
                + "、".join(f"{ns} {n} 個" for ns, n in top)
                + "）；kubelet／container runtime 無法完成清理的典型症狀。"
                "若同一 namespace 不斷出現新 Pod，也要查是誰持續建立它們",
            }
        )
    return signals


def _istio_injected_volumes(pod: client.V1Pod) -> set:
    """Volumes the Istio injector added, as it records them in sidecar.istio.io/status.
    They hold only the proxy's runtime state (sockets, certs, bootstrap) and are rebuilt
    when the Pod starts; going by this record, not by volume name."""
    raw = (pod.metadata.annotations or {}).get("sidecar.istio.io/status")
    try:
        names = json.loads(raw).get("volumes") if raw else None
    except (ValueError, AttributeError):
        return set()
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()


def _local_volumes(pod: client.V1Pod) -> List[str]:
    """Volumes whose data a reboot would lose. Drain leaves DaemonSet and static Pods on the
    Node, so their disk emptyDir and hostPath survive; only memory-backed emptyDir is lost.
    emptyDirs the Istio injector added hold no user data and are not counted."""
    stays = _ignored(pod)
    injected = _istio_injected_volumes(pod)
    return [
        volume.name
        for volume in pod.spec.volumes or []
        if not (volume.empty_dir is not None and volume.name in injected)
        and (
            (volume.empty_dir is not None and volume.empty_dir.medium == "Memory")
            or (
                not stays
                and (
                    volume.empty_dir is not None
                    or volume.host_path is not None
                    or volume.ephemeral is not None
                )
            )
        )
    ]


def _local_data_acknowledgeable(pod: client.V1Pod) -> bool:
    """Whether an operator may accept losing this Pod's node-local data: only scratch space
    that dies with the Pod (emptyDir, generic ephemeral). hostPath data stays behind on the
    host where a rescheduled Pod cannot reach it, so it is never waved through."""
    local = set(_local_volumes(pod))
    return all(
        volume.host_path is None for volume in pod.spec.volumes or [] if volume.name in local
    )


def _pod_summary(pod: client.V1Pod) -> Dict[str, Any]:
    owner = _owner(pod)
    return {
        "namespace": pod.metadata.namespace,
        "name": pod.metadata.name,
        "uid": pod.metadata.uid,
        "phase": pod.status.phase,
        "ready": _ready(pod),
        "waiting_reasons": _waiting_reasons(pod),
        "owner": {"kind": owner.kind, "name": owner.name, "uid": owner.uid} if owner else None,
        "drain_exempt": _ignored(pod),
        "user_work": _user_work(pod),
    }


# The kernel reserves a slightly different amount of memory on every boot (gpu-worker-1 came back
# 8 KiB smaller on 2026-12-21). A lost DIMM is far more than 1%.
_MEMORY_TOLERANCE = Decimal("0.01")


def _node_healthy(node: client.V1Node) -> bool:
    conditions = {item.type: item.status for item in (node.status.conditions or [])}
    return (
        conditions.get("Ready") == "True"
        and not any(
            conditions.get(key) != "False"
            for key in ("MemoryPressure", "DiskPressure", "PIDPressure")
            if key in conditions
        )
        and conditions.get("NetworkUnavailable", "False") == "False"
    )


def _node_boot_id(node: client.V1Node) -> Optional[str]:
    return getattr(node.status.node_info, "boot_id", None)


def _selects(selector: Any, labels: Dict[str, str]) -> bool:
    """Kubernetes label-selector semantics; an empty selector selects every Pod."""
    if selector is None:
        return False
    for key, value in (selector.match_labels or {}).items():
        if labels.get(key) != value:
            return False
    for req in selector.match_expressions or []:
        values = req.values or []
        if req.operator == "In" and labels.get(req.key) not in values:
            return False
        if req.operator == "NotIn" and req.key in labels and labels[req.key] in values:
            return False
        if req.operator == "Exists" and req.key not in labels:
            return False
        if req.operator == "DoesNotExist" and req.key in labels:
            return False
    return True


def _policy_api(core: Any) -> Any:
    return client.PolicyV1Api(core.api_client)


def _expression_matches(req: Any, labels: Dict[str, str]) -> bool:
    values, have = req.values or [], req.key in labels
    if req.operator in ("Gt", "Lt"):
        try:
            found, limit = int(labels[req.key]), int(values[0])
        except (KeyError, ValueError, IndexError):
            return False
        return found > limit if req.operator == "Gt" else found < limit
    return {
        "In": have and labels[req.key] in values,
        "NotIn": not have or labels[req.key] not in values,
        "Exists": have,
        "DoesNotExist": not have,
    }.get(req.operator, False)


def _placement_allows(pod: client.V1Pod, node: client.V1Node) -> bool:
    """nodeSelector, required node affinity and taints; not free capacity."""
    labels = node.metadata.labels or {}
    if any(labels.get(k) != v for k, v in (pod.spec.node_selector or {}).items()):
        return False
    affinity = pod.spec.affinity and pod.spec.affinity.node_affinity
    required = affinity and affinity.required_during_scheduling_ignored_during_execution
    if required:
        name = {"metadata.name": node.metadata.name}
        if not any(
            (term.match_expressions or term.match_fields)
            and all(_expression_matches(e, labels) for e in term.match_expressions or [])
            and all(_expression_matches(e, name) for e in term.match_fields or [])
            for term in required.node_selector_terms or []
        ):
            return False
    for taint in node.spec.taints or []:
        if taint.effect not in ("NoSchedule", "NoExecute"):
            continue
        if not any(
            (not tol.effect or tol.effect == taint.effect)
            and (
                (tol.operator == "Exists" and (not tol.key or tol.key == taint.key))
                or (
                    tol.operator in (None, "", "Equal")
                    and tol.key == taint.key
                    and (tol.value or "") == (taint.value or "")
                )
            )
            for tol in pod.spec.tolerations or []
        ):
            return False
    return True


def _special_resources(pod: client.V1Pod) -> Dict[str, Any]:
    """Extended resources (GPUs and other devices) the Pod needs to run."""
    def wanted(containers: Any) -> List[Dict[str, Any]]:
        return [
            {
                k: parse_quantity(v)
                for k, v in {**(c.resources.limits or {}), **(c.resources.requests or {})}.items()
                if "/" in k
            }
            for c in containers or []
            if c.resources
        ]

    need: Dict[str, Any] = {}
    for item in wanted(pod.spec.containers):
        for key, value in item.items():
            need[key] = need.get(key, 0) + value
    for item in wanted(pod.spec.init_containers):
        for key, value in item.items():
            need[key] = max(need.get(key, 0), value)
    return {k: v for k, v in need.items() if v > 0}


def _cannot_move(pod: client.V1Pod, others: List[client.V1Node]) -> Optional[Dict[str, Any]]:
    """Why no other Node could run a replacement; None when one could (capacity not checked)."""
    owner = _owner(pod)
    if owner and owner.kind == "VirtualMachineInstance":
        # A restarted VM gets a new VMI, so its replacement is never recognised.
        return {"reason": "virtual_machine_running"}
    need = _special_resources(pod)
    fits = [
        n
        for n in others
        if all(parse_quantity((n.status.allocatable or {}).get(k, "0")) >= v for k, v in need.items())
    ]
    if need and not fits:
        return {
            "reason": "no_node_with_required_device",
            "detail": ", ".join(f"{k} {v}" for k, v in sorted(need.items())),
        }
    if not any(_placement_allows(pod, n) for n in fits):
        return {"reason": "no_node_matches_placement"}
    return None


class NodeOperations:
    def __init__(self, core: client.CoreV1Api, allow_notebook_stop=False, allow_vm_stop=False):
        self.core = core
        self.allow_notebook_stop = allow_notebook_stop
        self.allow_vm_stop = allow_vm_stop
        self.note = lambda *args, **kwargs: None

    def _controllers(self, name):
        api = getattr(self.core, "controller_api", None)
        if api is None:
            api = client.CustomObjectsApi(self.core.api_client)
        return Controllers(api, self.allow_notebook_stop,
                           self.allow_vm_stop and (_inventory(name) or {}).get("allow_vm_stop") is True)

    @staticmethod
    def _read(query: str, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return call(*args, _request_timeout=_REQUEST_TIMEOUT, **kwargs)
        except KubernetesQueryError:
            raise
        except ApiException as exc:
            raise KubernetesQueryError(query, exc) from exc

    def _node(self, name: str) -> client.V1Node:
        return self._read("node", self.core.read_node, name)

    def _pods(self, name: str) -> List[client.V1Pod]:
        return self._read(
            "pods", self.core.list_pod_for_all_namespaces, field_selector=f"spec.nodeName={name}"
        ).items

    def _move_blockers(
        self, moving: List[client.V1Pod], others: List[client.V1Node], stopping=()
    ) -> List[Dict[str, Any]]:
        """Pods that would leave the drain stuck half-way: refused by a PDB, or with nowhere
        to go. Unreadable PDBs block too."""
        if not moving and not stopping:
            return []
        blockers: List[Dict[str, Any]] = []
        try:
            pdbs = self._read(
                "poddisruptionbudgets", _policy_api(self.core).list_pod_disruption_budget_for_all_namespaces
            ).items
        except ApiException as exc:
            pdbs = []
            blockers.append({"reason": "disruption_budgets_unknown", **_api_error(exc)})
        stop_uids = {p.metadata.uid for p in stopping}
        for pod in [*moving, *stopping]:
            target = f"{pod.metadata.namespace}/{pod.metadata.name}"
            # The Eviction API does not check PDBs for Pending Pods.
            matching = [] if pod.status.phase == "Pending" and pod.metadata.uid not in stop_uids else [
                p
                for p in pdbs
                if p.metadata.namespace == pod.metadata.namespace
                and _selects(p.spec.selector, pod.metadata.labels or {})
            ]
            if pod.metadata.uid in stop_uids:
                if matching:
                    blockers.append({"target": target, "reason": "protected_controller_stop",
                                     "detail": f"PDB {matching[0].metadata.name}"})
                continue
            if len(matching) > 1:  # the Eviction API refuses these outright
                blockers.append({"target": target, "reason": "multiple_disruption_budgets"})
            elif matching and not (matching[0].status and matching[0].status.disruptions_allowed):
                blockers.append(
                    {
                        "target": target,
                        "reason": "disruption_budget_blocks_eviction",
                        "detail": f"PDB {matching[0].metadata.name}",
                    }
                )
            problem = _cannot_move(pod, others) if _owner(pod) else None  # unmanaged_pod covers it
            if problem:
                blockers.append({"target": target, **problem})
        return blockers

    def diagnose(self, name: str) -> Dict[str, Any]:
        node = self._node(name)
        pods = self._pods(name)
        entry = _inventory(name)
        capacity = node.status.capacity or {}
        allocatable = node.status.allocatable or {}
        expected = (
            entry.get("gpu_expected", int(capacity.get("nvidia.com/gpu", "0")))
            if entry
            else int(capacity.get("nvidia.com/gpu", "0"))
        )
        host = _host_checks(dict(entry, _observe=self.note) if entry else entry, expected)
        causes = []
        if not _node_healthy(node):
            causes.append({"cause": "node_conditions_unhealthy", "confidence": 1.0})
        if host.get("gpu", {}).get("status") == "unhealthy":
            causes.append({"cause": "host_gpu_probe_failed_or_count_mismatch", "confidence": 0.8})
        if expected and int(allocatable.get("nvidia.com/gpu", "0")) < expected:
            causes.append({"cause": "gpu_resource_not_fully_registered", "confidence": 0.8})
        for service, result in host.get("services", {}).items():
            if not result["active"]:
                causes.append(
                    {"cause": f"service_inactive_or_probe_failed:{service}", "confidence": 0.8}
                )
        for pod in pods:
            if _device_plugin(pod) and not _ready(pod):
                causes.append(
                    {
                        "cause": "gpu_device_plugin_not_ready",
                        "confidence": 1.0,
                        "target": f"{pod.metadata.namespace}/{pod.metadata.name}",
                    }
                )
        events = self._read(
            "events",
            self.core.list_event_for_all_namespaces,
            field_selector=f"involvedObject.kind=Node,involvedObject.name={name}",
        ).items
        events = sorted(events, key=lambda e: _event_time(e) or datetime.min.replace(tzinfo=timezone.utc))
        now = datetime.now(timezone.utc)
        history = _ready_history(node, events, now)
        stuck = _stuck_pods(pods, now)
        terminating = _stuck_terminating(pods, now)
        findings = {
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": c.message,
                    "last_transition_time": _iso(c.last_transition_time),
                    "last_heartbeat_time": _iso(c.last_heartbeat_time),
                }
                for c in (node.status.conditions or [])
            ],
            "unschedulable": bool(node.spec.unschedulable),
            "gpu": {
                "expected": expected,
                "capacity": capacity.get("nvidia.com/gpu"),
                "allocatable": allocatable.get("nvidia.com/gpu"),
            },
            "host": host,
            "pods": [_pod_summary(p) for p in pods],
            "events": [
                {
                    "type": e.type,
                    "reason": e.reason,
                    "message": e.message,
                    "count": e.count,
                    "first_time": _iso(e.first_timestamp),
                    "last_time": _iso(_event_time(e)),
                }
                for e in events[-30:]
            ],
            "ready_history": history,
            "pods_not_starting": _pod_group(stuck),
            "pods_stuck_terminating": _pod_group(terminating),
            "maintenance": (node.metadata.annotations or {}).get(MAINTENANCE_KEY),
        }
        return {
            "status": "OK",
            "target": name,
            "findings": findings,
            "suspected_causes": causes,
            # Recent-behaviour evidence; deliberately not part of `result` (see constants).
            "history_signals": _history_signals(history, stuck, now, terminating),
            "result": "unhealthy"
            if causes
            else ("healthy" if host["status"] == "OK" else "incomplete"),
            "checkpoint_reminder": CHECKPOINT_REMINDER,
            "fallback_used": False,
        }

    def preflight(
        self, name: str, acknowledged_local_data_uids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Read-only. A failed API read returns status FAIL with the query and HTTP status;
        the work on the Node is then unknown and reboot stops before any change."""
        try:
            return self._preflight(name, acknowledged_local_data_uids)
        except ApiException as exc:
            return _query_failure(name, exc)
        except HTTPError:
            return _query_failure(name, ApiException(status=503, reason="API unreachable"))

    def _preflight(
        self, name: str, acknowledged_local_data_uids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """acknowledged_local_data_uids: Pods whose scratch data the operator accepted losing
        for this run; their local-data blocker is dropped (hostPath never is)."""
        acknowledged_uids = set(acknowledged_local_data_uids or [])
        acknowledged: List[Dict[str, Any]] = []
        self.note("核對 Node、SSH、Boot ID 與主機服務")
        report = self.diagnose(name)
        node = self._node(name)
        self.note("辨識 Pod、上層控制器、PDB 與儲存", ip=_internal_ip(node))
        pods = self._pods(name)
        blockers = []
        labels = node.metadata.labels or {}
        if any(
            key in labels
            for key in ("node-role.kubernetes.io/control-plane", "node-role.kubernetes.io/master")
        ):
            blockers.append({"reason": "control_plane_maintenance_not_supported"})
        host = report["findings"]["host"]
        ssh = {"ssh_target": host.get("ssh_target"), "node_ip": _internal_ip(node)}
        if host["status"] != "OK":
            blockers.append(
                {"reason": "host_checks_unavailable", "detail": host.get("reason"), **ssh}
            )
        elif host["boot_id"] != _node_boot_id(node):
            blockers.append({"reason": "ssh_host_does_not_match_node_boot_id", **ssh})
        if host.get("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text().strip():
            blockers.append({"reason": "cannot_reboot_mcp_host"})
        if (node.metadata.annotations or {}).get(MAINTENANCE_KEY):
            blockers.append(
                {"reason": "maintenance_in_progress", "recovery_tool": "repair.node_resume"}
            )
        others = [
            n
            for n in self._read("nodes", self.core.list_node).items
            if n.metadata.name != name and not n.spec.unschedulable and _node_healthy(n)
        ]
        candidates = [n.metadata.name for n in others]
        self.controllers = self._controllers(name)
        rows = {p.metadata.uid: self.controllers.resolve(p, _pod_summary(p)) for p in pods if _live(p)}
        for r in rows.values():
            if r.get("issue"):
                issue = {"target": f"{r['namespace']}/{r['name']}", "reason": r["issue"]}
                if r.get("detail"):
                    issue["detail"] = r["detail"]
                blockers.append(issue)
        moving = [p for p in pods if _live(p) and rows[p.metadata.uid]["action"] == "evict"]
        stopping = [p for p in pods if _live(p) and rows[p.metadata.uid]["action"] in STOP]
        for pod in stopping:
            if not self._only_replica(rows[pod.metadata.uid]):
                blockers.append({"reason": "controller_review_required",
                                 "target": f"{pod.metadata.namespace}/{pod.metadata.name}",
                                 "detail": "另有相同控制器的 Pod，請核對副本與遷移狀態"})
        if moving and not candidates:
            blockers.append({"reason": "no_other_ready_schedulable_node"})
        blockers.extend(self._move_blockers(moving, others, stopping))
        if moving and not blockers:
            resident = self._read("pods", self.core.list_pod_for_all_namespaces).items
            blockers.extend(capacity_blockers(moving, others, resident, _placement_allows))
        for pod in pods:
            if not _live(pod) or (_ignored(pod) and not _user_work(pod)):
                continue
            target = f"{pod.metadata.namespace}/{pod.metadata.name}"
            if not _owner(pod) and not _ignored(pod):
                blockers.append({"target": target, "reason": "unmanaged_pod"})
            stays = _ignored(pod)
            local = _local_volumes(pod)
            if local:
                entry = {
                    "target": target,
                    "reason": "node_local_or_ephemeral_data",
                    "volumes": local,
                    "uid": pod.metadata.uid,
                    "acknowledgeable": _local_data_acknowledgeable(pod),
                }
                if entry["acknowledgeable"] and pod.metadata.uid in acknowledged_uids:
                    acknowledged.append(entry)
                else:
                    blockers.append(entry)
            if stays:
                continue
            if rows[pod.metadata.uid]["action"] in STOP:
                if pod.metadata.deletion_timestamp or not _ready(pod):
                    blockers.append({"target": target, "reason": "controller_review_required",
                                     "detail": "Pod 狀態不穩定，請等 Ready 後重新檢查"})
                if rows[pod.metadata.uid]["action"] == "stop_vm" and not rows[pod.metadata.uid]["claims"]:
                    blockers.append({"target": target, "reason": "controller_review_required",
                                     "detail": "launcher 未掛載 PVC，無法確認磁碟"})
            claim_reasons = []
            for volume in pod.spec.volumes or []:
                if volume.persistent_volume_claim is not None:
                    claim = self._read(
                        "persistentvolumeclaims",
                        self.core.read_namespaced_persistent_volume_claim,
                        volume.persistent_volume_claim.claim_name,
                        pod.metadata.namespace,
                    )
                    if not claim.spec.volume_name:
                        claim_reasons.append("pvc_not_bound")
                        continue
                    pv = self._read(
                        "persistentvolumes", self.core.read_persistent_volume, claim.spec.volume_name
                    )
                    if (
                        pv.spec.local is not None
                        or pv.spec.host_path is not None
                        or pv.spec.node_affinity is not None
                    ):
                        claim_reasons.append("node_bound_persistent_volume")
            blockers.extend(
                {"target": target, "reason": reason} for reason in dict.fromkeys(claim_reasons)
            )
        for row in rows.values():
            target = f"{row['namespace']}/{row['name']}"
            row["blocks"] = [b["reason"] for b in blockers if b.get("target") == target]
            row["recreates"] = bool(row["owner"] and row["action"] not in STOP | {"manual"})
            row["evictable"] = row["action"] == "evict" and not row["blocks"] and not blockers
            row["migration"] = "replacement_required" if row["evictable"] else "not_planned"
        resources = ("cpu", "memory", "nvidia.com/gpu")
        summary = {"ip": _internal_ip(node), "unschedulable": bool(node.spec.unschedulable),
                   "ready": next((c.status for c in node.status.conditions or [] if c.type == "Ready"), "Unknown"),
                   "capacity": {k: (node.status.capacity or {}).get(k) for k in resources},
                   "allocatable": {k: (node.status.allocatable or {}).get(k) for k in resources}}
        review = fingerprint([node.metadata.uid, host.get("boot_id"), summary,
                              sorted((uid, r["chain"], r["action"], r.get("spec_hash"), r["claims"])
                                     for uid, r in rows.items())])
        report.update(
            {
                "node_info": summary,
                "node_uid": node.metadata.uid,
                "review_id": review,
                "inventory": list(rows.values()),
                "blockers": blockers,
                "acknowledged_local_data": acknowledged,
                "eligible": not blockers,
                "workloads_known": True,
                "affected_work": [r for r in rows.values() if r["user_work"]],
                "reviewed_pod_uids": [p.metadata.uid for p in pods],
                "candidate_nodes": candidates,
                "capacity_note": "Candidates do not guarantee capacity or placement. "
                "Replacement Pods must become Ready before reboot; PDB is enforced by eviction.",
            }
        )
        return report

    def auto_repair(self, name: str, plan: bool, timeout: int) -> Dict[str, Any]:
        before = self.diagnose(name)
        entry = _inventory(name)
        actions = []
        blocked = []
        host = before["findings"]["host"]
        if before["findings"]["maintenance"]:
            return {"status": "FAIL", "target": name, "reason": "maintenance_in_progress"}
        node = self._node(name)
        identity_ok = host.get("boot_id") == _node_boot_id(node) and host.get("boot_id") is not None
        has_users = any(p["user_work"] for p in before["findings"]["pods"])
        if entry and identity_ok:
            for service in entry["auto_restart_services"]:
                state = host["services"][service]
                if (
                    state["active"]
                    or state["returncode"] != 3
                    or state["output"] not in {"inactive", "failed"}
                ):
                    continue
                if service in {"kubelet", "containerd", "docker"} and has_users:
                    blocked.append(
                        {
                            "action": "restart_service",
                            "service": service,
                            "reason": "active_user_work",
                        }
                    )
                else:
                    actions.append({"action": "restart_service", "service": service})
        for pod in self._pods(name):
            if (
                _device_plugin(pod)
                and not _ready(pod)
                and pod.status.phase in {"Running", "Failed"}
                and pod.metadata.deletion_timestamp is None
            ):
                actions.append(
                    {
                        "action": "evict_device_plugin",
                        "namespace": pod.metadata.namespace,
                        "pod": pod.metadata.name,
                        "uid": pod.metadata.uid,
                    }
                )
        result = {
            "status": "PLAN" if plan else "OK",
            "target": name,
            "findings": before["findings"],
            "suspected_causes": before["suspected_causes"],
            "actions": actions,
            "blocked_actions": blocked,
            "risk": "L0",
            "fallback_used": False,
            "result": "planned",
        }
        if plan:
            return result
        for action in actions:
            try:
                if action["action"] == "restart_service":
                    if action["service"] in {"kubelet", "containerd", "docker"} and any(
                        _user_work(p) for p in self._pods(name)
                    ):
                        action["result"] = {"status": "skipped", "reason": "active_user_work"}
                        continue
                    action["result"] = _ssh(
                        entry, ["sudo", "-n", "systemctl", "restart", action["service"]]
                    )
                else:
                    self._evict(action["namespace"], action["pod"], action["uid"])
                    action["result"] = {"status": "eviction_requested"}
            except ApiException as exc:
                action["result"] = {
                    "status": "FAIL",
                    "api_status": exc.status,
                    "reason": exc.reason,
                }
        deadline = time.monotonic() + timeout
        while True:
            after = self.diagnose(name)
            if after["result"] == "healthy" or not actions or time.monotonic() >= deadline:
                break
            time.sleep(2)
        result.update(
            {
                "status": "OK" if after["result"] == "healthy" else "FAIL",
                "result": after["result"],
                "after": after,
                "next_step": "none"
                if after["result"] == "healthy"
                else "Investigate remaining evidence; reboot only after explicit operator approval.",
            }
        )
        return result

    def _evict(self, namespace: str, name: str, uid: str) -> None:
        self.core.create_namespaced_pod_eviction(
            name,
            namespace,
            client.V1Eviction(
                api_version="policy/v1",
                kind="Eviction",
                metadata=client.V1ObjectMeta(name=name, namespace=namespace),
                delete_options=client.V1DeleteOptions(
                    preconditions=client.V1Preconditions(uid=uid)
                ),
            ),
            _request_timeout=_REQUEST_TIMEOUT,
        )

    def _state(
        self,
        name: str,
        state: Dict[str, Any],
        cordon: Optional[bool] = None,
        acquire: bool = False,
        clear: bool = False,
    ) -> None:
        """Write the maintenance record (and cordon) against the resourceVersion just read, so
        another operation's record is never overwritten. Unrelated writes to the Node (kubelet
        status after a drain, k3s/flannel annotations) also move resourceVersion and return 409;
        that is retried after re-reading and re-checking identity and ownership."""
        for attempt in range(_STATE_ATTEMPTS):
            node = self._node(name)
            if node.metadata.uid != state["node_uid"]:
                raise ValueError("Node identity changed during maintenance")
            if cordon is False or clear:
                if not _node_healthy(node) or self._resource_issues(node, state):
                    raise ValueError("Node health changed before scheduling update")
                if clear and bool(node.spec.unschedulable) == state["restore_schedulable"]:
                    raise ValueError("Scheduling read-back failed")
            current = (node.metadata.annotations or {}).get(MAINTENANCE_KEY)
            if acquire:
                if bool(node.spec.unschedulable) == state["restore_schedulable"]:
                    raise ValueError("Scheduling policy changed during preflight")
                if current:
                    raise ValueError("Maintenance already in progress")
            elif not current or json.loads(current)["operation_id"] != state["operation_id"]:
                raise ValueError("Maintenance ownership changed")
            patch = {
                "metadata": {
                    "resourceVersion": node.metadata.resource_version,
                    "annotations": {MAINTENANCE_KEY: None if clear else json.dumps(state)},
                }
            }
            if cordon is not None:
                patch["spec"] = {"unschedulable": cordon}
            try:
                self.core.patch_node(name, patch, _request_timeout=_REQUEST_TIMEOUT)
                return
            except ApiException as exc:
                # A 409 means nothing was written, so re-reading and retrying is safe.
                if exc.status != 409 or attempt == _STATE_ATTEMPTS - 1:
                    raise
                time.sleep(0.5 * (attempt + 1))

    def _assert_cordoned(self, name, state):
        node = self._node(name)
        current = json.loads((node.metadata.annotations or {}).get(MAINTENANCE_KEY, "{}"))
        if (not node.spec.unschedulable or node.metadata.uid != state["node_uid"]
                or current.get("operation_id") != state["operation_id"]
                or _node_boot_id(node) != state["initial_boot_id"]):
            raise ValueError("Cordon, ownership or Boot ID changed; no reboot")

    def _only_replica(self, row):
        pods = self._read("pods", self.core.list_namespaced_pod, row["namespace"]).items
        siblings = {p.metadata.uid for p in pods if _owner(p) and _owner(p).uid == row["owner"]["uid"]}
        return siblings == {row["uid"]}

    def _stopped(self, row):
        pods = self._read("pods", self.core.list_namespaced_pod, row["namespace"]).items
        return self.controllers.stopped(row, pods)

    def _stop_work(self, name, state, stops, deadline, actions):
        for row in stops:
            root = row["chain"][-1]
            label = f"{root['kind']} {row['namespace']}/{root['name']}"
            self._assert_cordoned(name, state)
            current = next((p for p in self._pods(name) if p.metadata.uid == row["uid"]), None)
            if (not current or not _ready(current) or not self._only_replica(row)
                    or self._move_blockers([], [], [current])):
                raise ValueError(f"{label} 狀態或 PDB 已改變，停止維護")
            self.controllers.cache.clear()
            fresh = self.controllers.resolve(current, _pod_summary(current))
            if any(fresh.get(k) != row.get(k) for k in ("action", "chain", "spec_hash", "claims")):
                raise ValueError(f"{label} 控制器已變更，停止維護")
            if time.monotonic() >= deadline:
                raise ValueError(f"{label} stop timed out")
            self.note(f"要求停止 {label}，保留設定與磁碟", target=label)
            self.controllers.stop(row)
            actions.append({"action": row["action"], "target": label})
            while not self._stopped(row):
                self.note(f"等待 {label} 控制器停機與 Pod 結束", retry=True)
                if time.monotonic() >= deadline:
                    raise ValueError(f"{label} stop timed out")
                time.sleep(2)
            self.note(f"{label} 已停止，維護後需人工啟動", stopped=label)

    def _drain(
        self, name: str, pods: List[client.V1Pod], deadline: float, actions: List[Dict[str, Any]]
    ) -> None:
        pending = {p.metadata.uid: p for p in pods if _live(p) and not _ignored(p)}
        accepted = set()
        while pending:
            if time.monotonic() >= deadline:
                raise ValueError("Drain timed out (PDB, termination, or API throttling); no reboot")
            self.note(f"等待 {len(pending)} 個 Pod 完成驅逐，含 {next(iter(pending.values())).metadata.name}",
                      retry=bool(accepted))
            current = {p.metadata.uid: p for p in self._pods(name)}
            for uid, pod in list(pending.items()):
                if uid not in current:
                    del pending[uid]
                    continue
                if uid in accepted or current[uid].metadata.deletion_timestamp is not None:
                    continue
                try:
                    self._evict(pod.metadata.namespace, pod.metadata.name, uid)
                    accepted.add(uid)
                    actions.append(
                        {
                            "action": "evict",
                            "target": f"{pod.metadata.namespace}/{pod.metadata.name}",
                            "uid": uid,
                        }
                    )
                except ApiException as exc:
                    if exc.status == 404:
                        del pending[uid]
                    elif exc.status == 429:
                        self.note(f"{pod.metadata.namespace}/{pod.metadata.name} 被 PDB 或 API 限流阻擋 (429)", retry=True)
                    else:
                        raise
            if pending:
                time.sleep(2)
        if any(_live(p) and not _ignored(p) for p in self._pods(name)):
            raise ValueError("New Pods appeared on cordoned Node; no reboot")

    def _replacement_snapshot(self, pods: List[client.V1Pod]) -> Dict[str, Any]:
        groups = {}
        namespaces = {}
        for pod in pods:
            if not _live(pod) or _ignored(pod):
                continue
            owner = _owner(pod)
            key = (pod.metadata.namespace, owner.uid)
            if key not in groups:
                if key[0] not in namespaces:
                    existing = self._read("pods", self.core.list_namespaced_pod, key[0])
                    namespaces[key[0]] = {p.metadata.uid for p in existing.items}
                groups[key] = {"count": 0, "name": owner.name, "uids": namespaces[key[0]]}
            groups[key]["count"] += 1
        return groups

    def _wait_replacements(self, name: str, groups: Dict[str, Any], deadline: float) -> None:
        # Re-evaluate every group on each pass, including previously Ready groups.
        while groups:
            waiting = []
            namespaces = {}
            for key, group in groups.items():
                if key[0] not in namespaces:
                    namespaces[key[0]] = self._read("pods", self.core.list_namespaced_pod, key[0]).items
                pods = namespaces[key[0]]
                replacements = [
                    p
                    for p in pods
                    if _owner(p)
                    and _owner(p).uid == key[1]
                    and p.metadata.uid not in group["uids"]
                    and p.spec.node_name and p.spec.node_name != name
                    and (_ready(p) or (_owner(p).kind == "Job" and p.status.phase == "Succeeded"))
                ]
                if len(replacements) < group["count"]:
                    waiting.append(f"{key[0]}/{group['name']} ({len(replacements)}/{group['count']})")
            if not waiting:
                return
            self.note("等待其他節點 Ready：" + "、".join(waiting[:4]), retry=True)
            if time.monotonic() >= deadline:
                raise ValueError("Replacement Pods not Ready on other Nodes; no reboot")
            time.sleep(2)

    def reboot(
        self,
        name: str,
        plan: bool,
        confirm: bool,
        checkpoint: bool,
        notified: bool,
        reason: str,
        timeout: int,
        approved_workload_uids: Optional[List[str]] = None,
        require_unhealthy: bool = True,
        progress: Optional[Callable[[str], None]] = None,
        observe=None,
        review_id=None,
        acknowledged_local_data_uids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """require_unhealthy=False is for an operator's manual reboot; the MCP tool keeps the
        rule that a healthy Node is never rebooted. progress receives each stage name."""
        stage = {"name": "precheck"}
        if observe:
            self.note = observe

        def step(name_: str) -> None:
            stage["name"] = name_
            (progress or (lambda _: None))(name_)

        report = self.preflight(name, acknowledged_local_data_uids)
        if report["status"] == "FAIL":
            # Unknown state (e.g. the Pod list was refused): no cordon, eviction or SSH.
            return {**report, "risk": "L2"}
        result = {
            **report,
            "status": "PLAN" if plan else "FAIL",
            "risk": "L2",
            "actions": [],
            "sequence": [
                "cordon",
                "drain",
                "verify_replacements",
                "reboot",
                "verify_boot_and_health",
                "uncordon",
            ],
        }
        if plan:
            return result
        result["failed_step"] = "precheck"
        if not confirm or not reason.strip():
            result["reason"] = "explicit_reboot_confirmation_and_reason_required"
            return result
        if report["affected_work"] and (not checkpoint or not notified):
            result["reason"] = "user_notification_and_persistent_checkpoint_confirmation_required"
            return result
        approved = set(approved_workload_uids or [])
        if any(p["uid"] not in approved for p in report["affected_work"]):
            result["reason"] = "affected_workload_uids_require_explicit_review"
            return result
        if not report["eligible"]:
            result["reason"] = "preflight_blocked"
            return result
        stops = [r for r in report["inventory"] if r["action"] in STOP]
        if (stops or review_id is not None) and review_id != report["review_id"]:
            result["reason"] = "workload_changed_during_preflight"
            return result
        if require_unhealthy and report["result"] == "healthy":
            result["reason"] = "no_unhealthy_evidence_reboot_not_needed"
            return result
        node = self._node(name)
        pods = self._pods(name)
        if (node.metadata.uid != report["node_uid"]
                or bool(node.spec.unschedulable) != report["node_info"]["unschedulable"]
                or _node_boot_id(node) != report["findings"]["host"]["boot_id"]
                or {p.metadata.uid for p in pods if _live(p)} != {r["uid"] for r in report["inventory"]}):
            result["reason"] = "workload_changed_during_preflight"
            return result
        state = {
            "resources": report["node_info"],
            "gpu_expected": report["findings"]["gpu"]["expected"],
            "system_agents": {
                p.metadata.namespace + "/" + owner.uid: owner.name
                for p in pods
                if _live(p) and (owner := _owner(p)) and owner.kind == "DaemonSet"
                and (_ready(p) or p.metadata.namespace in SYSTEM_NAMESPACES | {"nvidia-device-plugin"})
            },
            "operation_id": str(uuid.uuid4()),
            "node_uid": node.metadata.uid,
            "initial_boot_id": report["findings"]["host"]["boot_id"],
            "restore_schedulable": not bool(node.spec.unschedulable),
            "stage": "cordoned",
            "lease_expires_at": time.time() + timeout + 300,
        }
        stopped_uids = {r["uid"] for r in stops}
        moving = [p for p in pods if p.metadata.uid not in stopped_uids]
        groups = self._replacement_snapshot(moving)
        deadline = time.monotonic() + timeout
        acquired = False
        attempted = False
        try:
            self.note(f"預檢通過，需停止 {len(stops)} 個工作、驅逐 {sum(g['count'] for g in groups.values())} 個 Pod")
            step("cordon")
            self._state(name, state, cordon=True, acquire=True)
            acquired = True
            self._assert_cordoned(name, state)
            result["actions"].append({"action": "cordon"})
            # Recheck after cordon so newly arrived work is never silently drained.
            current = self._pods(name)
            original = {p.metadata.uid for p in pods}
            if any(
                p.metadata.uid not in original and _live(p) and (not _ignored(p) or _user_work(p))
                for p in current
            ):
                raise ValueError("Workload changed during preflight; rerun maintenance review")
            self.note("已回讀排程鎖，維護紀錄與 Node 身分相符")
            step("drain")
            self._stop_work(name, state, stops, deadline, result["actions"])
            self._assert_cordoned(name, state)
            self._drain(name, moving, deadline, result["actions"])
            self.note(f"已停止 {len(stops)} 個工作，目標節點已無待驅逐 Pod")
            step("wait_replacements")
            self._wait_replacements(name, groups, deadline)
            if time.monotonic() >= deadline:
                raise ValueError("Maintenance deadline expired before reboot; no reboot")
            state["stage"] = "drained"
            self._state(name, state)
            result["actions"].append({"action": "drain_and_verify_replacements"})
            if any(
                (_live(p) and not _ignored(p)) or (_user_work(p) and p.metadata.uid not in approved)
                for p in self._pods(name)
            ):
                raise ValueError("New Pods appeared after drain; no reboot")
            if any(not self._stopped(row) for row in stops):
                raise ValueError("Stopped workload restarted; no reboot")
            self.note("再次核對 SSH 身分、排程鎖與 Boot ID")
            entry = _inventory(name)
            if _host_checks(entry, 0).get("boot_id") != state["initial_boot_id"]:
                raise ValueError("SSH Boot ID changed before reboot")
            self._assert_cordoned(name, state)
            self._wait_replacements(name, groups, deadline)
            self.note(("替代 Pod 已就緒" if groups else "無需重建的工作") + "，SSH 與排程鎖已核對")
            state["stage"] = "reboot_requested"
            self._state(name, state)
            step("reboot")
            self._assert_cordoned(name, state)
            if any(_live(p) and (not _ignored(p) or (_user_work(p) and p.metadata.uid not in approved))
                   for p in self._pods(name)) or any(not self._stopped(row) for row in stops):
                raise ValueError("New Pods appeared before reboot; no reboot")
            if time.monotonic() >= deadline:
                raise ValueError("Maintenance deadline expired before reboot; no reboot")
            self.note("送出 SSH systemctl reboot，僅嘗試一次", command_at=datetime.now(timezone.utc).isoformat())
            attempted = True
            reboot_result = _ssh(entry, ["sudo", "-n", "systemctl", "reboot"])
            code = reboot_result["returncode"]
            self.note(f"SSH 回傳 {code}" + ("，連線中斷或逾時，等待新 Boot ID" if code == 255 else ""),
                      ssh_exit=code)
            result["actions"].append({"action": "reboot", "returncode": code})
            # SSH may disconnect during a successful reboot. A new boot ID is the proof.
            if reboot_result["returncode"] not in {0, 255}:
                raise ValueError("Host rejected reboot; Node remains cordoned")
            step("wait_ready")
            while time.monotonic() < deadline:
                try:
                    ping = ""
                    if entry.get("ping") is True:
                        try:
                            probe = subprocess.run(["ping", "-c", "1", "-W", "1", entry["host"]],
                                                   capture_output=True, timeout=3, check=False)
                            ping = {0: "Ping 成功，", 1: "Ping 未回應，"}.get(probe.returncode, "Ping 不可用，")
                        except (OSError, subprocess.TimeoutExpired):
                            ping = "Ping 不可用，"
                    self.note(ping + "檢查 SSH、Boot ID、Node Ready、服務與 GPU")
                    verification = self._verify(name, state)
                except (ApiException, HTTPError):
                    verification = {"healthy": False, "reason": "api_unavailable"}
                if verification["healthy"] and time.monotonic() < deadline:
                    self.note("新 Boot ID、Ready、資源與必要服務通過")
                    step("uncordon")
                    self._restore(name, state)
                    result.update(
                        {
                            "status": "OK",
                            "failed_step": None,
                            "result": "rebooted_and_verified",
                            "verification": verification,
                        }
                    )
                    result["actions"].append(
                        {
                            "action": "uncordon"
                            if state["restore_schedulable"]
                            else "preserve_original_cordon"
                        }
                    )
                    return result
                self.note(ping + (verification.get("reason") or "超過維護期限"), retry=True)
                time.sleep(2)
            raise ValueError("Reboot/health verification timed out; Node remains cordoned")
        except (ApiException, ValueError, OSError, HTTPError) as exc:
            retained = False
            if acquired:
                if not attempted and state["stage"] == "reboot_requested":
                    state["stage"] = "drained"
                state["lease_expires_at"] = 0
                try:
                    self._state(name, state)
                    latest = self._node(name)
                    retained = bool(latest.spec.unschedulable and
                                    json.loads((latest.metadata.annotations or {}).get(MAINTENANCE_KEY, "{}"))
                                    .get("operation_id") == state["operation_id"])
                except (ApiException, ValueError, OSError, HTTPError):
                    pass
            error = (
                f"kubernetes_api_error:{exc.status}"
                if isinstance(exc, ApiException)
                else type(exc).__name__ if isinstance(exc, (HTTPError, OSError)) else str(exc)
            )
            result.update(
                {
                    "status": "FAIL",
                    "reason": error,
                    "failed_step": stage["name"],
                    "error": _api_error(exc) if isinstance(exc, ApiException) else None,
                    "result": "maintenance_incomplete",
                    "maintenance": state if acquired else None,
                    "retained": retained,
                    "recovery_tool": "repair.node_resume" if acquired else None,
                }
            )
            return result

    def _verify(self, name: str, state: Dict[str, Any]) -> Dict[str, Any]:
        report = self.diagnose(name)
        node = self._node(name)
        host = report["findings"]["host"]
        boot_id = host.get("boot_id")
        issues = []
        if node.metadata.uid != state["node_uid"]:
            issues.append("Node UID 不符")
        if not boot_id:
            issues.append("SSH 無法連線或讀取 Boot ID")
        elif boot_id != _node_boot_id(node):
            issues.append("SSH 已連線，等待 kubelet 回報相同 Boot ID")
        elif state["stage"] == "reboot_requested" and boot_id == state["initial_boot_id"]:
            issues.append("SSH 已連線，Boot ID 未改變")
        if not _node_healthy(node):
            issues.append("等待 Node Ready 或壓力狀態解除")
        for cause in report["suspected_causes"]:
            issues.append(cause["cause"])
        issues.extend(self._resource_issues(node, state))
        ready = {p["namespace"] + "/" + p["owner"]["uid"] for p in report["findings"]["pods"]
                 if p["ready"] and p["owner"]}
        agents = state.get("system_agents", {})
        missing = sorted(set(agents) - ready)
        if missing:
            issues.append("等待系統 DaemonSet Ready：" + "、".join(agents[k] for k in missing[:4]))
        return {"healthy": not issues and report["result"] == "healthy",
                "reason": "、".join(issues), "report": report}

    @staticmethod
    def _resource_issues(node, state):
        issues = []
        baseline = state.get("resources", {})
        for field in ("capacity", "allocatable"):
            actual = getattr(node.status, field) or {}
            for k, old in baseline.get(field, {}).items():
                floor = parse_quantity(old) if old else 0
                if k == "memory":
                    floor *= 1 - _MEMORY_TOLERANCE
                if old and parse_quantity(actual.get(k, "0")) < floor:
                    issues.append(f"{field} {k} 低於維護前 {old}")
            expected = state.get("gpu_expected", 0)
            if expected and int(actual.get("nvidia.com/gpu", 0)) < expected:
                issues.append(f"GPU {field} 未達 {expected}")
        return issues

    def _restore(self, name, state):
        # Keep the ownership record until the scheduling change and health have been read back.
        try:
            desired = not state["restore_schedulable"]
            self.note("還原排程設定並複查健康" if not desired else "保留原有 cordon 並複查健康")
            self._state(name, state, cordon=desired)
            node = self._node(name)
            if bool(node.spec.unschedulable) != desired or not self._verify(name, state)["healthy"]:
                raise ValueError("Scheduling or health read-back failed")
            self._state(name, state, clear=True)
        except Exception:
            try:
                self._state(name, state, cordon=True)
            except Exception:
                raise ValueError("無法確認排程鎖，立即人工核對 Node 與維護紀錄") from None
            raise

    def resume(
        self, name: str, plan: bool, confirm: bool, operation_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """operation_id pins the run to the record the operator reviewed."""
        node = self._node(name)
        raw = (node.metadata.annotations or {}).get(MAINTENANCE_KEY)
        if not raw:
            return {"status": "FAIL", "target": name, "reason": "no_managed_maintenance"}
        state = json.loads(raw)
        if operation_id is not None and state.get("operation_id") != operation_id:
            return {"status": "FAIL", "target": name, "reason": "maintenance_record_changed"}
        verification = self._verify(name, state)
        result = {
            "status": "PLAN" if plan else "FAIL",
            "target": name,
            "risk": "L2",
            "maintenance": state,
            "verification": verification,
            "actions": [],
            "fallback_used": False,
        }
        if plan:
            return result
        if state.get("lease_expires_at", 0) > time.time():
            result["reason"] = "maintenance_operation_lease_still_active"
            return result
        if not confirm or not verification["healthy"]:
            result["reason"] = "confirmation_and_healthy_node_required"
            return result
        self._restore(name, state)
        result.update(
            {
                "status": "OK",
                "result": "maintenance_resumed",
                "actions": [
                    {
                        "action": "uncordon"
                        if state["restore_schedulable"]
                        else "preserve_original_cordon"
                    }
                ],
            }
        )
        return result


def run_operation(
    core_factory: Any, operation: str, node_name: str, **kwargs: Any
) -> Dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", node_name) or len(node_name) > 253:
        return {"status": "FAIL", "target": node_name, "reason": "invalid_node_name"}
    timeout = kwargs.get("timeout", 600)
    if not 1 <= timeout <= 1800:
        return {"status": "FAIL", "target": node_name, "reason": "timeout_must_be_1_to_1800"}
    mutating = operation in {"auto_repair", "reboot", "resume"} and not kwargs.get("plan", True)
    if mutating and not _MUTATION_LOCK.acquire(blocking=False):
        return {"status": "FAIL", "target": node_name, "reason": "another_node_operation_running"}
    try:
        ops = NodeOperations(core_factory(), kwargs.pop("allow_notebook_stop", False),
                             kwargs.pop("allow_vm_stop", False))
        return getattr(ops, operation)(node_name, **kwargs)
    except ConfigException:
        settings_path = (Path.home() / ".config/opencode/opencode.json").resolve()
        return {
            "status": "FAIL",
            "target": node_name,
            "reason": "kubernetes_configuration_unavailable",
            "detail": "Kubernetes credentials or the selected context are missing or invalid.",
            "next_step": "Configure KUBECONFIG in mcp.kubeflow-mcp.environment in "
            f"{settings_path}, then restart OpenCode. In-cluster mode requires valid "
            "ServiceAccount credentials instead.",
            "actions": [],
            "fallback_used": False,
        }
    except ApiException as exc:
        return {
            "status": "FAIL",
            "target": node_name,
            "reason": "kubernetes_api_error",
            "error": {
                "status": exc.status,
                "reason": exc.reason,
                "query": getattr(exc, "query", None),
            },
            "fallback_used": False,
        }
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return {
            "status": "FAIL",
            "target": node_name,
            "reason": "configuration_or_operation_error",
            "error": str(exc),
            "fallback_used": False,
        }
    finally:
        if mutating:
            _MUTATION_LOCK.release()
