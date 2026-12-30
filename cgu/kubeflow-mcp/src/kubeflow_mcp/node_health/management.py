"""Node management for the dashboard: BMC links, power operations and the audit log.

The web process holds no cluster, SSH or BMC credentials. Power operations re-check the
latest report and build the plan a real run would follow (cordon → drain → power action →
verify → uncordon). Without an executor they only walk through it (dry-run). With the
reboot executor (power_executor.py, its own account and credentials) a reboot is sent
there over a Unix socket; the executor checks it again and runs node-maintenance's SSH
reboot. Power-on and shutdown need a BMC and stay dry-run.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import yaml

_NODE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_BMC_KEYS = {"url", "vendor", "note"}
# Credentials stay in the BMC or a privileged executor; this file is shown to the web process.
_CREDENTIAL_HINTS = ("user", "pass", "secret", "token", "credential", "auth", "key")
CONTROL_PLANE_ROLES = {"control-plane", "master"}
POWER_MODE = "dry-run"
SSH_MODE = "ssh"
# plan()/resume_plan() callers that do not know who is asking (tests, internal checks).
_NO_VIEWER = object()
OPERATOR_REQUIRED = {
    "code": "operator_required",
    "text": "沒有操作者：這個頁面不是透過登入（nginx）開啟的，執行器會拒絕真的執行；請從正式網址登入後再操作",
}
ACTIONS = {"power_on": "開機", "shutdown": "關機", "reboot": "重啟"}
REASON_MIN, REASON_MAX = 4, 300
AUDIT_MAX_BYTES = 5 * 1024 * 1024
STALE_REPORT_SECONDS = 300


def _now() -> datetime:
    return datetime.now(timezone.utc)


def clean_text(value: Any, limit: int) -> str:
    """One line of plain text for logs and prompts: no control characters, bounded length."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return text[:limit]


def audit_text(value: Any, limit: int) -> str:
    text = clean_text(value, limit)
    if re.search(r"(?i)(?:bearer\s+|password|passwd|密碼|token|secret|private key|ssh-(?:rsa|ed25519)|eyJ[\w-]+\.)", text):
        return "[敏感內容已隱藏]"
    return text


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class BmcEntry:
    url: str
    vendor: Optional[str] = None
    note: Optional[str] = None


def _validate_bmc_url(node: str, value: Any) -> str:
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError(f"{node}: url must be a string of at most 300 characters")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError(f"{node}: BMC url must use https")
    if parts.username or parts.password or "@" in parts.netloc:
        raise ValueError(f"{node}: do not put credentials in the BMC url")
    host = parts.hostname or ""
    if parts.fragment or not (_HOST_RE.fullmatch(host) or _is_ip(host)):
        raise ValueError(f"{node}: BMC url needs a plain host name or IP")
    try:
        _ = parts.port  # raises on a non-numeric or out-of-range port
    except ValueError as exc:
        raise ValueError(f"{node}: invalid port in BMC url") from exc
    return value


def load_bmc_config(path: Optional[str]) -> Dict[str, BmcEntry]:
    """Node name → BMC web address, from an admin-owned YAML/JSON file.

    Only addresses listed here can be opened, so the dashboard never redirects to a URL
    taken from a request. Refuses files other accounts can write and any credential field.
    """
    if not path:
        return {}
    file = Path(path).expanduser()
    info = file.stat()
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError(f"{file} is writable by other accounts; chmod go-w it")
    with open(file, encoding="utf-8") as stream:
        raw = yaml.safe_load(stream) or {}
    if not isinstance(raw, dict) or set(raw) - {"nodes"}:
        raise ValueError("BMC config must be a mapping with a single 'nodes' key")
    nodes = raw.get("nodes") or {}
    if not isinstance(nodes, dict):
        raise ValueError("'nodes' must map node names to BMC entries")
    entries: Dict[str, BmcEntry] = {}
    for node, entry in nodes.items():
        if not isinstance(node, str) or not _NODE_NAME_RE.fullmatch(node):
            raise ValueError(f"invalid node name: {node!r}")
        if isinstance(entry, str):
            entry = {"url": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"{node}: entry must be a url or a mapping")
        for key in entry:
            if any(hint in str(key).lower() for hint in _CREDENTIAL_HINTS):
                raise ValueError(f"{node}: BMC credentials ({key}) must not be stored in this file")
        unknown = set(entry) - _BMC_KEYS
        if unknown:
            raise ValueError(f"{node}: unknown keys {sorted(unknown)}")
        entries[node] = BmcEntry(
            url=_validate_bmc_url(node, entry.get("url")),
            vendor=clean_text(entry.get("vendor"), 40) or None,
            note=clean_text(entry.get("note"), 120) or None,
        )
    return entries


class AuditLog:
    """Append-only JSON lines (0600) plus the newest rows in memory for the page.

    Without a path the log is memory-only and lost on restart; the page says so.
    """

    def __init__(self, path: Optional[str] = None, keep: int = 300):
        self.path = Path(path).expanduser() if path else None
        self._lock = threading.Lock()
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=keep)
        self.write_error: Optional[str] = None
        if self.path and self.path.exists():
            with open(self.path, encoding="utf-8", errors="replace") as stream:
                for line in deque(stream, maxlen=keep):
                    try:
                        self._recent.appendleft(json.loads(line))
                    except ValueError:
                        continue

    @property
    def persistent(self) -> bool:
        return self.path is not None

    def record(self, **fields: Any) -> Dict[str, Any]:
        row = {"at": _now().isoformat(), **fields}
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with self._lock:
            self._recent.appendleft(row)
            if self.path is None:
                return row
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > AUDIT_MAX_BYTES:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    stream.write(line)
                self.write_error = None
            except OSError as exc:  # keep serving; the page shows the write failure
                self.write_error = f"{type(exc).__name__}: {exc}"[:200]
        return row

    def recent(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._recent)[:limit]


