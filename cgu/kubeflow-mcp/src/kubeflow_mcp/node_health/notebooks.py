"""GPU holders and idle notebooks for the dashboard, and the admin's "stop notebook" action.

The collector (root kubeconfig, read-only) refreshes ``workloads.json`` every few minutes
with workload_ops.gpu_usage / idle_notebooks. The web process only reads that file and
shows it to the admin login. None of it goes into the health report, whose history the
team login can read.

Stopping works like a reboot: the web process holds no credentials, so unless the executor
was started with --allow-notebook-stop it only walks through the plan (dry-run). The target
must be a running notebook in the latest snapshot, never a name taken from the request alone.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from kubeflow_mcp import node_ops, workload_ops
from kubeflow_mcp.node_health.history import atomic_write
from kubeflow_mcp.node_health.management import REASON_MAX, REASON_MIN, AuditLog, clean_text

WORKLOADS_FILE = "workloads.json"
SHARED_FILE_MODE = 0o640
DEFAULT_REFRESH_SECONDS = 300
# The web touches this file (next to the health check's request file) to ask for a refresh now.
WORKLOADS_REQUEST_FILE = "workloads-request"
REQUEST_POLL_SECONDS = 2.0
MIN_REFRESH_GAP_SECONDS = 30  # a request waits at most this long; Prometheus is not hammered
REFRESH_REQUEST_COOLDOWN_SECONDS = 30
STALE_SNAPSHOT_SECONDS = 1800
DRY_RUN = "dry-run"
EXECUTOR = "executor"
NAMESPACE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
NOTEBOOK_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")

STEPS = [
    ("precheck", "重新讀取 Notebook，確認還在執行、還沒被停止"),
    ("annotate", "加上 kubeflow-resource-stopped annotation 與停止原因（Notebook 設定與 PVC 保留）"),
    ("wait_pods", "等待 Notebook 的 Pod 結束，釋放 GPU"),
    ("verify", "確認 Pod 已結束；下一次清單更新時 GPU 會顯示為空出"),
]
VERDICT_TEXT = {
    "likely_idle": "可能閒置",
    "active": "使用中",
    "too_new": "剛啟動",
    "unknown": "沒有 CPU 資料",
}
EXECUTOR_ERRORS = {
    "notebook_stop_disabled": "執行器沒有開啟停止 Notebook（--allow-notebook-stop）",
    "busy": "執行器正在停止另一個 Notebook",
    "forbidden": "執行器的帳號沒有修改 Notebook 的權限（需要套用 rbac-notebooks.yaml）",
    "not_found": "找不到這個 Notebook，可能已被刪除",
    "invalid_target": "Notebook 名稱格式錯誤",
    "reason_and_user_required": "缺少原因或操作者",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _blocking_pdbs(policy: Any) -> List[Tuple[str, str, Any]]:
    """PDBs that allow no disruption right now: an eviction of a Pod they select gets 429."""
    return [
        (p.metadata.namespace, p.metadata.name, p.spec.selector)
        for p in policy.list_pod_disruption_budget_for_all_namespaces().items or []
        if p.status is not None and not (p.status.disruptions_allowed or 0)
    ]


def node_workloads(core: Any, policy: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    """User work on each Node, by node-maintenance's own rules: what a reboot or shutdown
    would interrupt. Lets the dry-run show the same list the executor's preflight would, and
    with ``policy`` mark the Pods whose eviction a PodDisruptionBudget would refuse."""
    pdbs = _blocking_pdbs(policy) if policy is not None else []
    work: Dict[str, List[Dict[str, Any]]] = {}
    for pod in core.list_pod_for_all_namespaces().items or []:
        node = pod.spec.node_name
        if not node or not node_ops._user_work(pod):
            continue
        owner = node_ops._owner(pod)
        labels = pod.metadata.labels or {}
        exempt = node_ops._ignored(pod)
        pdb = None if exempt else next(
            (name for ns, name, selector in pdbs
             if ns == pod.metadata.namespace and node_ops._selects(selector, labels)), None)
        work.setdefault(node, []).append({
            "namespace": pod.metadata.namespace,
            "name": pod.metadata.name,
            "uid": pod.metadata.uid,
            "phase": pod.status.phase,
            "owner_kind": owner.kind if owner else None,
            "drain_exempt": exempt,
            "gpus": workload_ops.pod_gpus(pod),
            "local_volumes": node_ops._local_volumes(pod),
            "local_acknowledgeable": node_ops._local_data_acknowledgeable(pod),
            "pdb": pdb,
        })
    for items in work.values():
        items.sort(key=lambda w: (w["namespace"], w["name"]))
    return work


def node_stuck_pods(core: Any) -> Dict[str, Dict[str, Any]]:
    """Pods stuck starting or deleting, per Node, by node_ops' own rules (the same lists
    observe.node_diagnose returns). Nodes without stuck Pods are left out."""
    now = _now()
    by_node: Dict[str, List[Any]] = {}
    for pod in core.list_pod_for_all_namespaces().items or []:
        if pod.spec.node_name:
            by_node.setdefault(pod.spec.node_name, []).append(pod)
    stuck: Dict[str, Dict[str, Any]] = {}
    for node, pods in by_node.items():
        starting = node_ops._stuck_pods(pods, now)
        deleting = node_ops._stuck_terminating(pods, now)
        if starting or deleting:
            stuck[node] = {
                "not_starting": node_ops._pod_group(starting),
                "terminating": node_ops._pod_group(deleting),
            }
    return stuck


def build_snapshot(
    core: Any, prom: Callable[[str], List[Dict[str, Any]]], window_hours: int = 24, policy: Any = None
) -> Dict[str, Any]:
    """One refresh: GPU allocation per Node, GPU holders, every running notebook's verdict and
    the user work on each Node."""
    gpu = workload_ops.gpu_usage(core, prom, window_hours)
    idle = workload_ops.idle_notebooks(core, prom, window_hours)
    failed = next((r for r in (gpu, idle) if r.get("status") != "OK"), None)
    notes = list(dict.fromkeys((gpu.get("notes") or []) + (idle.get("notes") or [])))
    warnings = set((gpu.get("warnings") or []) + (idle.get("warnings") or []))
    node_work: Optional[Dict[str, List[Dict[str, Any]]]] = None
    try:
        node_work = node_workloads(core, policy)
    except Exception as exc:  # the notebook lists are still useful without it
        if policy is not None:
            warnings.add(f"讀不到 PodDisruptionBudget，工作清單不含 PDB：{type(exc).__name__}")
            try:
                node_work = node_workloads(core)
            except Exception as again:
                warnings.add(f"讀不到各 Node 的工作清單：{type(again).__name__}")
        else:
            warnings.add(f"讀不到各 Node 的工作清單：{type(exc).__name__}")
    stuck: Optional[Dict[str, Dict[str, Any]]] = None
    try:
        stuck = node_stuck_pods(core)
    except Exception as exc:
        warnings.add(f"讀不到卡住的 Pod：{type(exc).__name__}")
    return {
        "generated_at": _now().isoformat(),
        "error": failed.get("error") if failed else None,
        "window_hours": window_hours,
        "thresholds": idle.get("thresholds"),
        "gpu_nodes": gpu.get("nodes") or [],
        "gpu_holders": gpu.get("holders") or [],
        "notebooks": idle.get("notebooks") or [],
        "summary": idle.get("summary") or {},
        "idle_gpus": idle.get("idle_gpus") or 0,
        "notes": notes,
        "warnings": sorted(warnings),
        "node_work": node_work,
        "stuck_pods": stuck,
    }


class WorkloadRefresher:
    """Collector side: rewrite workloads.json every ``every`` seconds in its own thread.

    A failed refresh keeps the last good lists and only adds the error, so the page can show
    both; the stale snapshot then blocks stopping until a refresh succeeds again.
    """

    def __init__(
        self,
        clients: Callable[[], Tuple[Any, Any]],
        prom: Callable[[str], List[Dict[str, Any]]],
        state_dir: str,
        every: int = DEFAULT_REFRESH_SECONDS,
        window_hours: int = 24,
        policy: Optional[Callable[[], Any]] = None,
        request_file: Optional[str] = None,
    ):
        self.clients = clients
        self.policy = policy
        self.request_file = Path(request_file) if request_file else None
        self._handled = _mtime_ns(self.request_file)
        self._last_refresh: Optional[float] = None
        self.prom = prom
        self.path = Path(state_dir) / WORKLOADS_FILE
        self.every = max(60, int(every))
        self.window_hours = window_hours
        self._stop = threading.Event()
        self._last: Optional[Dict[str, Any]] = None

    def refresh_once(self) -> Dict[str, Any]:
        try:
            core, _ = self.clients()
            policy = self.policy() if self.policy else None
            snapshot = build_snapshot(core, self.prom, self.window_hours, policy)
        except Exception as exc:  # keep the collector's health checks running
            snapshot = dict(self._last or {"notebooks": [], "gpu_nodes": [], "gpu_holders": []})
            snapshot["error"] = f"{type(exc).__name__}: {exc}"[:300]
            snapshot["failed_at"] = _now().isoformat()
        else:
            if not snapshot["error"]:
                self._last = snapshot
        atomic_write(self.path, json.dumps(snapshot, ensure_ascii=False), SHARED_FILE_MODE)
        return snapshot

    def tick(self) -> bool:
        """Refresh when the interval has passed, or when the web asked and the last refresh is
        at least MIN_REFRESH_GAP_SECONDS old. Returns whether it refreshed."""
        now = time.monotonic()
        requested = _mtime_ns(self.request_file)
        asked = requested is not None and requested != self._handled
        since = None if self._last_refresh is None else now - self._last_refresh
        if since is not None and since < self.every and not (asked and since >= MIN_REFRESH_GAP_SECONDS):
            return False
        self._handled = requested
        self.refresh_once()
        self._last_refresh = time.monotonic()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(REQUEST_POLL_SECONDS)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="node-health-workloads", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


class FileWorkloadSource:
    """Web side: the collector's workloads.json, re-read only when it changes."""

    def __init__(self, path: str, request_file: Optional[str] = None):
        self.path = Path(path)
        self.request_file = Path(request_file) if request_file else None
        self._lock = threading.Lock()
        self._mtime: Optional[int] = None
        self._data: Optional[Dict[str, Any]] = None
        self._requested = -REFRESH_REQUEST_COOLDOWN_SECONDS

    def request_refresh(self) -> str:
        """Ask the collector to refresh now: "requested", "too_soon" or "not_configured"."""
        if self.request_file is None:
            return "not_configured"
        with self._lock:
            now = time.monotonic()
            if now - self._requested < REFRESH_REQUEST_COOLDOWN_SECONDS:
                return "too_soon"
            self._requested = now
        self.request_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.request_file.write_text(_now().isoformat() + "\n", encoding="utf-8")
        return "requested"

    def snapshot(self) -> Optional[Dict[str, Any]]:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            return None
        with self._lock:
            if mtime != self._mtime:
                try:
                    with open(self.path, encoding="utf-8") as stream:
                        self._data = json.load(stream)
                    self._mtime = mtime
                except (OSError, ValueError):
                    pass  # mid-replace; keep the previous copy
            return self._data


