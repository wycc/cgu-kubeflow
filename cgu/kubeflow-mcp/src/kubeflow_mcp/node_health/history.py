from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from kubeflow_mcp.node_health.report import SCHEMA_VERSION, render_markdown

_REPORT_ID_RE = re.compile(r"^\d{8}T\d{6}Z(?:-\d+)?$")


def atomic_write(path: Path, text: str, mode: Optional[int] = None) -> None:
    """Replace ``path`` atomically. mkstemp creates 0600 files; ``mode`` widens that if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def validate_report(report: Any) -> Dict[str, Any]:
    if not isinstance(report, dict):
        raise ValueError("Report must be a JSON object")
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported report schema_version: {report.get('schema_version')}")
    if not _REPORT_ID_RE.fullmatch(str(report.get("report_id", ""))):
        raise ValueError("Report has an invalid report_id")
    for key in ("overall_status", "scope", "nodes", "summary"):
        if key not in report:
            raise ValueError(f"Report is missing {key}")
    return report


class ReportStore:
    """Report history on a local directory or mounted PVC.

    Layout: ``history/YYYY/MM/<report_id>.json`` (+ ``.md``), plus
    ``latest.json``/``latest.md`` for the newest full-scope report.
    """

    def __init__(self, root: str, file_mode: Optional[int] = None):
        self.root = Path(root).expanduser()
        # The root-run collector shares history with the web user through group read access.
        self.file_mode = file_mode

    def _path(self, report_id: str) -> Path:
        return self.root / "history" / report_id[:4] / report_id[4:6] / f"{report_id}.json"

    def save(self, report: Dict[str, Any]) -> Path:
        validate_report(report)
        base = report["report_id"]
        suffix = 1
        while self._path(report["report_id"]).exists():
            report["report_id"] = f"{base}-{suffix}"
            suffix += 1
        path = self._path(report["report_id"])
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        markdown = render_markdown(report)
        atomic_write(path, text, self.file_mode)
        atomic_write(path.with_suffix(".md"), markdown, self.file_mode)
        latest = self.latest()
        if report["scope"]["full"] and (latest is None or latest["report_id"] <= report["report_id"]):
            atomic_write(self.root / "latest.json", text, self.file_mode)
            atomic_write(self.root / "latest.md", markdown, self.file_mode)
        return path

    def report_ids(self) -> List[str]:
        history = self.root / "history"
        if not history.exists():
            return []
        return sorted(p.stem for p in history.glob("*/*/*.json") if _REPORT_ID_RE.fullmatch(p.stem))

    def load(self, ref: str) -> Dict[str, Any]:
        """Load by report id, ``latest`` or a file path."""
        if ref == "latest":
            path = self.root / "latest.json"
        elif _REPORT_ID_RE.fullmatch(ref):
            path = self._path(ref)
        else:
            path = Path(ref).expanduser()
        with open(path, encoding="utf-8") as stream:
            return validate_report(json.load(stream))

    def latest(self) -> Optional[Dict[str, Any]]:
        try:
            return self.load("latest")
        except FileNotFoundError:
            return None

    def list(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = []
        for report_id in reversed(self.report_ids()):
            report = self.load(report_id)
            rows.append(
                {
                    "report_id": report_id,
                    "generated_at": report["generated_at"],
                    "mode": report["source"]["mode"],
                    "scope": "full" if report["scope"]["full"] else ",".join(report["scope"]["nodes"]),
                    "overall_status": report["overall_status"],
                    "summary": {
                        k: report["summary"].get(k) for k in ("nodes_total", "warning", "critical")
                    },
                    "error": (report.get("error") or {}).get("reason"),
                }
            )
            if len(rows) >= limit:
                break
        return rows

    def previous_full(self, before: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Newest successful full-scope report older than ``before``."""
        for report_id in reversed(self.report_ids()):
            if before is not None and report_id >= before:
                continue
            report = self.load(report_id)
            if report["scope"]["full"] and not report.get("error"):
                return report
        return None

    def prune(self, retention_days: int, now: Optional[datetime] = None) -> List[str]:
        if retention_days <= 0:
            return []
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
        cutoff_id = cutoff.strftime("%Y%m%dT%H%M%SZ")
        removed = []
        for report_id in self.report_ids():
            if report_id >= cutoff_id:
                break
            path = self._path(report_id)
            path.unlink(missing_ok=True)
            path.with_suffix(".md").unlink(missing_ok=True)
            removed.append(report_id)
        return removed