def _steps(action: str, node: str, bmc: Optional[BmcEntry]) -> List[Dict[str, str]]:
    power = "BMC（Redfish ComputerSystem.Reset）" if bmc else "BMC（尚未設定位址）"
    drain = [
        ("cordon", f"cordon {node}，並寫入 kubeflow-mcp/maintenance annotation 記錄原排程狀態"),
        ("drain", "以 Eviction API 驅逐工作負載：遵守 PDB、不強制刪除；emptyDir、本地 PV、無控制器 Pod 會阻擋"),
        ("wait_replacements", "等待被驅逐的工作負載在其他節點重建並 Ready"),
    ]
    precheck = [("precheck", "重新讀取 Node 狀態，確認前置檢查仍成立")]
    if action == "shutdown":
        rows = precheck + drain + [
            ("power_off", f"透過 {power} 送出 GracefulShutdown"),
            ("verify_off", "確認 BMC 電源狀態為 Off、Node 轉為 NotReady；保持 cordon 直到開機"),
        ]
    elif action == "reboot":
        rows = precheck + drain + [
            ("power_cycle", f"透過 {power} 送出 GracefulRestart（或 node-maintenance 的 SSH reboot）"),
            ("wait_ready", "等待新的 boot ID，且 Node 回到 Ready"),
            ("verify_health", "檢查 Node conditions、GPU 數量與 device plugin"),
            ("uncordon", "原本可排程才 uncordon；原本已 cordon 則保持"),
        ]
    else:
        rows = precheck + [
            ("power_status", f"透過 {power} 讀取目前電源狀態"),
            ("power_on", "送出 Reset On"),
            ("wait_ready", "等待 Node 回到 Ready；逾時則保持 cordon 並回報"),
            ("verify_health", "檢查 Node conditions、GPU 數量與 device plugin"),
            ("uncordon", "只有 kubeflow-mcp 維護流程設下的 cordon 才解除"),
        ]
    return [{"id": step, "text": text, "status": "pending"} for step, text in rows]


_SSH_STEPS = [
    ("precheck", "執行器重新做 preflight：SSH 確認 boot ID、列出受影響工作負載與阻擋條件"),
    ("cordon", "cordon {node}，並寫入 kubeflow-mcp/maintenance annotation 記錄原排程狀態"),
    ("drain", "依計畫停止 Notebook／VM，其他工作依 PDB 驅逐"),
    ("wait_replacements", "等待被驅逐的工作負載在其他節點重建並 Ready"),
    ("reboot", "SSH 執行 sudo -n systemctl reboot"),
    ("wait_ready", "等待新的 boot ID、Node 回到 Ready，並通過健康檢查"),
    ("uncordon", "原本可排程才 uncordon；中途失敗則保持 cordon，交給 repair.node_resume"),
]
# node_ops preflight blocker reasons, as shown in the confirmation dialog.
PREFLIGHT_TEXT = {
    "executor_busy": "執行器有進行中的重啟，請等候完成",
    "controller_review_required": "請確認控制器、停止權限與資料安全",
    "unsupported_controller": "無法驗證控制器，請人工停止或等工作完成",
    "protected_controller_stop": "有 PDB 保護，不能以控制器停機繞過，請協調維護",
    "insufficient_free_resources": "其他 Node 剩餘資源不足，請先釋放容量或調整排程",
    "control_plane_maintenance_not_supported": "control-plane 節點不支援由平台重啟",
    "host_checks_unavailable": "SSH 連不到主機或讀不到 boot ID（檢查 nodes.json、SSH 金鑰與 known_hosts）",
    "ssh_host_does_not_match_node_boot_id": "SSH 連到的主機和這台 Node 的 boot ID 不符，可能連錯主機",
    "cannot_reboot_mcp_host": "不能重啟執行器所在的主機",
    "maintenance_in_progress": "已有未完成的維護流程，請先用 node-maintenance 的 repair.node_resume 處理",
    "no_other_ready_schedulable_node": "沒有其他可排程的 Ready 節點承接工作負載",
    "unmanaged_pod": "沒有控制器（Deployment 等）管理的 Pod，被趕走後不會重建，會直接消失",
    "node_local_or_ephemeral_data": "Pod 使用 emptyDir／hostPath 等本機資料，驅逐後會遺失",
    "pvc_not_bound": "Pod 的 PVC 尚未綁定",
    "node_bound_persistent_volume": "Pod 使用綁在這台 Node 的 PV，無法搬到其他節點",
    "virtual_machine_running": "虛擬機不能自動搬到其他 Node，請先關閉這台虛擬機",
    "no_node_with_required_device": "其他 Node 沒有它需要的裝置（例如 GPU），請先停止這個工作",
    "no_node_matches_placement": "它指定的條件讓它不能在其他 Node 執行，請先停止它或改設定",
    "disruption_budget_blocks_eviction": "保護規則（PDB）目前不允許移走，請先增加副本數或請管理員調整",
    "multiple_disruption_budgets": "同時被多個保護規則（PDB）管理，Kubernetes 會拒絕移走",
    "disruption_budgets_unknown": "讀不到保護規則（PDB），無法確認工作能不能移走；不會 cordon、驅逐或重啟",
    "workloads_unknown": "查不到這台 Node 的 Pod 清單，工作狀態未知；不會 cordon、驅逐或重啟",
    "kubernetes_query_failed": "Kubernetes API 查詢失敗，無法完成前置檢查；不會 cordon、驅逐或重啟",
    "preflight_query_failed": "前置檢查的 Kubernetes API 查詢失敗；沒有 cordon、驅逐或重啟",
}
# One line per kind in the dialog's summary: "3 個 Pod：保護規則不允許移走".
MOVE_SUMMARY = {
    "virtual_machine_running": "虛擬機要先關閉",
    "no_node_with_required_device": "其他 Node 沒有需要的裝置（例如 GPU）",
    "no_node_matches_placement": "不能在其他 Node 執行",
    "disruption_budget_blocks_eviction": "保護規則（PDB）不允許移走",
    "multiple_disruption_budgets": "被多個保護規則（PDB）管理",
    "unmanaged_pod": "沒有控制器，趕走後不會重建",
}
QUERY_TEXT = {
    "pods": "Pod 清單（pods list）",
    "node": "Node（nodes get）",
    "nodes": "Node 清單（nodes list）",
    "events": "Node 事件（events list）",
    "poddisruptionbudgets": "保護規則（poddisruptionbudgets list）",
    "persistentvolumeclaims": "PVC（persistentvolumeclaims get）",
    "persistentvolumes": "PV（persistentvolumes get）",
}
STEP_TEXT = {
    "precheck": "前置檢查", "cordon": "cordon", "drain": "drain", "wait_replacements": "等待工作在其他節點重建",
    "reboot": "SSH 重啟", "wait_ready": "等待開機與健康檢查", "uncordon": "uncordon",
}


