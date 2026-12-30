"""Instant preliminary results for the per-Node AI tools.

When the admin presses a tool under a Node card, the page shows this right away while the
OpenCode session does the deeper reading. Everything comes from data this process already
has: the latest report, the collector's workloads.json, the reboot dry-run and the report
history. Nothing here calls the cluster or changes anything.

A result is plain text for the page: a tone, a headline, sections of lines and notes.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

HISTORY_REPORTS = 30
LIST_LIMIT = 8
STALE_WORKLOADS_SECONDS = 1800
# Namespaces whose Pods are shared platform services, not one user's work.
PLATFORM_NAMESPACES = {
    "kubeflow", "istio-system", "auth", "ldap", "cert-manager", "knative-serving", "knative-eventing",
    "kubevirt", "cdi", "kyverno", "prometheus", "nvidia-device-plugin", "kf-storage", "default",
    "guacamole", "cgu",
}
CORE_NAMESPACES = {"kubeflow", "istio-system", "auth", "ldap"}  # login and the Kubeflow UI
STATUS_TEXT = {"healthy": "正常", "warning": "警告", "critical": "異常", "unknown": "不明"}
STATUS_TONE = {"healthy": "ok", "warning": "warn", "critical": "crit"}
SEVERITY_TONE = {"critical": "crit", "warning": "warn", "info": "info"}
VERDICT_TEXT = {"likely_idle": "可能閒置", "active": "使用中", "too_new": "剛啟動", "unknown": "不明"}
# Waiting reasons that point at the Node rather than one Pod's own settings (node-repair).
NODE_LEVEL_REASONS = {"ContainerCreating", "PodInitializing", "CreateContainerError", "RunContainerError"}


def _parse(iso: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _local(iso: Optional[str]) -> str:
    when = _parse(iso)
    return when.astimezone().strftime("%m/%d %H:%M") if when else "時間不明"


def _age_text(seconds: Optional[float]) -> str:
    if seconds is None:
        return "時間不明"
    seconds = int(seconds)
    if seconds < 3600:
        return f"{max(seconds // 60, 1)} 分鐘"
    if seconds < 86400:
        return f"{seconds // 3600} 小時"
    return f"{seconds // 86400} 天"


def _age(iso: Optional[str]) -> Optional[float]:
    when = _parse(iso)
    return (datetime.now(timezone.utc) - when).total_seconds() if when else None


def _line(text: str, tone: Optional[str] = None) -> Dict[str, Any]:
    return {"text": text, "tone": tone}


def _section(title: str, lines: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return {"title": title, "lines": lines} if lines else None


def _limited(lines: List[Dict[str, Any]], total: int, unit: str = "個") -> List[Dict[str, Any]]:
    shown = lines[:LIST_LIMIT]
    if total > len(shown):
        shown.append(_line(f"…還有 {total - len(shown)} {unit}"))
    return shown


def _result(tone: str, headline: str, source: str, sections: Iterable[Optional[Dict[str, Any]]],
            notes: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "tone": tone,
        "headline": headline,
        "source": source,
        "sections": [s for s in sections if s],
        "notes": [n for n in notes or [] if n],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _report_source(report: Dict[str, Any]) -> str:
    return f"健診報告 {_local(report.get('generated_at'))}（{_age_text(_age(report.get('generated_at')))}前）"


def _workloads_source(snapshot: Dict[str, Any]) -> str:
    return f"工作清單 {_local(snapshot.get('generated_at'))}（{_age_text(_age(snapshot.get('generated_at')))}前）"


def _workloads_note(snapshot: Optional[Dict[str, Any]]) -> Optional[str]:
    if snapshot is None:
        return "收集器還沒有產生工作清單"
    age = _age(snapshot.get("generated_at"))
    if age is None or age > STALE_WORKLOADS_SECONDS:
        return f"工作清單已經 {_age_text(age)}沒更新，內容可能過時"
    return None


def _evidence_text(finding: Dict[str, Any]) -> str:
    evidence = finding.get("evidence") or {}
    extra = []
    if evidence.get("condition_message"):
        extra.append(str(evidence["condition_message"]))
    if evidence.get("since"):
        extra.append(f"自 {_local(evidence['since'])}")
    pods = evidence.get("pods") or []
    if pods:
        extra.append("、".join(f"{p.get('namespace')}/{p.get('name')}（重啟 {p.get('restarts', 0)} 次）"
                              for p in pods[:3]))
    return finding["message"] + (f"：{'；'.join(extra)}" if extra else "")


# --- 健康診斷 -------------------------------------------------------------------------


def diagnose(node: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    status = node.get("status") or "unknown"
    state = [f"Ready={node.get('ready')}"]
    if node.get("unschedulable"):
        state.append("已停止排程")
    if node.get("maintenance"):
        state.append("有未完成的維護紀錄")
    findings = sorted(node.get("findings") or [],
                      key=lambda f: {"critical": 0, "warning": 1}.get(f.get("severity"), 2))
    gpu = node.get("gpu") or {}
    gpu_lines = []
    if gpu.get("gpu_node"):
        plugin = gpu.get("device_plugin") or []
        ready = [p for p in plugin if p.get("ready")]
        expected = f"／應有 {gpu['expected']} 張" if gpu.get("expected") else ""
        gpu_lines.append(_line(f"GPU 可配置 {gpu.get('allocatable')} 張{expected}",
                               "warn" if gpu.get("expected") and gpu.get("allocatable") != gpu["expected"] else None))
        gpu_lines.append(_line(
            f"device plugin {len(ready)}/{len(plugin)} 個 Ready" if plugin else "找不到 device plugin Pod",
            None if plugin and len(ready) == len(plugin) else "warn"))
        if gpu.get("stale"):
            gpu_lines.append(_line("GPU 數量回報過時", "warn"))
    headline = f"{STATUS_TEXT.get(status, status)} · {'、'.join(state)}"
    if not findings:
        headline += " · 健診沒有發現問題"
    return _result(
        STATUS_TONE.get(status, "unknown"), headline, _report_source(report),
        [
            _section("發現（證據）", [_line(_evidence_text(f), SEVERITY_TONE.get(f.get("severity")))
                                     for f in findings]),
            _section("推測原因", [_line(f"{c.get('description') or c.get('cause')}"
                                     + (f"（信心 {round(c['confidence'] * 100)}%）" if c.get("confidence") else ""))
                                 for c in node.get("suspected_causes") or []]),
            _section("GPU", gpu_lines),
            _section("建議", [_line(r.get("detail") or r.get("action")) for r in node.get("recommendations") or []]),
        ],
        ["kubelet、container runtime 等主機服務要登入主機才看得到：按「檢查主機」，或看 AI 的分析"],
    )


# --- 卡住的 Pod ------------------------------------------------------------------------


def _pod_text(pod: Dict[str, Any], seconds_key: str, verb: str) -> str:
    reasons = "、".join(pod.get("waiting_reasons") or []) or pod.get("phase") or ""
    return (f"{pod['namespace']}/{pod['name']} · {reasons} · {verb} {_age_text(pod.get(seconds_key))}")


def stuck_pods(node_name: str, report: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    notes = [_workloads_note(snapshot)]
    if snapshot is None:
        return _result("unknown", "還沒有工作清單，無法列出卡住的 Pod", _report_source(report), [], notes)
    stuck = snapshot.get("stuck_pods")
    if stuck is None:
        # An older collector: only the user work's phase is known, not waiting reasons or deletions.
        items = [w for w in (snapshot.get("node_work") or {}).get(node_name) or []
                 if w.get("phase") not in ("Running", "Succeeded")]
        notes.append("收集器還沒更新到會記錄卡住 Pod 的版本：這裡只看得到 Pod 的階段，看不到卡在刪除中的 Pod")
        return _result(
            "warn" if items else "ok",
            f"{len(items)} 個 Pod 不在 Running" if items else "使用者工作都在 Running",
            _workloads_source(snapshot),
            [_section("不在 Running 的 Pod",
                      _limited([_line(f"{w['namespace']}/{w['name']} · {w.get('phase')}", "warn") for w in items],
                               len(items)))],
            notes,
        )
    group = stuck.get(node_name) or {}
    starting = group.get("not_starting") or {"total": 0, "items": [], "by_namespace": {}}
    deleting = group.get("terminating") or {"total": 0, "items": [], "by_namespace": {}}
    total = starting["total"] + deleting["total"]
    if not total:
        return _result("ok", "沒有卡住的 Pod（啟動或刪除超過 5 分鐘）", _workloads_source(snapshot), [],
                       notes + ["只看已排到這台的 Pod；排不上任何 Node 的 Pending Pod 不在這裡"])
    hints = []
    reasons = Counter(r for p in starting["items"] for r in p.get("waiting_reasons") or [])
    namespaces = set(starting.get("by_namespace") or {}) | set(deleting.get("by_namespace") or {})
    node = next((n for n in report.get("nodes") or [] if n["name"] == node_name), {})
    if deleting["total"] and node.get("ready") not in (None, "True"):
        hints.append(_line(f"這台 Ready={node.get('ready')}：kubelet 沒在回報，Pod 沒辦法完成刪除，"
                           "會一直卡到 Node 恢復；先處理 Node 本身", "crit"))
    elif deleting["total"]:
        hints.append(_line("有 Pod 刪除卡住：多半是 kubelet／container runtime 沒有完成清理，或卷宗卸載卡住（例如 NFS）",
                           "warn"))
    if len(namespaces) >= 2 and (deleting["total"] or set(reasons) & NODE_LEVEL_REASONS):
        hints.append(_line(f"{len(namespaces)} 個 namespace 同時卡住，比較像 Node 層級的問題，不是各自設定錯", "warn"))
    elif reasons and not set(reasons) & NODE_LEVEL_REASONS:
        hints.append(_line(f"卡在 {'、'.join(reasons)}：通常是各 Pod 自己的映像檔或程式問題"))
    parts = []
    if starting["total"]:
        parts.append(f"{starting['total']} 個啟動卡住")
    if deleting["total"]:
        parts.append(f"{deleting['total']} 個刪除卡住")
    return _result(
        "crit" if deleting["total"] or len(namespaces) >= 2 else "warn",
        "、".join(parts),
        _workloads_source(snapshot),
        [
            _section("啟動卡住", _limited([_line(_pod_text(p, "age_seconds", "已過"), "warn")
                                          for p in starting["items"]], starting["total"])),
            _section("刪除卡住", _limited([_line(_pod_text(p, "terminating_seconds", "超過期限"), "crit")
                                          for p in deleting["items"]], deleting["total"])),
            _section("初步判斷（推測）", hints),
        ],
        notes + ["原因要讀 events 與 log 才能確認，AI 會在 OpenCode 裡接著查"],
    )


# --- GPU 使用 ---------------------------------------------------------------------------


def gpu(node_name: str, snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if snapshot is None:
        return _result("unknown", "還沒有工作清單，無法列出 GPU 使用", "工作清單", [], [_workloads_note(snapshot)])
    row = next((r for r in snapshot.get("gpu_nodes") or [] if r.get("node") == node_name), None)
    holders = [h for h in snapshot.get("gpu_holders") or [] if h.get("node") == node_name]
    notebooks = [n for n in snapshot.get("notebooks") or [] if n.get("node") == node_name]
    idle = [n for n in notebooks if n.get("verdict") == "likely_idle"]
    idle_gpu = [n for n in idle if n.get("gpus")]
    if row is None:
        headline, tone = "工作清單裡沒有這台的 GPU 資料", "unknown"
    else:
        headline = f"GPU {row.get('allocatable')} 張：已配置 {row.get('allocated')}、剩 {row.get('free')}"
        tone = "warn" if idle_gpu else "ok"
        if idle_gpu:
            headline += f" · {len(idle_gpu)} 個占 GPU 的 Notebook 可能閒置"
    holder_lines = [
        _line(f"{h['namespace']}/{h.get('notebook') or h['pod']} · {h.get('gpus')} 張 · 已跑 "
              f"{h.get('running_hours') if h.get('running_hours') is not None else '?'} 小時")
        for h in holders
    ]
    idle_lines = [
        _line(f"{n['namespace']}/{n['notebook']}" + (f" · 占 {n['gpus']} 張 GPU" if n.get("gpus") else "")
              + f" · {n.get('evidence') or VERDICT_TEXT.get(n.get('verdict'), '')}",
              "warn" if n.get("gpus") else None)
        for n in sorted(idle, key=lambda n: -(n.get("gpus") or 0))
    ]
    return _result(
        tone, headline, _workloads_source(snapshot),
        [
            _section("占用 GPU 的工作", holder_lines or [_line("目前沒有工作占用這台的 GPU")]),
            _section(f"可能閒置的 Notebook（這台共 {len(notebooks)} 個）", _limited(idle_lines, len(idle))),
        ],
        [_workloads_note(snapshot)] + list(snapshot.get("notes") or []),
    )


# --- 重啟前檢查 -------------------------------------------------------------------------


def preflight(node_name: str, plan: Dict[str, Any], snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    blockers = plan.get("blockers") or []
    work = plan.get("work") or {}
    impact = list(plan.get("impact") or [])
    notes = ["這只是預覽，沒有 cordon、drain 或重啟任何東西"]
    if not work.get("known", True) and snapshot and (snapshot.get("node_work") or {}).get(node_name) is not None:
        # The executor was not asked (a blocker) or failed: the collector's list still shows who to notify.
        work = {"known": True, "source": "collector", "generated_at": snapshot.get("generated_at"),
                "items": snapshot["node_work"][node_name]}
        impact = [f"{len(work['items'])} 個工作在這台上（收集器清單，執行器這次沒有即時查詢）"]
        notes.append(_workloads_note(snapshot))
    items = work.get("items") or []
    by_ns: Dict[str, List[str]] = {}
    for w in items:
        by_ns.setdefault(w["namespace"], []).append(w["name"])
    core = sorted(ns for ns in by_ns if ns in CORE_NAMESPACES)
    users = sorted(ns for ns in by_ns if ns not in PLATFORM_NAMESPACES)
    platform = sorted(ns for ns in by_ns if ns in PLATFORM_NAMESPACES and ns not in CORE_NAMESPACES)

    def ns_line(ns: str, tone: Optional[str] = None) -> Dict[str, Any]:
        names = by_ns[ns]
        return _line(f"{ns}：{len(names)} 個（{'、'.join(names[:3])}{'…' if len(names) > 3 else ''}）", tone)

    warnings = [w for w in plan.get("warnings") or [] if w.get("code") != "affected_work"]
    if blockers:
        tone, headline = "crit", f"現在不能重啟：{len(blockers)} 個阻擋原因"
    elif not work.get("known", True):
        tone, headline = "warn", "沒有擋下，但無法確認會中斷哪些工作"
    else:
        tone = "warn" if items else "ok"
        headline = f"沒有擋下 · 會中斷 {len(items)} 個工作" if items else "沒有擋下，也沒有使用者工作"
    if core:
        headline += " · 含 Kubeflow 核心服務"
    source = ("執行器即時檢查" if work.get("source") == "executor" and work.get("status") == "ok"
              else f"工作清單 {_local(work.get('generated_at'))}" if work.get("generated_at") else "健診報告")
    return _result(
        tone, headline, source,
        [
            _section("會擋下重啟", [_line(b["text"], "crit") for b in blockers]),
            _section("要注意", [_line(w["text"], "warn") for w in warnings]),
            _section("影響", [_line(t) for t in impact]),
            _section("Kubeflow 核心服務（登入、Istio、LDAP，重啟期間會中斷）", [ns_line(ns, "crit") for ns in core]),
            _section("使用者的工作（建議先通知這些 namespace 的使用者）", [ns_line(ns, "warn") for ns in users]),
            _section("平台服務", _limited([ns_line(ns) for ns in platform], len(platform))),
        ],
        notes,
    )


# --- 健診紀錄 ---------------------------------------------------------------------------


def history(node_name: str, reports: List[Dict[str, Any]]) -> Dict[str, Any]:
    """`reports` newest first; Nodes missing from a partial-scope report are skipped."""
    rows = []
    for report in reports:
        node = next((n for n in report.get("nodes") or [] if n["name"] == node_name), None)
        if node is not None:
            rows.append((report, node))
    if not rows:
        return _result("unknown", "最近的健診報告裡沒有這台", "健診紀錄", [])
    latest_report, latest = rows[0]
    status = latest.get("status") or "unknown"
    # How long the current status has lasted.
    run = 1
    while run < len(rows) and rows[run][1].get("status") == status:
        run += 1
    since = rows[run - 1][0]
    lasted = (f"從 {_local(since.get('generated_at'))} 起（連續 {run} 份）" if run < len(rows)
              else f"最近 {run} 份都是")
    timeline = []
    previous = None
    for report, node in reversed(rows):
        if node.get("status") != previous:
            timeline.append(_line(f"{_local(report.get('generated_at'))} → {STATUS_TEXT.get(node.get('status'), node.get('status'))}",
                                  STATUS_TONE.get(node.get("status"))))
            previous = node.get("status")
    current = {f["code"]: f for f in latest.get("findings") or []}
    persisting = []
    for code, finding in current.items():
        first = 0
        while first + 1 < len(rows) and any(f["code"] == code for f in rows[first + 1][1].get("findings") or []):
            first += 1
        when = _local(rows[first][0].get("generated_at"))
        since_text = (f"看得到的 {len(rows)} 份都有（最早 {when}）" if first + 1 == len(rows) else f"從 {when} 起")
        persisting.append(_line(f"{finding['message']} · {since_text}",
                                SEVERITY_TONE.get(finding.get("severity"))))
    resolved = {}
    for report, node in rows[1:]:
        for f in node.get("findings") or []:
            if f["code"] not in current and f["code"] not in resolved:
                resolved[f["code"]] = _line(f"{f['message']} · 最後出現 {_local(report.get('generated_at'))}", "ok")
    span = f"{_local(rows[-1][0].get('generated_at'))} – {_local(latest_report.get('generated_at'))}"
    return _result(
        STATUS_TONE.get(status, "unknown"),
        f"目前{STATUS_TEXT.get(status, status)}，{lasted}",
        f"最近 {len(rows)} 份健診報告（{span}）",
        [
            _section("目前的問題", persisting),
            _section("已恢復", list(resolved.values())),
            _section("狀態變化", _limited(timeline[::-1], len(timeline), "次")),
        ],
    )


def build(
    tool_id: str,
    node_name: str,
    report: Dict[str, Any],
    snapshot: Callable[[], Optional[Dict[str, Any]]],
    plan: Callable[[], Dict[str, Any]],
    reports: Callable[[], List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Raises KeyError for an unknown tool or a Node missing from the report."""
    node = next((n for n in report.get("nodes") or [] if n["name"] == node_name), None)
    if node is None:
        raise KeyError(node_name)
    if tool_id == "node-diagnose":
        return diagnose(node, report)
    if tool_id == "node-stuck-pods":
        return stuck_pods(node_name, report, snapshot())
    if tool_id == "node-gpu":
        return gpu(node_name, snapshot())
    if tool_id == "node-preflight":
        return preflight(node_name, plan(), snapshot())
    if tool_id == "node-history":
        return history(node_name, reports())
    raise KeyError(tool_id)
