"""Long-running service split: a collector that holds cluster credentials and a web
process that only reads the collector's state file.

The collector (``watch``) runs the read-only check on an interval, writes
``state.json`` into a group-readable directory and saves a report to history every
``save_every`` seconds. The web process (``serve --state-dir``) never loads a
kubeconfig. "Check now" touches a request file the web user owns; the collector only
stats it, so root never writes into a user-controlled path.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from kubeflow_mcp.node_health.history import ReportStore, atomic_write
from kubeflow_mcp.node_health.report import compare_reports
from kubeflow_mcp.node_health.web import MANUAL_CHECK_COOLDOWN_SECONDS, LiveMonitor

STATE_FILE = "state.json"
SHARED_FILE_MODE = 0o640
_POLL_SECONDS = 1.0
_REQUEST_POLL_SECONDS = 2.0


def _mtime_ns(path: Optional[Path]) -> Optional[int]:
    if path is None:
        return None
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


class Collector:
    """Glue between LiveMonitor, the state file, report history and check requests."""

    def __init__(
        self,
        monitor: LiveMonitor,
        state_dir: str,
        store: Optional[ReportStore],
        save_every: int,
        retention_days: int,
        request_file: Optional[str] = None,
    ):
        self.monitor = monitor
        self.state_file = Path(state_dir) / STATE_FILE
        self.store = store
        self.save_every = save_every
        self.retention_days = retention_days
        self.request_file = Path(request_file).expanduser() if request_file else None
        self.last_saved = 0.0
        self.saved_report_id: Optional[str] = None
        self._stop = threading.Event()
        monitor.on_change = self.on_change

    def on_change(self, state: Dict[str, Any]) -> None:
        atomic_write(self.state_file, json.dumps(state, ensure_ascii=False), SHARED_FILE_MODE)
        report = state.get("report")
        if (
            self.store is None
            or self.save_every <= 0
            or state["checking"]
            or not report
            or report.get("error")
            or report["report_id"] == self.saved_report_id
            or time.monotonic() - self.last_saved < self.save_every
            and self.last_saved
        ):
            return
        saved = dict(report)
        previous = self.store.previous_full()
        saved["comparison"] = compare_reports(previous, saved) if previous else None
        self.store.save(saved)
        self.store.prune(self.retention_days)
        self.saved_report_id = report["report_id"]
        self.last_saved = time.monotonic()

    def watch_requests(self) -> None:
        """Run an early check when the web user touches the request file."""
        handled = _mtime_ns(self.request_file)
        while not self._stop.wait(_REQUEST_POLL_SECONDS):
            current = _mtime_ns(self.request_file)
            if current is not None and current != handled:
                handled = current
                self.monitor.request_check()

    def start_request_watcher(self) -> Optional[threading.Thread]:
        if self.request_file is None:
            return None
        thread = threading.Thread(target=self.watch_requests, name="node-health-requests", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        self.monitor.stop()


class FileStateSource:
    """Read-only view of the collector's state for the web process."""

    def __init__(self, state_dir: str, request_file: Optional[str] = None):
        self.state_file = Path(state_dir) / STATE_FILE
        self.request_file = Path(request_file).expanduser() if request_file else None
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._state: Optional[Dict[str, Any]] = None
        self._mtime: Optional[int] = None
        self._loaded_at = 0.0
        self.version = 0
        self.last_request = 0.0

    def poll(self) -> bool:
        mtime = _mtime_ns(self.state_file)
        if mtime is None or mtime == self._mtime:
            return False
        try:
            with open(self.state_file, encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError):
            return False  # mid-replace or unreadable; retry on the next poll
        with self._cond:
            self._state = data
            self._mtime = mtime
            self._loaded_at = time.time()
            self.version += 1
            self._cond.notify_all()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(_POLL_SECONDS):
            self.poll()

    def start(self) -> threading.Thread:
        self.poll()
        thread = threading.Thread(target=self._loop, name="node-health-state", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def state(self) -> Dict[str, Any]:
        with self._cond:
            if self._state is None:
                return {
                    "version": self.version,
                    "checking": False,
                    "interval_seconds": None,
                    "next_check_at": None,
                    "server_time": datetime.now(timezone.utc).isoformat(),
                    "failure": "收集器尚未產生狀態檔（服務未啟動或沒有讀取權限）",
                    "report": None,
                    "live_comparison": None,
                    "events": [],
                }
            data = dict(self._state)
            data["version"] = self.version
            data["server_time"] = datetime.now(timezone.utc).isoformat()
            interval = data.get("interval_seconds") or 60
            age = time.time() - (self._mtime or 0) / 1e9
            # A check can take a while; only flag the collector after it misses several runs.
            if age > interval * 3 + 120:
                data["failure"] = f"收集器已 {int(age)} 秒沒有更新，顯示的是舊資料"
            return data

    def wait_for_change(self, version: int, timeout: float) -> int:
        with self._cond:
            self._cond.wait_for(lambda: self.version != version or self._stop.is_set(), timeout)
            return self.version

    def request_check(self) -> bool:
        if self.request_file is None:
            return False
        with self._cond:
            checking = bool(self._state and self._state.get("checking"))
            if checking or time.monotonic() - self.last_request < MANUAL_CHECK_COOLDOWN_SECONDS:
                return False
            self.last_request = time.monotonic()
        self.request_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.request_file.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")
        return True