def api_error_text(item: Dict[str, Any]) -> str:
    """'Pod 清單（pods list）查詢失敗：HTTP 403 Forbidden', kept apart from SSH failures."""
    if item.get("api_status") is None and not item.get("query"):
        return ""
    what = QUERY_TEXT.get(item.get("query"), "Kubernetes API")
    status = item.get("api_status")
    return clean_text(
        f"{what}查詢失敗：HTTP {status if status is not None else '?'} {item.get('api_reason') or ''}", 160
    ).strip()


def _affected_work_warning(items: List[Dict[str, Any]]) -> Dict[str, str]:
    """The dialog's reminder; a Pod without a controller is deleted by the drain, not moved."""
    stays = lambda w: w.get("drain_exempt") or w.get("owner_kind") == "DaemonSet"  # noqa: E731
    if any(not w.get("owner_kind") and not stays(w) for w in items):
        text = ("下列使用者工作負載會被終止：有控制器的會在其他節點重建，沒有控制器的會直接消失；"
                "請先通知使用者並確認 checkpoint 存在持久儲存")
    else:
        text = "下列使用者工作負載會被終止並在其他節點重建；請先通知使用者並確認 checkpoint 存在持久儲存"
    if any(w.get("action") for w in items):
        text = "依表中計畫中斷工作，請先通知使用者並確認已持久保存資料。停止的 Notebook 與 VM 需手動啟動。"
    return {"code": "affected_work", "text": text}


def _resume_unhealthy_text(host: Dict[str, Any], reason: Any = None) -> str:
    """Why the record cannot be cleared yet: host unreachable, Node not Ready, or another check."""
    if host.get("status") != "OK":
        return "SSH 連不到主機，看下面的結果"
    if "node_conditions_unhealthy" in (host.get("causes") or []):
        return "主機連得上，但 Node 還沒回到 Ready，看下面的結果"
    if host.get("causes"):
        return "主機檢查沒有通過，看下面的結果"
    # The cards below are all green here, so the text has to name what failed.
    return "主機檢查正常，但重啟後驗證沒有通過：" + (clean_text(reason, 300) or "執行器沒有回報原因")


def blocker_text(b: Dict[str, Any]) -> str:
    text = PREFLIGHT_TEXT.get(b.get("reason"), b.get("reason") or "未知原因")
    if b.get("target"):
        text += f"：{b['target']}"
    volumes = b.get("volumes") or []
    if volumes:
        more = f" 等 {len(volumes)} 個" if len(volumes) > 4 else ""
        text += f"（{clean_text('、'.join(volumes[:4]), 120)}{more}）"
    details = [api_error_text(b)]
    if b.get("ssh_target"):
        details.append(f"SSH {clean_text(b['ssh_target'], 80)}，Node InternalIP {clean_text(b.get('node_ip'), 60) or '未知'}")
    if b.get("detail"):
        details.append(clean_text(b["detail"], 120))
    details = [d for d in details if d]
    return text + (f"（{'；'.join(details)}）" if details else "")


def _maintenance_text(raw: Any) -> str:
    """The node's kubeflow-mcp/maintenance record: left by an earlier run, not this one."""
    text = "已有 kubeflow-mcp 維護流程未完成，請先在 node-maintenance 處理"
    try:
        state = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        state = None
    if not isinstance(state, dict):
        return text
    parts = [f"stage={clean_text(state.get('stage'), 40)}",
             f"operation {clean_text(state.get('operation_id'), 40)[:8]}"]
    if state.get("restore_schedulable") is not None:
        parts.append("原本可排程" if state["restore_schedulable"] else "原本已 cordon")
    if state.get("lease_expires_at") == 0:
        parts.append("上一輪已失敗結束")
    return ("已有 kubeflow-mcp 維護紀錄（" + "，".join(parts) + "），是先前的執行留下的；"
            "請先在 node-maintenance 用 repair.node_resume 處理")
EXECUTOR_ERRORS = {
    "executor_error": "執行器發生異常，請核對任務與維護紀錄，勿重送",
    "history_unavailable": "無法寫入任務紀錄，請確認執行器磁碟和權限",
    "review_required": "請更新 Dashboard 並重新確認工作清單",
    "node_not_allowed": "這台 Node 不在重啟執行器的允許清單（--allow-node）",
    "busy": "重啟執行器正在處理另一台 Node",
    "preflight_failed": "重啟執行器的前置檢查失敗",
    "reason_and_user_required": "缺少原因或操作者",
    "invalid_approved_workload_uids": "受影響工作負載清單格式錯誤",
    "invalid_acknowledged_local_data_uids": "同意遺失暫存資料的工作不在受影響清單內",
    "check_busy": "另一個主機檢查正在進行，請稍候再試",
    "unknown_op": "執行器還是舊版，不支援這個功能，請管理員更新執行器",
    "host_check_failed": "主機檢查沒有完成",
    "resume_plan_failed": "無法檢查維護紀錄",
    "resume_failed": "沒有清除維護紀錄",
    "confirmation_required": "缺少確認",
    "invalid_operation_id": "維護紀錄編號格式錯誤",
}
RESUME_TEXT = {
    "no_managed_maintenance": "這台 Node 沒有維護紀錄，可能已經清除了",
    "maintenance_record_changed": "維護紀錄和你剛才看到的不同，請重新打開視窗檢查",
    "maintenance_operation_lease_still_active": "維護流程可能還在進行，要等它結束或到期",
    "confirmation_and_healthy_node_required": "主機或 Node 還沒恢復正常，所以沒有清除",
    "another_node_operation_running": "執行器正在處理另一個操作",
    "kubernetes_api_error": "Kubernetes API 查詢失敗",
}