def _mtime_ns(path: Optional[Path]) -> Optional[int]:
    try:
        return os.stat(path).st_mtime_ns if path else None
    except OSError:
        return None


def _age_seconds(iso: Optional[str]) -> Optional[float]:
    try:
        return (_now() - datetime.fromisoformat(iso)).total_seconds() if iso else None
    except ValueError:
        return None


class NotebookOperations:
    """Plans and runs (or dry-runs) stopping one notebook at a time."""

    def __init__(
        self,
        workloads: Optional[FileWorkloadSource],
        audit: AuditLog,
        executor: Any = None,
        step_seconds: float = 0.8,
    ):
        self.workloads = workloads
        self.audit = audit
        self.executor = executor
        self.step_seconds = step_seconds
        self._lock = threading.Lock()
        self._ops: Dict[str, Dict[str, Any]] = {}
        self._order: Deque[str] = deque(maxlen=50)

    def mode(self) -> Tuple[str, Optional[str]]:
        """Executor mode only when the executor says it may stop notebooks."""
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        if self.executor is None:
            return DRY_RUN, None
        try:
            info = self.executor.call({"op": "info"})
        except ExecutorError as exc:
            return DRY_RUN, f"{exc}；停止 Notebook 改為模擬"
        return (EXECUTOR, None) if info.get("notebook_stop") is True else (DRY_RUN, None)

    def listing(self) -> Dict[str, Any]:
        mode, note = self.mode()
        snapshot = self.workloads.snapshot() if self.workloads else None
        return {
            "mode": mode,
            "mode_note": note,
            "configured": self.workloads is not None,
            "snapshot": snapshot,
            "stale": self._stale(snapshot),
            "operations": self.recent(),
        }

    @staticmethod
    def _stale(snapshot: Optional[Dict[str, Any]]) -> bool:
        age = _age_seconds((snapshot or {}).get("generated_at"))
        return age is None or age > STALE_SNAPSHOT_SECONDS

    def _running(self) -> Optional[Dict[str, Any]]:
        return next((op for op in self._ops.values() if op["status"] == "running"), None)

    def plan(self, namespace: str, notebook: str, mode: Optional[str] = None) -> Dict[str, Any]:
        mode = mode or self.mode()[0]
        blockers: List[Dict[str, str]] = []
        warnings: List[Dict[str, str]] = []
        effects = [
            "Notebook 的 Pod 會被刪除，正在跑的程式和沒存檔的內容會遺失。",
            "Notebook 設定和 workspace PVC 會保留；使用者可以在 Kubeflow 介面按「啟動」恢復。",
        ]
        snapshot = self.workloads.snapshot() if self.workloads else None
        row = None
        if snapshot is None:
            blockers.append({"code": "no_snapshot", "text": "收集器還沒有產生 Notebook 清單"})
        else:
            if self._stale(snapshot):
                blockers.append({"code": "snapshot_stale", "text": "Notebook 清單太舊（超過 30 分鐘），請等收集器更新"})
            row = next(
                (r for r in snapshot.get("notebooks") or []
                 if r.get("namespace") == namespace and r.get("notebook") == notebook),
                None,
            )
            if row is None:
                blockers.append({"code": "not_in_snapshot", "text": "最新清單沒有這個執行中的 Notebook"})
        with self._lock:
            running = self._running()
            stopped = row is not None and any(
                op["target"] == f"{namespace}/{notebook}" and op["status"] == "succeeded"
                and (op.get("finished_at") or "") > (snapshot.get("generated_at") or "")
                for op in self._ops.values()
            )
        if stopped:
            # The list was made before this stop; the next refresh drops the row.
            blockers.append({"code": "already_stopped", "text": "這個 Notebook 剛停止過，清單還沒更新（每 5 分鐘，或按「立即刷新」）"})
        if running:
            blockers.append({"code": "operation_in_progress", "text": f"{running['target']} 正在停止，一次只停一個"})
        if row is not None:
            verdict = row.get("verdict")
            if verdict != "likely_idle":
                warnings.append({
                    "code": f"verdict_{verdict}",
                    "text": f"這個 Notebook 不是「可能閒置」（{VERDICT_TEXT.get(verdict, verdict)}：{row.get('evidence')}）",
                })
            if row.get("kind") == "vm":
                warnings.append({"code": "vm", "text": "VM 型 Notebook：VM 會被關機，VM 裡沒存檔的內容會遺失"})
            if row.get("gpus"):
                effects.append(f"會釋放 {row['gpus']} 張 GPU（{row.get('node') or '?'}）。")
            warnings.append({"code": "cpu_heuristic", "text": "「閒置」是用 CPU 推測，叢集讀不到 GPU 使用率；請先聯絡使用者"})
        return {
            "namespace": namespace,
            "notebook": notebook,
            "target": f"{namespace}/{notebook}",
            "mode": mode,
            "row": row,
            "blockers": blockers,
            "warnings": warnings,
            "effects": effects,
            "steps": [{"id": i, "text": t, "status": "pending"} for i, t in STEPS],
        }

    def start(
        self, namespace: str, notebook: str, user: Optional[str], reason: Any, confirm: Any, notified: Any
    ) -> Tuple[int, Dict[str, Any]]:
        reason_text = clean_text(reason, REASON_MAX)
        if confirm != notebook:
            return 400, {"error": "confirmation_mismatch", "detail": "請輸入完整的 Notebook 名稱確認"}
        if len(reason_text) < REASON_MIN:
            return 400, {"error": "reason_required", "detail": f"請填寫至少 {REASON_MIN} 個字的原因"}
        if notified is not True:
            return 400, {"error": "notify_required"}
        plan = self.plan(namespace, notebook)
        target = plan["target"]
        base = {"user": user, "target": target, "mode": plan["mode"], "reason": reason_text}
        if plan["blockers"]:
            self.audit.record(
                **base, event="notebook_stop_rejected", result="blocked",
                detail="；".join(b["text"] for b in plan["blockers"]),
            )
            return 409, {"error": "blocked", "plan": plan}
        with self._lock:
            if self._running():
                return 409, {"error": "operation_in_progress"}
            op_id = f"nb-{_now():%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
            self._ops[op_id] = {
                "id": op_id,
                **base,
                "namespace": namespace,
                "notebook": notebook,
                "gpus": (plan["row"] or {}).get("gpus") or 0,
                "status": "running",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "steps": plan["steps"],
                "result": None,
            }
            self._order.appendleft(op_id)
            for old in set(self._ops) - set(self._order):
                del self._ops[old]
        self.audit.record(**base, event="notebook_stop_started", op_id=op_id, result="running")
        target_fn = self._run_executor if plan["mode"] == EXECUTOR else self._run
        threading.Thread(target=target_fn, args=(op_id,), name=f"notebook-{op_id}", daemon=True).start()
        return 202, self.get(op_id)

    def _set_steps(self, op_id: str, done: int, status: str = "done", current: str = "running") -> None:
        with self._lock:
            for i, step in enumerate(self._ops[op_id]["steps"]):
                step["status"] = status if i < done else (current if i == done else "pending")

    def _finish(self, op_id: str, status: str, result: str, **extra: Any) -> None:
        with self._lock:
            op = self._ops[op_id]
            op.update(status=status, result=result, finished_at=_now().isoformat(), **extra)
            for step in op["steps"]:
                if step["status"] == "running":
                    step["status"] = "failed" if status == "failed" else "done"
        self.audit.record(
            user=op["user"], target=op["target"], mode=op["mode"],
            event="notebook_stop_finished", op_id=op_id, result=status, detail=result,
        )

    def _run(self, op_id: str) -> None:
        """Dry-run: mark each step simulated; nothing is sent to Kubernetes."""
        for i in range(len(STEPS)):
            self._set_steps(op_id, i, "simulated")
            time.sleep(self.step_seconds)
        self._set_steps(op_id, len(STEPS), "simulated")
        self._finish(op_id, "succeeded", "模擬完成：沒有對 Kubernetes 送出任何指令")

    def _run_executor(self, op_id: str) -> None:
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        op = self.get(op_id) or {}
        self._set_steps(op_id, 0)
        try:
            reply = self.executor.call({
                "op": "notebook_stop", "namespace": op["namespace"], "notebook": op["notebook"],
                "user": op["user"], "reason": op["reason"],
            })
        except ExecutorError as exc:
            self._finish(op_id, "failed", f"沒有執行：{exc}")
            return
        if not reply.get("ok"):
            error = reply.get("error") or "unknown"
            text = EXECUTOR_ERRORS.get(error, error)
            if reply.get("detail"):
                text += f"（{clean_text(reply['detail'], 160)}）"
            self._finish(op_id, "failed", f"沒有執行：{text}")
            return
        outcome = reply.get("result") or {}
        if outcome.get("result") == "already_stopped":
            self._set_steps(op_id, len(STEPS))
            self._finish(op_id, "succeeded", "Notebook 已經是停止狀態，沒有變更")
            return
        remaining = outcome.get("pods_remaining") or 0
        if remaining:
            self._set_steps(op_id, 3, current="pending")
            self._finish(
                op_id, "succeeded",
                f"已送出停止；還有 {remaining} 個 Pod 在結束中，下一次清單更新時再確認",
                pods_remaining=remaining,
            )
            return
        self._set_steps(op_id, len(STEPS))
        released = outcome.get("gpus_released") or 0
        self._finish(
            op_id, "succeeded",
            "已停止，Pod 已結束" + (f"，釋放 {released} 張 GPU" if released else ""),
            pods_remaining=0,
        )

    def get(self, op_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            op = self._ops.get(op_id)
            return json.loads(json.dumps(op)) if op else None

    def recent(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [json.loads(json.dumps(self._ops[i])) for i in self._order if i in self._ops]
