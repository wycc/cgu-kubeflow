from __future__ import annotations

import socket
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from kubeflow_mcp.node_health.evaluate import HealthConfig

SCHEMA_VERSION = 1
STATUS_LABEL = {
    "healthy": "🟢 正常",
    "warning": "🟡 警告",
    "critical": "🔴 異常",
    "unknown": "⚪ 無法判斷",
}
SEVERITY_LABEL = {"critical": "🔴 critical", "warning": "🟡 warning", "info": "ℹ️ info"}


def report_id_for(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _finding_key(finding: Dict[str, Any]) -> Tuple[str, str]:
    return (finding.get("node") or "", finding["code"])


def all_findings(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    findings = list(report.get("cluster_findings", []))
    for node in report.get("nodes", []):
        findings.extend(node["findings"])
    return findings


def compare_reports(old: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """Diff two reports by (node, finding code) and node status.

    If either report covers only some nodes, the diff is limited to nodes both
    reports checked so a single-node check never looks like other nodes recovered.
    """
    full = old["scope"]["full"] and new["scope"]["full"]
    old_nodes = {n["name"]: n for n in old.get("nodes", [])}
    new_nodes = {n["name"]: n for n in new.get("nodes", [])}
    shared = set(old_nodes) & set(new_nodes)

    def in_scope(finding: Dict[str, Any]) -> bool:
        return full or finding.get("node") in shared

    old_findings = {_finding_key(f): f for f in all_findings(old) if in_scope(f)}
    new_findings = {_finding_key(f): f for f in all_findings(new) if in_scope(f)}
    status_changes = [
        {"node": name, "from": old_nodes[name]["status"], "to": new_nodes[name]["status"]}
        for name in sorted(shared)
        if old_nodes[name]["status"] != new_nodes[name]["status"]
    ]
    gpu_changes = []
    for name in sorted(shared):
        before = old_nodes[name]["gpu"]
        after = new_nodes[name]["gpu"]
        if (before["capacity"], before["allocatable"]) != (after["capacity"], after["allocatable"]):
            gpu_changes.append(
                {
                    "node": name,
                    "capacity": [before["capacity"], after["capacity"]],
                    "allocatable": [before["allocatable"], after["allocatable"]],
                }
            )
    return {
        "previous_report_id": old["report_id"],
        "current_report_id": new["report_id"],
        "scope": "full" if full else "shared_nodes_only",
        "overall_status": {"from": old["overall_status"], "to": new["overall_status"]},
        "new_findings": [new_findings[k] for k in sorted(set(new_findings) - set(old_findings))],
        "resolved_findings": [
            old_findings[k] for k in sorted(set(old_findings) - set(new_findings))
        ],
        "persisting_findings": [
            new_findings[k] for k in sorted(set(new_findings) & set(old_findings))
        ],
        "node_status_changes": status_changes,
        "gpu_changes": gpu_changes,
        "nodes_added": sorted(set(new_nodes) - set(old_nodes)) if full else [],
        "nodes_removed": sorted(set(old_nodes) - set(new_nodes)) if full else [],
    }


def build_report(
    snapshot: Dict[str, Any],
    evaluation: Dict[str, Any],
    config: HealthConfig,
    node_names: Optional[List[str]] = None,
    mode: str = "manual",
    now: Optional[datetime] = None,
    previous: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    nodes = evaluation["nodes"]
    findings = list(evaluation["cluster_findings"])
    for node in nodes:
        findings.extend(node["findings"])
    counts = {status: 0 for status in ("healthy", "warning", "critical")}
    for node in nodes:
        counts[node["status"]] += 1
    gpu_nodes = [n["gpu"] for n in nodes if n["gpu"]["gpu_node"]]
    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_id": report_id_for(now),
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "collected_at": snapshot["collected_at"],
        "source": {"mode": mode, "host": socket.gethostname()},
        "scope": {"full": not node_names, "nodes": sorted(node_names) if node_names else None},
        "policy": "diagnosis_only: this report never cordons, drains, reboots or repairs",
        "overall_status": evaluation["overall_status"],
        "incomplete": bool(snapshot["error"] or snapshot["data_gaps"]),
        "error": snapshot["error"],
        "data_gaps": snapshot["data_gaps"],
        "config": {
            "sources": config.sources,
            "gpu_resource": config.gpu_resource,
            "strict": config.strict,
            "thresholds": config.thresholds,
        },
        "summary": {
            "nodes_total": len(nodes),
            **counts,
            "gpu": {
                "gpu_nodes": len(gpu_nodes),
                # None means no GPU node has an expected count configured.
                "expected_total": sum(g["expected"] for g in gpu_nodes if g["expected"] is not None)
                if any(g["expected"] is not None for g in gpu_nodes)
                else None,
                "capacity_total": sum(g["capacity"] or 0 for g in gpu_nodes),
                "allocatable_total": sum(g["allocatable"] or 0 for g in gpu_nodes),
            },
            "findings_by_severity": {
                severity: sum(1 for f in findings if f["severity"] == severity)
                for severity in ("critical", "warning", "info")
            },
        },
        "cluster_findings": evaluation["cluster_findings"],
        "cluster_suspected_causes": evaluation["cluster_suspected_causes"],
        "cluster_recommendations": evaluation["cluster_recommendations"],
        "nodes": nodes,
        "comparison": None,
    }
    if previous is not None and not snapshot["error"]:
        report["comparison"] = compare_reports(previous, report)
    return report


def _or_unset(value: Any, unset: str = "未設定") -> str:
    return unset if value is None else str(value)


def _gpu_cell(gpu: Dict[str, Any]) -> str:
    if not gpu["gpu_node"]:
        return "—"
    expected = "未設定" if gpu["expected"] is None else str(gpu["expected"])
    values = [gpu["capacity"], gpu["allocatable"]]
    cell = " / ".join([expected] + ["?" if v is None else str(v) for v in values])
    return cell + "（舊值）" if gpu.get("stale") else cell


def _plugin_cell(gpu: Dict[str, Any]) -> str:
    if not gpu["gpu_node"]:
        return "—"
    pods = gpu["device_plugin"]
    if pods is None:
        return "無法讀取"
    if not pods:
        return "缺少"
    return "Ready" if any(p["ready"] for p in pods) else "Not Ready"


def _escape(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def confidence_label(confidence: float) -> str:
    """Words instead of a percentage: the numbers are per-rule heuristics, not probabilities."""
    if confidence >= 0.75:
        return "較可能"
    if confidence >= 0.6:
        return "可能"
    return "證據不足，僅供參考"


def _pod_usage_text(pod: Dict[str, Any], code: str) -> str:
    if code == "high_cpu_usage":
        amount = f"{pod['usage']:.1f} 核"
    else:
        amount = f"{pod['usage'] / 1024**3:.1f} GiB"
    share = f"，佔節點 {pod['share_of_node']:.0%}" if pod.get("share_of_node") is not None else ""
    return f"{pod['namespace']}/{pod['name']}：{amount}{share}"


def _finding_lines(findings: List[Dict[str, Any]]) -> List[str]:
    lines = []
    for f in findings:
        lines.append(f"- {SEVERITY_LABEL[f['severity']]} `{f['code']}`：{_escape(f['message'])}")
        for pod in f["evidence"].get("top_pods") or []:
            lines.append(f"  - {_escape(_pod_usage_text(pod, f['code']))}")
    return lines


def _diagnosis_lines(causes: List[Dict[str, Any]], recs: List[Dict[str, Any]]) -> List[str]:
    lines = []
    if causes:
        lines.append("推測原因（解讀，非已證實；可能程度為規則經驗值，未經統計校準）：")
        lines += [
            f"- `{c['cause']}`（{confidence_label(c['confidence'])}）：{c['description']}"
            for c in causes
        ]
    if recs:
        lines.append("")
        lines.append("建議（不會自動執行）：")
        lines += [
            f"- {r['detail']}" + (f"（skill: `{r['skill']}`）" if r["skill"] else "") for r in recs
        ]
    return lines


def _comparison_lines(comparison: Optional[Dict[str, Any]]) -> List[str]:
    if comparison is None:
        return ["沒有可比較的上一份完整報告。"]
    status = comparison["overall_status"]
    lines = [
        f"比較對象：`{comparison['previous_report_id']}`（範圍：{comparison['scope']}）",
        f"整體狀態：{STATUS_LABEL[status['from']]} → {STATUS_LABEL[status['to']]}",
        "",
    ]
    for key, title in (
        ("new_findings", "新出現的問題"),
        ("resolved_findings", "已恢復的問題"),
        ("persisting_findings", "持續存在的問題"),
    ):
        items = comparison[key]
        lines.append(f"**{title}（{len(items)}）**")
        lines += [f"- `{f.get('node') or 'cluster'}` `{f['code']}`：{f['message']}" for f in items]
        lines.append("")
    for change in comparison["node_status_changes"]:
        lines.append(
            f"- 狀態變化 `{change['node']}`：{STATUS_LABEL[change['from']]} → "
            f"{STATUS_LABEL[change['to']]}"
        )
    for change in comparison["gpu_changes"]:
        lines.append(
            f"- GPU 變化 `{change['node']}`：capacity {change['capacity'][0]} → "
            f"{change['capacity'][1]}，allocatable {change['allocatable'][0]} → "
            f"{change['allocatable'][1]}"
        )
    if comparison["nodes_added"]:
        lines.append(f"- 新增 Node：{', '.join(comparison['nodes_added'])}")
    if comparison["nodes_removed"]:
        lines.append(f"- 消失的 Node：{', '.join(comparison['nodes_removed'])}")
    return lines


def render_markdown(report: Dict[str, Any]) -> str:
    summary = report["summary"]
    scope = "全部 Node" if report["scope"]["full"] else ", ".join(report["scope"]["nodes"])
    lines = [
        f"# Node 健診報告 {report['report_id']}",
        "",
        f"- 產生時間：{report['generated_at']}（{report['source']['mode']}，"
        f"{report['source']['host']}）",
        f"- 範圍：{scope}",
        f"- 整體狀態：**{STATUS_LABEL[report['overall_status']]}**"
        + ("（資料不完整）" if report["incomplete"] else ""),
        "- 本報告只做診斷，未執行任何修復。",
        "",
    ]
    if report["error"]:
        error = report["error"]
        lines += [
            "## 健診失敗",
            "",
            f"- 原因：`{error['reason']}`（來源：{error['source']}）",
            f"- 細節：{_escape(error.get('detail'))}",
            "- Node 狀態未知，不可解讀為正常或異常。",
            "",
        ]
        return "\n".join(lines)
    gpu = summary["gpu"]
    severity = summary["findings_by_severity"]
    lines += [
        "## 摘要",
        "",
        "| 項目 | 數值 |",
        "|---|---|",
        f"| Node 總數 | {summary['nodes_total']} |",
        f"| 正常 / 警告 / 異常 | {summary['healthy']} / {summary['warning']} / "
        f"{summary['critical']} |",
        f"| GPU Node | {gpu['gpu_nodes']} |",
        f"| GPU 預期 / capacity / allocatable | {_or_unset(gpu['expected_total'])} / "
        f"{gpu['capacity_total']} / {gpu['allocatable_total']} |",
        f"| 問題 critical / warning / info | {severity['critical']} / {severity['warning']} / "
        f"{severity['info']} |",
        "",
    ]
    # Healthy nodes can still carry info findings (e.g. a single high-usage sample).
    attention = [n for n in report["nodes"] if n["status"] != "healthy" or n["findings"]]
    if report["cluster_findings"] or attention:
        lines += ["## 需要注意", ""]
    if report["cluster_findings"]:
        lines += ["### 叢集層級", ""]
        lines += _finding_lines(report["cluster_findings"])
        lines.append("")
        lines += _diagnosis_lines(
            report["cluster_suspected_causes"], report["cluster_recommendations"]
        )
        lines.append("")
    order = {"critical": 0, "warning": 1, "healthy": 2}
    for node in sorted(attention, key=lambda n: (order[n["status"]], n["name"])):
        lines += [f"### {node['name']} — {STATUS_LABEL[node['status']]}", ""]
        lines += _finding_lines(node["findings"])
        lines.append("")
        lines += _diagnosis_lines(node["suspected_causes"], node["recommendations"])
        lines.append("")
    lines += [
        "## 全部 Node",
        "",
        "| Node | 狀態 | Ready | 排程 | GPU 預期/容量/可分配 | Device Plugin | 問題數 |",
        "|---|---|---|---|---|---|---|",
    ]
    for node in report["nodes"]:
        lines.append(
            f"| {node['name']} | {STATUS_LABEL[node['status']]} | {node['ready'] or '?'} | "
            f"{'cordon' if node['unschedulable'] else '可排程'} | {_gpu_cell(node['gpu'])} | "
            f"{_plugin_cell(node['gpu'])} | {len(node['findings'])} |"
        )
    lines += ["", "## 與上次比較", ""]
    lines += _comparison_lines(report["comparison"])
    if report["data_gaps"]:
        lines += ["", "## 資料缺口", ""]
        lines += [
            f"- `{gap['source']}`：`{gap['reason']}`"
            + (f"（{_escape(gap['detail'])}）" if gap.get("detail") else "")
            for gap in report["data_gaps"]
        ]
        lines.append("")
        lines.append("資料缺口代表該部分無法判斷，不等於節點故障。")
    return "\n".join(lines) + "\n"


def render_comparison_markdown(comparison: Dict[str, Any]) -> str:
    return "\n".join(["# Node 健診歷史比較", ""] + _comparison_lines(comparison)) + "\n"


def render_summary(report: Dict[str, Any]) -> str:
    if report["error"]:
        return (
            f"node-health {report['report_id']}: UNKNOWN ({report['error']['reason']}: "
            f"{report['error'].get('detail')})"
        )
    summary = report["summary"]
    lines = [
        f"node-health {report['report_id']}: {report['overall_status'].upper()} "
        f"nodes={summary['nodes_total']} healthy={summary['healthy']} "
        f"warning={summary['warning']} critical={summary['critical']} "
        f"gpu={summary['gpu']['allocatable_total']}/{summary['gpu']['capacity_total']}"
        f"/{_or_unset(summary['gpu']['expected_total'], 'unset')} (allocatable/capacity/expected)"
        + (" incomplete" if report["incomplete"] else "")
    ]
    for finding in all_findings(report):
        if finding["severity"] != "info":
            lines.append(
                f"  [{finding['severity']}] {finding.get('node') or 'cluster'} "
                f"{finding['code']}: {finding['message']}"
            )
    return "\n".join(lines)


_HANDOFF_EVIDENCE_KEYS = (
    "reason", "condition_message", "since", "expected", "capacity", "allocatable",
    "ratio", "threshold", "consecutive_checks", "required_checks", "missing", "taints",
)


def _evidence_text(finding: Dict[str, Any]) -> str:
    evidence = finding["evidence"]
    parts = [f"{key}={evidence[key]}" for key in _HANDOFF_EVIDENCE_KEYS if evidence.get(key) is not None]
    for pod in evidence.get("pods") or []:
        parts.append(
            f"pod {pod['namespace']}/{pod['name']} ready={pod['ready']} restarts={pod['restarts']}"
            + (f" waiting={','.join(pod['waiting_reasons'])}" if pod.get("waiting_reasons") else "")
        )
    for pod in evidence.get("top_pods") or []:
        parts.append(f"top {_pod_usage_text(pod, finding['code'])}")
    return f"（{'; '.join(parts)}）"[:600] if parts else ""


HANDOFF_TIMELINE = 15


def _local_time(value: str) -> str:
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m/%d %H:%M")
    except ValueError:
        return value


def handoff_prompt(
    report: Dict[str, Any], node_name: str, events: Optional[List[Dict[str, Any]]] = None
) -> str:
    """A prompt the owner pastes into OpenCode. It carries evidence, never instructions to
    act without confirmation; node-maintenance owns the repair flow and its approvals.

    ``events`` is the live monitor's timeline (newest first); a single report only shows one
    moment, which hides a node that keeps flipping between Ready and NotReady."""
    node = next((n for n in report.get("nodes", []) if n["name"] == node_name), None)
    if node is None:
        raise KeyError(node_name)
    gpu = node["gpu"]
    lines = [
        f"請協助處理 Kubernetes 節點 {node_name}。",
        f"資料來源：Node 健診報告 {report['report_id']}（{report['generated_at']}），只做過唯讀檢查。",
        "",
        "目前狀態："
        f"{STATUS_LABEL[node['status']]}；Ready={node['ready']}；"
        f"{'已 cordon' if node['unschedulable'] else '可排程'}"
        + (
            f"；GPU 可分配/容量/預期 = {gpu['allocatable']}/{gpu['capacity']}/"
            f"{'未設定' if gpu['expected'] is None else gpu['expected']}"
            + ("（舊值）" if gpu.get("stale") else "")
            if gpu["gpu_node"]
            else ""
        ),
        "",
        "健診發現（證據）：",
    ]
    lines += [
        f"- [{f['severity']}] {f['code']}：{f['message']}{_evidence_text(f)}" for f in node["findings"]
    ] or ["- 沒有發現問題"]
    timeline = [e for e in events or [] if e.get("node") == node_name]
    if timeline:
        changes = sum(1 for e in timeline if e["kind"] == "status")
        lines += ["", f"健診收集器記錄的近期變化（狀態變化 {changes} 次，最新在前）："]
        lines += [f"- {_local_time(e['at'])} {e['text']}" for e in timeline[:HANDOFF_TIMELINE]]
    if node["suspected_causes"]:
        lines += ["", "健診推測（規則判斷，未證實）："]
        lines += [
            f"- {c['cause']}（{confidence_label(c['confidence'])}）：{c['description']}"
            for c in node["suspected_causes"]
        ]
    lines += [
        "",
        "請照這個流程：",
        f"1. 載入 node-maintenance skill，先呼叫 observe.node_diagnose(\"{node_name}\") 取得最新證據；"
        "上面的健診結果可能已過時，只當參考。回報時要看 findings.ready_history 和 history_signals，"
        "不要只看當下的 Ready 狀態。",
        "2. 回報時把 findings（證據）和 suspected_causes（推測）分開，證據不足就直說。",
        "3. 需要修復時先用 plan=true 預覽，說明會做什麼、影響和風險，等我明確同意後才執行。",
        "4. cordon、drain、reboot 和任何影響使用者工作的操作，一律先問我；不要用 kubectl 繞過 MCP 的保護。",
    ]
    return "\n".join(lines) + "\n"