def _local_data(
    live: Optional[Dict[str, Any]], work: Dict[str, Any], acknowledged: Optional[List[str]]
) -> List[Dict[str, Any]]:
    """Pods with node-local data, for the dialog's "我已知悉" step: from the executor's
    preflight, or in the dry-run from the collector's list (same node_ops rules)."""
    accepted = set(acknowledged or [])
    rows: List[Dict[str, Any]] = []
    if live is not None:
        for b in live.get("blockers") or []:
            if b.get("reason") == "node_local_or_ephemeral_data" and b.get("uid"):
                rows.append({"uid": b["uid"], "target": b.get("target"), "volumes": b.get("volumes") or [],
                             "acknowledgeable": b.get("acknowledgeable") is True, "acknowledged": False})
        for b in live.get("acknowledged_local_data") or []:
            rows.append({"uid": b.get("uid"), "target": b.get("target"), "volumes": b.get("volumes") or [],
                         "acknowledgeable": True, "acknowledged": True})
        return rows
    for w in work.get("items") or []:
        if w.get("local_volumes"):
            ok = w.get("local_acknowledgeable") is True
            rows.append({"uid": w["uid"], "target": f"{w['namespace']}/{w['name']}",
                         "volumes": w["local_volumes"], "acknowledgeable": ok,
                         "acknowledged": ok and w["uid"] in accepted})
    return rows


def _impact(work: Dict[str, Any]) -> List[str]:
    """Plain lines for the dialog: what the action will interrupt."""
    if not work["known"]:
        return [work.get("detail") or "無法確認這台 Node 上的工作；請當作有使用者工作處理"]
    items = work["items"]
    if not items:
        return ["這台 Node 上沒有使用者工作"]
    stays = [w for w in items if w.get("drain_exempt") or w.get("owner_kind") == "DaemonSet"]
    # Nothing recreates a Pod without a controller: evicting it deletes it for good.
    gone = [w for w in items if w not in stays and not w.get("owner_kind")]
    stops = [w for w in items if w.get("action") in ("stop_notebook", "stop_vm")]
    moved = sum(w.get("action", "evict") == "evict" and w not in stays + gone for w in items)
    lines = []
    if stops:
        lines.append(f"{len(stops)} 個工作將停止，未儲存的資料會遺失。維護後請手動啟動 Notebook 或還原 VM Always。")
    if moved:
        lines.append(f"{moved} 個工作會被驅逐，在其他 Node 重建；正在跑的程式會中斷，沒存到持久儲存的內容會遺失")
    if gone:
        lines.append(f"{len(gone)} 個沒有控制器的 Pod 被趕走後不會重建，會直接消失")
    if stays:
        lines.append(f"{len(stays)} 個 DaemonSet Pod 不會被驅逐，會跟著關機／重開機中斷，開機後自行恢復")
    gpus = sum(w.get("gpus") or 0 for w in items)
    if gpus:
        lines.append(f"共占用 {gpus} 張 GPU 的工作會中斷")
    return lines


def _age_seconds(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return (_now() - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return None


class PowerOperations:
    """Plans and (dry-)runs power-on / shutdown / reboot; one active operation per node."""

    def __init__(
        self,
        state: Callable[[], Dict[str, Any]],
        bmc: Dict[str, BmcEntry],
        audit: AuditLog,
        step_seconds: float = 0.8,
        hostname: Optional[str] = None,
        executor: Any = None,
        poll_seconds: float = 2.0,
        executor_wait: float = 1800.0,
        workloads: Any = None,
    ):
        self._state = state
        # The collector's workloads.json: which user work each Node runs, for the dry-run.
        self.workloads = workloads
        self.bmc = bmc
        self.audit = audit
        self.executor = executor
        self.step_seconds = step_seconds
        self.poll_seconds = poll_seconds
        self.executor_wait = executor_wait
        self.hostname = (hostname or socket.gethostname()).split(".")[0]
        self._lock = threading.Lock()
        self._ops: Dict[str, Dict[str, Any]] = {}
        self._order: Deque[str] = deque(maxlen=50)
        self._last_jobs: List[Dict[str, Any]] = []

    def mode_for(self, action: str) -> str:
        return SSH_MODE if self.executor is not None and action == "reboot" else POWER_MODE

    @property
    def modes(self) -> Dict[str, str]:
        return {action: self.mode_for(action) for action in ACTIONS}

    def plan(
        self, node_name: str, action: str, acknowledged: Optional[List[str]] = None, user: Any = _NO_VIEWER
    ) -> Dict[str, Any]:
        """Blockers stop the operation; warnings must be read in the confirmation dialog.
        user is who is asking: None (opened with the terminal token, no login) cannot run a real
        reboot, because the executor refuses work without an operator."""
        mode = self.mode_for(action)
        blockers: List[Dict[str, str]] = []
        warnings: List[Dict[str, str]] = []
        state = self._state()
        report = state.get("report")
        bmc = self.bmc.get(node_name)
        disruptive = action in ("shutdown", "reboot")
        node = None
        if not report or report.get("error"):
            blockers.append({"code": "no_current_report", "text": "沒有可用的健診結果，無法確認節點狀態"})
        else:
            age = _age_seconds(report.get("generated_at"))
            limit = max(STALE_REPORT_SECONDS, 3 * (state.get("interval_seconds") or 60))
            if age is None or age > limit:
                blockers.append({"code": "report_stale", "text": "健診結果過舊，請先「立即檢查」"})
            node = next((n for n in report.get("nodes", []) if n["name"] == node_name), None)
            if node is None:
                blockers.append({"code": "node_not_in_report", "text": "最新健診沒有這台 Node"})
        if node is not None:
            ready = node.get("ready")
            if disruptive and CONTROL_PLANE_ROLES & set(node.get("roles") or []):
                blockers.append(
                    {"code": "control_plane", "text": "control-plane 節點不支援由平台關機或重啟，請依叢集維護程序處理"}
                )
            if disruptive and node_name.split(".")[0] == self.hostname:
                blockers.append(
                    {"code": "hosts_dashboard", "text": "這台主機執行監控平台本身，不能由平台關機或重啟"}
                )
            if node.get("maintenance"):
                blockers.append(
                    {"code": "maintenance_in_progress", "text": _maintenance_text(node["maintenance"])}
                )
            if action == "power_on" and ready == "True":
                blockers.append({"code": "already_running", "text": "Node 已是 Ready，不需要開機"})
            if disruptive and ready != "True":
                warnings.append(
                    {"code": "node_not_ready", "text": f"Node 目前 Ready={ready}，drain 可能無法完成，實際執行時可能要直接透過 BMC 處理"}
                )
            if disruptive:
                down = [
                    n["name"]
                    for n in report.get("nodes", [])
                    if n["name"] != node_name and n.get("ready") != "True"
                ]
                if down:
                    blockers.append(
                        {"code": "other_node_down", "text": f"其他節點未 Ready（{', '.join(down)}），一次只維護一台"}
                    )
                if (node.get("gpu") or {}).get("gpu_node"):
                    warnings.append(
                        {"code": "gpu_workloads", "text": "GPU 節點：訓練工作會被中斷，請先確認 checkpoint 與使用者通知"}
                    )
        live = None
        # What the action interrupts: the executor's live preflight, or the collector's list.
        work: Dict[str, Any] = {"source": None, "generated_at": None, "known": True, "items": []}
        if mode == SSH_MODE:
            work = {"source": "executor", "generated_at": _now().isoformat(), "known": False, "items": [],
                    "status": "not_checked",
                    "detail": "前面的阻擋條件成立，這次沒有向執行器查詢工作清單；處理完重新打開視窗才會即時查詢"}
            if not blockers:
                failure: Dict[str, Any] = {}
                live = self._preflight(node_name, blockers, warnings, acknowledged, failure)
                if live is not None and live.get("workloads_known", True):
                    work.update(known=True, items=live.get("affected_work") or [], status="ok", detail=None)
                else:
                    work.update(status="query_failed",
                                detail="工作清單查詢失敗" + (f"（{failure['text']}）" if failure.get("text") else "")
                                + "，請當作有使用者工作處理")
        elif disruptive:
            work = self._snapshot_work(node_name, warnings, acknowledged)
        # Added after the live preflight so the dialog still lists the work on the Node.
        if mode == SSH_MODE and user is None:
            blockers.append(dict(OPERATOR_REQUIRED))
        if mode != SSH_MODE and bmc is None:
            if action == "reboot":
                warnings.append({"code": "bmc_not_configured", "text": "未設定 BMC：只能走 node-maintenance 的 SSH reboot"})
            else:
                blockers.append({"code": "bmc_not_configured", "text": "未設定 BMC 位址，無法進行頻外電源控制"})
        steps = (
            [{"id": i, "text": t.format(node=node_name), "status": "pending"} for i, t in _SSH_STEPS]
            if mode == SSH_MODE
            else _steps(action, node_name, bmc)
        )
        return {
            "node": node_name,
            "action": action,
            "action_label": ACTIONS[action],
            "mode": mode,
            "bmc_configured": bmc is not None,
            "blockers": blockers,
            "warnings": warnings,
            "steps": steps,
            "live": live,
            "work": work,
            "impact": _impact(work) if disruptive else [],
            "local_data": _local_data(live, work, acknowledged) if disruptive else [],
        }

    def _ask(self, request: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """One executor call; failures become (status, {"error", "detail"}) in plain words."""
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        if self.executor is None:
            return 503, {"error": "executor_unavailable", "detail": "沒有設定執行器"}
        try:
            response = self.executor.call(request)
        except ExecutorError as exc:
            return 502, {"error": "executor_unavailable", "detail": str(exc)}
        if response.get("ok"):
            return 200, response
        error = response.get("error") or "unknown"
        failure = response.get("failure") if isinstance(response.get("failure"), dict) else {}
        reason = response.get("detail")
        why = api_error_text(failure) or RESUME_TEXT.get(reason) or clean_text(reason, 120)
        text = EXECUTOR_ERRORS.get(error, error)
        return 409, {"error": "executor_refused", "code": error, "detail": f"{text}：{why}" if why else text}

    def host_check(self, node_name: str, user: Optional[str]) -> Tuple[int, Dict[str, Any]]:
        """Read-only host services and GPU, probed over SSH by the executor."""
        status, body = self._ask({"op": "host_check", "node": node_name, "user": user})
        self.audit.record(
            user=user, node=node_name, event="host_check",
            result="ok" if status == 200 else "failed", detail=body.get("detail"),
        )
        return status, {"node": node_name, "host": body["host"]} if status == 200 else body

    def resume_plan(self, node_name: str, user: Any = _NO_VIEWER) -> Tuple[int, Dict[str, Any]]:
        status, body = self._ask({"op": "resume_plan", "node": node_name})
        if status != 200:
            return status, body
        plan = body["resume"]
        blockers = []
        if plan.get("lease_active"):
            blockers.append("維護流程可能還在進行，要等它結束或到期")
        if not plan.get("healthy"):
            blockers.append(_resume_unhealthy_text(plan.get("host") or {}, plan.get("reason")))
        if user is None:
            blockers.append(OPERATOR_REQUIRED["text"])
        return 200, {"node": node_name, **plan, "blockers": blockers}

    def resume(
        self, node_name: str, user: Optional[str], reason: Any, confirm: Any, operation_id: Any
    ) -> Tuple[int, Dict[str, Any]]:
        """Clear the maintenance record the admin reviewed (operation_id)."""
        reason_text = audit_text(reason, REASON_MAX)
        if confirm is not True:
            return 400, {"error": "confirmation_required"}
        if len(reason_text) < REASON_MIN:
            return 400, {"error": "reason_required", "detail": f"請填寫至少 {REASON_MIN} 個字的原因"}
        with self._lock:
            if any(op["node"] == node_name and op["status"] == "running" for op in self._ops.values()):
                return 409, {"error": "operation_in_progress"}
        status, body = self._ask({
            "op": "resume", "node": node_name, "user": user, "reason": reason_text,
            "confirm": True, "operation_id": operation_id,
        })
        if status == 502:
            # The executor may still be working after a timeout: never claim nothing happened.
            body["detail"] += "。不確定是否已經清除，請重新整理後確認"
        self.audit.record(
            user=user, node=node_name, event="maintenance_resume", reason=reason_text,
            result="ok" if status == 200 else "failed", detail=body.get("detail"),
            operation_id=clean_text(operation_id, 64) or None,
        )
        if status != 200:
            return status, body
        with self._lock:
            # The node card shows the latest run; after recovery its failure is history.
            latest = next((self._ops[i] for i in self._order if i in self._ops and self._ops[i]["node"] == node_name), None)
            if latest and latest["status"] == "failed":
                latest["resolved"] = {"at": _now().isoformat(), "user": user}
        return 200, {"node": node_name, "result": body.get("result"), "actions": body.get("actions") or []}

    def _snapshot_work(
        self, node_name: str, warnings: List[Dict[str, str]], acknowledged: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """The dry-run's view of the Node: the collector's list, or unknown when it is missing."""
        from kubeflow_mcp.node_health.notebooks import STALE_SNAPSHOT_SECONDS

        snapshot = None
        if self.workloads is not None:
            try:
                snapshot = self.workloads.snapshot()
            except (OSError, ValueError):
                snapshot = None
        node_work = (snapshot or {}).get("node_work")
        age = _age_seconds((snapshot or {}).get("generated_at"))
        if node_work is None or age is None or age > STALE_SNAPSHOT_SECONDS:
            warnings.append({
                "code": "workloads_unreviewed",
                "text": "沒有最新的工作清單（收集器每 5 分鐘更新），無法確認這台 Node 上有哪些工作；請自行確認並通知相關使用者",
            })
            return {"source": "collector", "generated_at": (snapshot or {}).get("generated_at"),
                    "known": False, "items": []}
        items = node_work.get(node_name) or []
        if items:
            warnings.append(_affected_work_warning(items))
        accepted = set(acknowledged or [])
        blocked = [
            f"{w['namespace']}/{w['name']}" for w in items
            if not w.get("owner_kind")
            or (w.get("local_volumes") and not (w.get("local_acknowledgeable") and w["uid"] in accepted))
        ]
        if blocked:
            warnings.append({
                "code": "would_block_live",
                "text": "實際執行時前置檢查會擋下（本機資料或沒有控制器）：" + "、".join(blocked[:10])
                + (f" 等 {len(blocked)} 個" if len(blocked) > 10 else ""),
            })
        pdb = [f"{w['namespace']}/{w['name']}（PDB {w['pdb']}）" for w in items if w.get("pdb")]
        if pdb:
            warnings.append({
                "code": "pdb_blocks_drain",
                "text": "PDB 目前不允許中斷，實際執行時 drain 會卡住直到逾時：" + "、".join(pdb[:10]),
            })
        return {"source": "collector", "generated_at": snapshot["generated_at"], "known": True,
                "items": items, "would_block": blocked, "pdb_blocked": pdb}

    def _preflight(
        self,
        node_name: str,
        blockers: List[Dict[str, Any]],
        warnings: List[Dict[str, str]],
        acknowledged: Optional[List[str]] = None,
        failure: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The executor's read-only node-maintenance preflight (Kubernetes API + SSH).
        failure receives why it could not run, for the work list's "unknown" note."""
        failure = failure if failure is not None else {}
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        try:
            response = self.executor.call({
                "op": "preflight", "node": node_name, "acknowledged_local_data_uids": acknowledged or [],
            })
        except ExecutorError as exc:
            blockers.append({"code": "executor_unavailable", "text": str(exc)})
            failure["text"] = str(exc)
            return None
        if not response.get("ok"):
            error = response.get("error") or "unknown"
            text = EXECUTOR_ERRORS.get(error, error)
            info = response.get("failure") if isinstance(response.get("failure"), dict) else {}
            api = api_error_text(info)
            if api:
                text += f"（{node_name}：{api}；沒有 cordon、驅逐或重啟）"
            elif response.get("detail"):
                text += f"（{clean_text(response['detail'], 120)}）"
            blocker = {"code": f"executor_{error}", "text": text}
            if info:
                blocker.update(failed_step=info.get("failed_step") or "precheck",
                               query=info.get("query"), api_status=info.get("api_status"))
            blockers.append(blocker)
            failure["text"] = api or clean_text(response.get("detail"), 120) or text
            return None
        live = response.get("preflight") or {}
        if live.get("eligible") is not True and not live.get("blockers"):
            blockers.append({"code": "invalid_preflight", "text": "執行器未確認可安全操作，請重新預檢"})
        for b in live.get("blockers") or []:
            text = blocker_text(b)
            if b.get("reason") == "workloads_unknown":
                failure["text"] = api_error_text(b)
            blocker = {"code": f"preflight_{b.get('reason')}", "text": text}
            if b.get("reason") in MOVE_SUMMARY:
                # The dialog lists these under 還要處理: consent to losing data does not help.
                blocker.update(summary=MOVE_SUMMARY[b["reason"]], reason=b["reason"], target=b.get("target"))
                if b.get("detail"):
                    blocker["detail"] = clean_text(b["detail"], 120)
            if b.get("uid"):
                # The dialog may offer "我已知悉" for scratch data; hostPath never qualifies.
                blocker.update(uid=b["uid"], acknowledgeable=b.get("acknowledgeable") is True)
            blockers.append(blocker)
        if live.get("affected_work"):
            warnings.append(_affected_work_warning(live["affected_work"]))
        return live

    def start(
        self,
        node_name: str,
        action: str,
        user: Optional[str],
        reason: Any,
        confirm: Any,
        checkpoint: Any = False,
        notified: Any = False,
        approved: Any = None,
        acknowledged: Any = None,
        review_id: Any = None,
    ) -> Tuple[int, Dict[str, Any]]:
        reason_text = audit_text(reason, REASON_MAX)
        if confirm != node_name:
            return 400, {"error": "confirmation_mismatch", "detail": "請輸入完整的 Node 名稱確認"}
        if len(reason_text) < REASON_MIN:
            return 400, {"error": "reason_required", "detail": f"請填寫至少 {REASON_MIN} 個字的原因"}
        mode = self.mode_for(action)
        approved = approved if isinstance(approved, list) else []
        if not all(isinstance(u, str) for u in approved):
            return 400, {"error": "invalid_approved_workload_uids"}
        acknowledged = acknowledged if isinstance(acknowledged, list) else []
        # Scratch data can only be waved through for work the admin also reviewed.
        if not all(isinstance(u, str) for u in acknowledged) or set(acknowledged) - set(approved):
            return 400, {"error": "invalid_acknowledged_local_data_uids"}
        plan = self.plan(node_name, action, acknowledged, user)
        base = {"user": user, "node": node_name, "action": action, "mode": mode, "reason": reason_text}
        if plan["blockers"]:
            self.audit.record(
                **base, event="power_rejected", result="blocked", failed_step="precheck",
                detail="；".join(b["text"] for b in plan["blockers"]),
            )
            return 409, {"error": "blocked", "plan": plan}
        live = plan.get("live") or {}
        if live.get("require_review") and (not review_id or review_id != live.get("review_id")):
            return 409, {"error": "workloads_changed", "plan": plan}
        work = plan["work"]
        if action in ("shutdown", "reboot"):
            affected = {w["uid"] for w in work["items"]}
            if affected - set(approved):
                # The admin approves what the dialog showed; new work needs a fresh review.
                return 409, {"error": "workloads_changed", "plan": plan}
            # Work on the Node, or no list to tell: the users must have been told first.
            if (affected or not work["known"]) and not (checkpoint is True and notified is True):
                return 400, {"error": "ack_required", "plan": plan}
        with self._lock:
            if any(
                op["node"] == node_name and op["status"] == "running" for op in self._ops.values()
            ):
                return 409, {"error": "operation_in_progress"}
            op_id = f"op-{_now():%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
            op = {
                "id": op_id,
                **base,
                "ip": (live.get("node_info") or {}).get("ip"),
                "action_label": ACTIONS[action],
                "status": "running",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "warnings": plan["warnings"],
                "steps": plan["steps"],
                "result": None,
                "work_count": len(work["items"]),
                "acknowledged_local_data": [d["target"] for d in plan["local_data"] if d["acknowledged"]],
                # Dry-run only: where the real run would stop, from the collector's list.
                "simulate": {"would_block": work.get("would_block") or [],
                             "pdb_blocked": work.get("pdb_blocked") or []},
            }
            self._ops[op_id] = op
            self._order.appendleft(op_id)
            for old in set(self._ops) - set(self._order):
                if self._ops[old]["status"] != "running":
                    del self._ops[old]
        self.audit.record(
            **base, event="power_started", op_id=op_id, result="running",
            work_count=len(work["items"]), notified=notified is True, checkpoint=checkpoint is True,
            acknowledged_local_data=[d["target"] for d in plan["local_data"] if d["acknowledged"]] or None,
        )
        if mode == SSH_MODE:
            request = {
                "op": "reboot", "node": node_name, "user": user, "reason": reason_text,
                "op_id": op_id, "review_id": live.get("review_id"),
                "checkpoint": checkpoint is True, "notified": notified is True,
                "approved_workload_uids": approved,
                "acknowledged_local_data_uids": acknowledged,
            }
            target, args = self._run_executor, (op_id, request)
        else:
            target, args = self._run, (op_id,)
        threading.Thread(target=target, args=args, name=f"power-{op_id}", daemon=True).start()
        return 202, self.get(op_id)

    def _finish(self, op_id: str, status: str, result: str, **extra: Any) -> None:
        op = self._ops[op_id]
        with self._lock:
            op["status"] = status
            op["result"] = result
            op["finished_at"] = op.get("finished_at") or _now().isoformat()
            failed = extra.get("failed_step")
            if failed:
                op["failed_step"] = failed
            for step in op["steps"]:
                if failed and step["id"] == failed and step["status"] not in ("manual", "timeout"):
                    step["status"] = "failed"
                elif step["status"] == "running":
                    step["status"] = "done" if status == "succeeded" else "failed"
        self.audit.record(
            user=op["user"], node=op["node"], action=op["action"], mode=op["mode"],
            event="power_finished", op_id=op_id, result=status, detail=result, **extra,
        )

    def _mark_stage(self, op_id: str, stage: str) -> None:
        with self._lock:
            steps = self._ops[op_id]["steps"]
            index = next((i for i, s in enumerate(steps) if s["id"] == stage), None)
            if index is None:
                return
            for i, step in enumerate(steps):
                step["status"] = "done" if i < index else ("running" if i == index else "pending")

    def _run_executor(self, op_id: str, request: Dict[str, Any]) -> None:
        """Hand the reboot to the executor and mirror its progress until it finishes."""
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        self._mark_stage(op_id, "precheck")
        try:
            response = self.executor.call(request)
        except ExecutorError as exc:
            self._finish(op_id, "failed", f"送出結果未知，請先核對執行器紀錄，勿重送。{exc}", failed_step="precheck")
            return
        if not response.get("ok"):
            error = response.get("error") or "unknown"
            self._finish(op_id, "failed", f"{request['node']}：{EXECUTOR_ERRORS.get(error, error)}",
                         failed_step="precheck")
            return
        job_id = response["job"]["id"]
        with self._lock:
            self._ops[op_id]["executor_job"] = job_id
        deadline = time.monotonic() + self.executor_wait
        misses = 0
        while True:
            time.sleep(self.poll_seconds)
            try:
                reply = self.executor.call({"op": "status", "job": job_id})
                misses = 0
            except ExecutorError:
                reply, misses = {}, misses + 1
            job = reply.get("job") if reply.get("ok") else None
            if job:
                if job.get("steps"):
                    with self._lock:
                        self._ops[op_id].update(self._job_fields(job))
                else:
                    self._mark_stage(op_id, job.get("stage") or "precheck")
                if job.get("status") != "running":
                    break
            if misses > 30 or time.monotonic() > deadline:
                self._finish(
                    op_id, "failed",
                    f"無法取得執行器狀態（job {job_id}）；請查看 journalctl -u kubeflow-node-power 與 Node 狀態",
                    executor_job=job_id,
                )
                return
        if job["status"] == "succeeded":
            with self._lock:
                for step in self._ops[op_id]["steps"]:
                    step["status"] = "done"
            self._finish(op_id, "succeeded", self._success(job), executor_job=job_id)
            return
        text, step, info = self._failure(job)
        self._finish(op_id, "failed", text, executor_job=job_id, failed_step=step,
                     api_status=info.get("api_status"), query=info.get("query"))

    @staticmethod
    def _job_fields(job):
        return {k: job[k] for k in ("steps", "stage", "updated_at", "started_at", "finished_at",
                                    "timed_out", "manual", "ip", "events", "command_at", "ssh_exit",
                                    "stopped", "storage_error", "timeout_seconds", "resolved") if k in job}

    @staticmethod
    def _success(job):
        restore = job["result"].get("restore_schedulable")
        ending = "，已恢復排程" if restore else "，保留原有 cordon" if restore is False else ""
        return "已重啟並驗證：新的 boot ID、Node Ready、健康檢查通過" + ending

    @staticmethod
    def _failure(job):
        outcome = job.get("result") or {}
        info = outcome.get("failure") if isinstance(outcome.get("failure"), dict) else {}
        node = info.get("target") or job["node"]
        step = info.get("failed_step") or job.get("stage") or "precheck"
        reasons = [blocker_text(b) for b in outcome.get("blockers") or []]
        detail = api_error_text(info) or clean_text(outcome.get("reason"), 200) or "未知原因"
        if detail.startswith("Reboot/health verification timed out"):
            detail = "主機或服務未在維護期限內通過驗證"
        if outcome.get("reason") == "preflight_blocked" and reasons:
            detail = "前置檢查不通過：" + "；".join(r for r in reasons if r)
        elif outcome.get("reason") == "preflight_query_failed":
            detail = f"{PREFLIGHT_TEXT['preflight_query_failed']}（{detail}）"
        if info.get("retained") is False and outcome.get("recovery_tool"):
            detail += "。無法確認 cordon 與維護紀錄，請立即人工核對，不要重送指令"
        elif outcome.get("recovery_tool"):
            restore = info.get("restore_schedulable")
            detail += ("。Node 保持 cordon，kubeflow-mcp/maintenance 紀錄已保留"
                       + (f"（stage={info['maintenance_stage']}）" if info.get("maintenance_stage") else "")
                       + ("，恢復時會 uncordon" if restore is True else "，原本就已 cordon，恢復時會保持" if restore is False else "")
                       + "；請在 node-maintenance 用 repair.node_resume 恢復")
        return f"{node} 在「{STEP_TEXT.get(step, step)}」失敗：{detail}", step, info

    def _run(self, op_id: str) -> None:
        """Dry-run: mark each step simulated, stopping where the real run would stop."""
        op = self._ops[op_id]
        simulate = op.get("simulate") or {}
        if simulate.get("would_block"):
            fail_at = "precheck"
            failure = ("模擬結果：實際執行時前置檢查會擋下，不會 cordon（"
                       + "、".join(simulate["would_block"][:5]) + "）")
        elif simulate.get("pdb_blocked"):
            fail_at = "drain"
            failure = ("模擬結果：drain 會被 PDB 擋住（" + "、".join(simulate["pdb_blocked"][:5])
                       + "）；實際執行會等到逾時、不重開機，Node 保持 cordon，需用 repair.node_resume 恢復")
        else:
            fail_at, failure = None, None
        try:
            for step in op["steps"]:
                with self._lock:
                    step["status"] = "running"
                time.sleep(self.step_seconds)
                with self._lock:
                    step["status"] = "failed" if step["id"] == fail_at else "simulated"
                if step["id"] == fail_at:
                    break
            if fail_at:
                status, result = "failed", failure + "。沒有送出任何指令"
            else:
                status, result = "succeeded", "模擬完成：沒有對 Kubernetes、主機或 BMC 送出任何指令"
        except Exception as exc:  # report, never crash the web process
            status, result = "failed", f"{type(exc).__name__}: {exc}"[:200]
        with self._lock:
            op["status"] = status
            op["result"] = result
            op["finished_at"] = _now().isoformat()
        self.audit.record(
            user=op["user"], node=op["node"], action=op["action"], mode=op["mode"],
            event="power_finished", op_id=op_id, result=status, detail=result,
        )

    def get(self, op_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            op = self._ops.get(op_id)
            return json.loads(json.dumps(op)) if op else None

    def recent(self) -> List[Dict[str, Any]]:
        from kubeflow_mcp.node_health.power_executor import ExecutorError

        with self._lock:
            rows = json.loads(json.dumps(self._ops))
        if self.executor:
            try:
                response = self.executor.call({"op": "history"})
            except ExecutorError:
                response = {}
            with self._lock:
                if response.get("ok"):
                    self._last_jobs = response.get("jobs", [])
                jobs = self._last_jobs
            if not response.get("ok"):
                for row in rows.values():
                    if row["mode"] == SSH_MODE and row["status"] == "running":
                        row["stale"] = True
            for job in jobs:
                key = job.get("op_id") or job["id"]
                row = rows.setdefault(key, {})
                if not response.get("ok") and row.get("finished_at"):
                    continue
                row["stale"] = not response.get("ok") and job["status"] == "running"
                row.update(id=key, mode=SSH_MODE, action="reboot", action_label="重啟",
                           node=job["node"], user=job["user"], status=job["status"],
                           executor_job=job["id"], result=None, **self._job_fields(job))
                if job["status"] == "succeeded":
                    row["result"] = self._success(job)
                elif job["status"] == "failed":
                    row["result"], row["failed_step"], _ = self._failure(job)
        return sorted(rows.values(), key=lambda row: row.get("started_at") or row.get("finished_at") or "", reverse=True)[:50]
