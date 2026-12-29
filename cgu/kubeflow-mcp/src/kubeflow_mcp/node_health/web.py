from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlsplit
from typing import Any, Callable, Deque, Dict, List, Optional

from kubeflow_mcp.node_health.history import ReportStore
from kubeflow_mcp.node_health.management import (
    ACTIONS,
    AuditLog,
    BmcEntry,
    PowerOperations,
    audit_text,
    clean_text,
)
from kubeflow_mcp.node_health.notebooks import (
    NAMESPACE_RE,
    NOTEBOOK_RE,
    FileWorkloadSource,
    NotebookOperations,
)
from kubeflow_mcp.node_health.opencode import (
    CLUSTER_TOOLS,
    NODE_TOOLS,
    NODE_SKILL,
    OpenCodeClient,
    OpenCodeError,
    node_prompt,
    node_tool_prompt,
    node_tools_for,
    tool_prompt,
)
from kubeflow_mcp.node_health import quick, terminal
from kubeflow_mcp.node_health.power_executor import ExecutorError
from kubeflow_mcp.node_health.report import compare_reports, handoff_prompt

MIN_INTERVAL_SECONDS = 15
MANUAL_CHECK_COOLDOWN_SECONDS = 10
STREAM_KEEPALIVE_SECONDS = 20
SESSION_COOLDOWN_SECONDS = 15
MAX_BODY_BYTES = 32 * 1024  # a reboot sends one uid per Pod on the Node
_REPORT_ID_RE = re.compile(r"^\d{8}T\d{6}Z(?:-\d+)?$")
_NODE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_NODE_PATH_RE = re.compile(r"^/api/nodes/([^/]+)/(bmc|power-plan|power|host-check|resume-plan|resume|quick)$")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
COOKIE_NAME = "node_health_token"
_STATIC = {
    "/terminal.js": ("terminal.js", "text/javascript; charset=utf-8"),
    "/terminal.css": ("terminal.css", "text/css; charset=utf-8"),
    "/xterm.js": ("xterm.js", "text/javascript; charset=utf-8"),
    "/addon-fit.js": ("addon-fit.js", "text/javascript; charset=utf-8"),
    "/xterm.css": ("xterm.css", "text/css; charset=utf-8"),
    "/": ("dashboard.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
# Inline scripts/styles are not allowed; the page only talks to this server.
_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class LiveMonitor:
    """Runs the read-only check on an interval and keeps the newest report in memory.

    Live results are not written to report history; the CronJob or `check` owns history.
    """

    def __init__(self, run_check: Callable[[], Dict[str, Any]], interval: int):
        self._run_check = run_check
        self.interval = max(interval, MIN_INTERVAL_SECONDS)
        self._cond = threading.Condition()
        self._trigger = threading.Event()
        self._stop = threading.Event()
        self.report: Optional[Dict[str, Any]] = None
        self.comparison: Optional[Dict[str, Any]] = None
        self.events: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.version = 0
        self.checking = False
        self.last_started = 0.0
        self.next_check_at: Optional[float] = None
        self.failure: Optional[str] = None
        # Called with a state snapshot after every change (the service writes it to disk).
        self.on_change: Optional[Callable[[Dict[str, Any]], None]] = None

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="node-health-live", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        self._trigger.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._trigger.wait(self.interval)
            self._trigger.clear()

    def run_once(self) -> None:
        with self._cond:
            self.checking = True
            self.last_started = time.monotonic()
            self.version += 1
            self._cond.notify_all()
        self._changed()
        try:
            report = self._run_check()
            failure = None
        except Exception as exc:  # keep the page alive; the next run may succeed
            report = None
            failure = f"{type(exc).__name__}: {exc}"[:300]
        with self._cond:
            self.checking = False
            self.failure = failure
            if report is not None:
                previous = self.report
                if previous and not previous.get("error") and not report.get("error"):
                    self.comparison = compare_reports(previous, report)
                    self._record_events(self.comparison, report)
                elif previous is None or bool(previous.get("error")) != bool(report.get("error")):
                    self._record_check_state(report)
                self.report = report
            self.next_check_at = time.time() + self.interval
            self.version += 1
            self._cond.notify_all()
        self._changed()

    def _changed(self) -> None:
        if self.on_change is None:
            return
        try:
            self.on_change(self.state())
        except Exception as exc:  # a full disk must not stop the checks
            self.failure = f"state_write_failed: {type(exc).__name__}: {exc}"[:300]

    def _record_check_state(self, report: Dict[str, Any]) -> None:
        error = report.get("error")
        self.events.appendleft(
            {
                "at": report["generated_at"],
                "kind": "check_failed" if error else "check_ok",
                "node": None,
                "text": f"健診無法執行：{error['reason']}" if error else "健診開始取得資料",
            }
        )

    def _record_events(self, comparison: Dict[str, Any], report: Dict[str, Any]) -> None:
        at = report["generated_at"]
        rows: List[Dict[str, Any]] = []
        for change in comparison["node_status_changes"]:
            rows.append(
                {
                    "at": at,
                    "kind": "status",
                    "node": change["node"],
                    "from": change["from"],
                    "to": change["to"],
                    "text": f"{change['node']} 狀態 {change['from']} → {change['to']}",
                }
            )
        for finding in comparison["new_findings"]:
            rows.append(
                {
                    "at": at,
                    "kind": "new",
                    "node": finding.get("node"),
                    "severity": finding["severity"],
                    "text": f"{finding.get('node') or 'cluster'} 新問題 {finding['code']}：{finding['message']}",
                }
            )
        for finding in comparison["resolved_findings"]:
            rows.append(
                {
                    "at": at,
                    "kind": "resolved",
                    "node": finding.get("node"),
                    "severity": finding["severity"],
                    "text": f"{finding.get('node') or 'cluster'} 已恢復 {finding['code']}",
                }
            )
        for name in comparison["nodes_added"]:
            rows.append({"at": at, "kind": "node_added", "node": name, "text": f"新增 Node {name}"})
        for name in comparison["nodes_removed"]:
            rows.append(
                {"at": at, "kind": "node_removed", "node": name, "text": f"Node {name} 消失"}
            )
        for row in reversed(rows):
            self.events.appendleft(row)

    def request_check(self) -> bool:
        with self._cond:
            if self.checking or time.monotonic() - self.last_started < MANUAL_CHECK_COOLDOWN_SECONDS:
                return False
        self._trigger.set()
        return True

    def state(self) -> Dict[str, Any]:
        with self._cond:
            return {
                "version": self.version,
                "checking": self.checking,
                "interval_seconds": self.interval,
                "next_check_at": datetime.fromtimestamp(self.next_check_at, timezone.utc).isoformat()
                if self.next_check_at
                else None,
                "server_time": _now_iso(),
                "failure": self.failure,
                "report": self.report,
                "live_comparison": self.comparison,
                "events": list(self.events),
            }

    def wait_for_change(self, version: int, timeout: float) -> int:
        with self._cond:
            self._cond.wait_for(lambda: self.version != version or self._stop.is_set(), timeout)
            return self.version


@dataclass
class AdminTools:
    """Everything only the admin login may use. Built once at startup from trusted config."""

    audit: AuditLog
    power: PowerOperations
    notebooks: NotebookOperations
    bmc: Dict[str, BmcEntry] = field(default_factory=dict)
    bmc_error: Optional[str] = None
    opencode: Optional[OpenCodeClient] = None
    opencode_error: Optional[str] = None
    executor_error: Optional[str] = None
    last_session: Dict[str, float] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        source: Any,
        bmc: Optional[Dict[str, BmcEntry]] = None,
        audit: Optional[AuditLog] = None,
        opencode: Optional[OpenCodeClient] = None,
        bmc_error: Optional[str] = None,
        opencode_error: Optional[str] = None,
        step_seconds: float = 0.8,
        executor: Any = None,
        executor_error: Optional[str] = None,
        workloads: Optional[FileWorkloadSource] = None,
    ) -> "AdminTools":
        audit = audit or AuditLog()
        bmc = bmc or {}
        power = PowerOperations(
            source.state, bmc, audit, step_seconds=step_seconds, executor=executor, workloads=workloads
        )
        notebooks = NotebookOperations(workloads, audit, executor=executor, step_seconds=step_seconds)
        return cls(audit, power, notebooks, bmc, bmc_error, opencode, opencode_error, executor_error)

    def overview(self) -> Dict[str, Any]:
        skills: Optional[List[str]] = None
        error = self.opencode_error
        if self.opencode is not None:
            try:
                skills = self.opencode.skills()
            except OpenCodeError as exc:
                error = str(exc)

        def available(skill: str) -> Optional[bool]:
            return None if skills is None else skill in skills

        executor: Dict[str, Any] = {"configured": self.power.executor is not None, "error": self.executor_error}
        if self.power.executor is not None:
            try:
                info = self.power.executor.call({"op": "info"})
                executor["allowed_nodes"] = info.get("allowed_nodes") or []
                if info.get("workload_namespaces"):
                    executor["workload_namespaces"] = info["workload_namespaces"]
            except ExecutorError as exc:
                executor["error"] = str(exc)
        return {
            "power_modes": self.power.modes,
            "executor": executor,
            "bmc": {name: {"vendor": e.vendor, "note": e.note} for name, e in self.bmc.items()},
            "bmc_error": self.bmc_error,
            "opencode": {"api": self.opencode is not None and error is None, "error": error, "skills": skills},
            "node_skill": {"name": NODE_SKILL, "available": available(NODE_SKILL)},
            "tools": [
                {k: t[k] for k in ("id", "skill", "title", "description", "params", "access", "steps", "output")}
                | {"available": available(t["skill"])}
                for t in CLUSTER_TOOLS
            ],
            # Per-Node tools; the page shows on each card those that fit (see node_tools_for).
            "node_tools": [
                {k: t[k] for k in ("id", "skill", "title", "description", "applies", "access")}
                | {"available": available(t["skill"])}
                for t in NODE_TOOLS
            ],
            "dashboard_host": self.power.hostname,
            "audit": {"persistent": self.audit.persistent, "error": self.audit.write_error},
        }


def _monitor_stops(executor, audit, job):
    # A browser disconnect must not lose the final audit entry or trigger a retry of a write.
    misses = 0
    while job.get("status") == "running":
        try:
            response = executor.call({"op": "workload_status", "id": job["id"]})
        except ExecutorError:
            response = {}
        if response.get("job"):
            job = response["job"]
            misses = 0
        else:
            misses += 1
            if misses >= 3:
                job.update(status="unknown", detail="無法讀取停止結果，請核對執行器紀錄")
                break
        if job.get("status") == "running":
            time.sleep(1)
    audit.record(event="workload_stop_finished", op_id=job["id"], user=job["user"],
                 node=job["node"], result=job["status"], detail=job.get("detail"),
                 stopped=job.get("done", []), current=job.get("current"))


def _static(name: str) -> bytes:
    return resources.files("kubeflow_mcp.node_health").joinpath("static", name).read_bytes()


def new_token() -> str:
    return secrets.token_urlsafe(24)


def make_handler(
    source: Any,
    store: ReportStore,
    token: Optional[str],
    proxy_secret: Optional[str] = None,
    admin_user: Optional[str] = None,
    opencode_url: Optional[str] = None,
    admin: Optional[AdminTools] = None,
) -> type:
    """``source`` is a LiveMonitor or a service.FileStateSource (state/wait/request_check).

    Auth: behind nginx, every request must carry the proxy secret nginx adds; standalone,
    the startup token is exchanged for a cookie. Management endpoints check the admin login
    here, not only in the page.
    """
    tools = admin or AdminTools.build(source)
    gateway = terminal.Terminal.configured(tools.audit) if proxy_secret and admin_user else None

    class Handler(BaseHTTPRequestHandler):
        server_version = "kubeflow-node-health"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _host_allowed(self) -> bool:
            # Blocks DNS rebinding: a remote page cannot reach us through a hostname it controls.
            host = (self.headers.get("Host") or "").strip()
            hostname = host[1:].split("]", 1)[0] if host.startswith("[") else host.rsplit(":", 1)[0]
            return hostname in _LOCAL_HOSTS

        def _cookie_token(self) -> str:
            try:
                morsel = SimpleCookie(self.headers.get("Cookie") or "").get(COOKIE_NAME)
            except CookieError:
                return ""
            return morsel.value if morsel else ""

        def _authorized(self) -> bool:
            # Loopback is shared by every account on the host; the token or proxy secret keeps
            # other local users from bypassing the terminal URL or the nginx login.
            if proxy_secret is not None:
                supplied = self.headers.get("X-Node-Health-Proxy") or ""
                return hmac.compare_digest(supplied, proxy_secret)
            return hmac.compare_digest(self._cookie_token(), token or "")

        def _viewer(self) -> Dict[str, Any]:
            if proxy_secret is None:
                # Standalone mode: only the person holding the terminal token gets in.
                return {"user": None, "is_admin": True}
            # Trusted only because _authorized() verified the proxy secret nginx adds.
            user = self.headers.get("X-Node-Health-User") or None
            return {"user": user, "is_admin": bool(admin_user) and user == admin_user}

        def _state(self) -> Dict[str, Any]:
            state = dict(source.state())
            viewer = self._viewer()
            state["viewer"] = viewer
            state["opencode_url"] = opencode_url if viewer["is_admin"] else None
            return state

        def _login(self, query: str) -> bool:
            """Exchange ?token= for an HttpOnly cookie and drop the token from the address bar."""
            supplied = (parse_qs(query).get("token") or [""])[0]
            if token is None or not hmac.compare_digest(supplied, token):
                return False
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header(
                "Set-Cookie", f"{COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; Path=/"
            )
            self.send_header("Content-Length", "0")
            for key, value in _SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()
            return True

        def _send(self, status: int, body: bytes, content_type: str, cache: bool = False,
                  *, cookie: Optional[str] = None) -> None:
            self.send_response(status)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache" if cache else "no-store")
            for key, value in _SECURITY_HEADERS.items():
                # xterm's DOM renderer generates styles for the measured character dimensions.
                if key == "Content-Security-Policy" and content_type.startswith("text/html") and self._viewer()["is_admin"]:
                    value += "; style-src-elem 'self' 'unsafe-inline'"
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: Any, *, cookie: Optional[str] = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8", cookie=cookie)

        def do_GET(self) -> None:
            if not self._host_allowed():
                self._json(403, {"error": "host_not_allowed"})
                return
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/" and parts.query and self._login(parts.query):
                return
            if not self._authorized():
                body = "請用啟動 serve 時終端機印出的完整網址（含 token）開啟。".encode("utf-8")
                self._send(401, body, "text/plain; charset=utf-8")
                return
            if path == "/api/terminal/socket":
                # The proxy authenticates itself above. The user is authenticated
                # by the single-use grant issued on the Basic-protected POST.
                viewer = self._viewer()
                if not gateway or (viewer["user"] and not viewer["is_admin"]):
                    self._json(403, {"error": "admin_only"})
                else:
                    gateway.upgrade(self, admin_user)
                return
            if path in _STATIC:
                name, content_type = _STATIC[path]
                self._send(200, _static(name), content_type, cache=True)
            elif path == "/api/live":
                self._json(200, self._state())
            elif path == "/api/handoff":
                self._handoff(parts.query)
            elif path == "/api/admin":
                if self._require_admin():
                    self._json(200, {**tools.overview(), "terminal": gateway.overview() if gateway else None})
            elif path == "/api/operations":
                if self._require_admin():
                    self._json(200, tools.power.recent())
            elif path == "/api/audit":
                if self._require_admin():
                    self._json(200, tools.audit.recent(100))
            elif path in ("/api/workloads", "/api/workloads/status"):
                if self._require_admin():
                    q = parse_qs(parts.query)
                    req = ({"op": "workload_status", "id": q.get("id", [""])[0]} if path.endswith("/status")
                           else {"op": "workload_plan", "node": q.get("node", [""])[0]})
                    self._workload_call(req)
            elif path == "/api/notebooks":
                if self._require_admin():
                    self._json(200, tools.notebooks.listing())
            elif path == "/api/notebooks/plan":
                if self._require_admin():
                    target = self._notebook_target(parse_qs(parts.query))
                    if target:
                        self._json(200, tools.notebooks.plan(*target))
            elif _NODE_PATH_RE.match(path) and not path.endswith(("/power", "/host-check", "/resume")):
                self._node_get(path, parts.query)
            elif path == "/api/stream":
                self._stream()
            elif path == "/api/history":
                try:
                    self._json(200, store.list(30))
                except (OSError, ValueError) as exc:
                    self._json(500, {"error": "history_unreadable", "detail": str(exc)[:200]})
            elif path.startswith("/api/report/"):
                report_id = path.rsplit("/", 1)[1]
                if not _REPORT_ID_RE.fullmatch(report_id):
                    self._json(400, {"error": "invalid_report_id"})
                    return
                try:
                    self._json(200, store.load(report_id))
                except FileNotFoundError:
                    self._json(404, {"error": "report_not_found"})
            else:
                self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            # The custom header forces a CORS preflight, so other sites cannot trigger checks.
            if (
                not self._host_allowed()
                or not self._authorized()
                or self.headers.get("X-Node-Health") != "1"
            ):
                self._json(403, {"error": "forbidden"})
                return
            path = urlsplit(self.path).path
            if path == "/api/check":
                if source.request_check():
                    self._json(202, {"status": "check_requested"})
                else:
                    self._json(429, {"status": "busy_or_too_soon"})
                return
            match = _NODE_PATH_RE.match(path)
            if path in ("/api/terminal/query", "/api/terminal/ticket"):
                handler = self._terminal
            elif path in ("/api/opencode/prompt", "/api/opencode/session"):
                handler = self._opencode
            elif path == "/api/workloads/stop":
                handler = self._workload_stop
            elif path == "/api/notebooks/stop":
                handler = self._notebook_stop
            elif path == "/api/notebooks/refresh":
                handler = self._notebook_refresh
            elif match and match.group(2) == "power":
                handler = self._power
            elif match and match.group(2) == "host-check":
                handler = self._host_check
            elif match and match.group(2) == "resume":
                handler = self._resume
            else:
                self._json(404, {"error": "not_found"})
                return
            if not self._require_admin():
                return
            body = self._read_json()
            if body is not None:
                handler(path, body)

        def _require_admin(self) -> bool:
            if self._viewer()["is_admin"]:
                return True
            self._json(403, {"error": "admin_only"})
            return False

        def _read_json(self) -> Optional[Dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self._json(413 if length > 0 else 400, {"error": "invalid_body_length"})
                return None
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "invalid_json"})
                return None
            return body

        def _node_name(self, path: str) -> Optional[str]:
            match = _NODE_PATH_RE.match(path)
            node = match.group(1) if match else ""
            if not _NODE_NAME_RE.fullmatch(node):
                self._json(400, {"error": "invalid_node_name"})
                return None
            return node

        def _terminal(self, path, body):
            user = self._viewer()["user"]
            if path == "/api/terminal/query":
                self._json(*terminal.diagnostic(source, tools, user, body))
            elif not gateway or self.headers.get_all("Origin") != [gateway.origin]:
                self._json(403, {"error": "ssh_disabled_or_origin_mismatch"})
            else:
                binding = secrets.token_urlsafe(32)
                status, result = gateway.issue(user, body, source.state().get("report"), binding)
                cookie = None
                if status == 200:
                    name = gateway.cookie_name(result["ticket"])
                    cookie = (f"{name}={binding}; Max-Age={terminal.TICKET_TTL}; "
                              "Path=/api/terminal/socket; Secure; HttpOnly; SameSite=Strict")
                self._json(status, result, cookie=cookie)

        def _workload_stop(self, path, body):
            req = {key: body.get(key) for key in
                   ("node", "selected", "confirm", "reason", "notified", "checkpoint", "scratch")}
            self._workload_call(dict(req, op="workload_stop", user=self._viewer()["user"]))

        def _workload_call(self, req):
            client = tools.power.executor
            if not client:
                self._json(503, {"error": "executor_unavailable"})
                return
            stop = req["op"] == "workload_stop"
            try:
                res = client.call(req)
            except ExecutorError:
                self._json(503, {"error": "executor_unavailable", "detail": "請先核對執行器狀態，勿重送"})
                return
            if stop:
                job = res.get("job") or {}
                tools.audit.record(event="workload_stop", user=req["user"], node=clean_text(req.get("node"), 253),
                                   reason=audit_text(req.get("reason"), 300), result="running" if res.get("ok") else "blocked",
                                   op_id=job.get("id"), detail=res.get("error"))
                if job.get("id"):
                    threading.Thread(target=_monitor_stops, args=(client, tools.audit, job), daemon=True).start()
            self._json((202 if stop else 200) if res.get("ok") else 409, res)

        def _notebook_target(self, values: Dict[str, Any]) -> Optional[tuple]:
            """(namespace, notebook) from a query string or JSON body; 400 when malformed."""
            def one(key: str) -> Any:
                value = values.get(key)
                return value[0] if isinstance(value, list) and value else value

            namespace, notebook = one("namespace"), one("notebook")
            if not (
                isinstance(namespace, str) and NAMESPACE_RE.fullmatch(namespace)
                and isinstance(notebook, str) and NOTEBOOK_RE.fullmatch(notebook)
            ):
                self._json(400, {"error": "invalid_notebook"})
                return None
            return namespace, notebook

        def _notebook_stop(self, path: str, body: Dict[str, Any]) -> None:
            target = self._notebook_target(body)
            if target is None:
                return
            status, payload = tools.notebooks.start(
                *target, self._viewer()["user"], body.get("reason"), body.get("confirm"), body.get("notified"),
            )
            self._json(status, payload)

        def _notebook_refresh(self, path: str, body: Dict[str, Any]) -> None:
            """Ask the collector to rebuild workloads.json now; the page waits for a newer one."""
            workloads = tools.notebooks.workloads
            status = workloads.request_refresh() if workloads is not None else "not_configured"
            snapshot = workloads.snapshot() if workloads is not None else None
            code = {"requested": 202, "too_soon": 429, "not_configured": 503}[status]
            self._json(code, {"status": status, "generated_at": (snapshot or {}).get("generated_at")})

        def _node_get(self, path: str, query: str) -> None:
            if not self._require_admin():
                return
            node = self._node_name(path)
            if node is None:
                return
            if path.endswith("/quick"):
                self._quick(node, (parse_qs(query).get("tool") or [""])[0])
                return
            if path.endswith("/resume-plan"):
                status, payload = tools.power.resume_plan(node, self._viewer()["user"])
                self._json(status, payload)
                return
            if path.endswith("/bmc"):
                entry = tools.bmc.get(node)
                if entry is None:
                    self._json(404, {"error": "bmc_not_configured"})
                    return
                # The target comes only from the admin's BMC file, never from the request.
                tools.audit.record(user=self._viewer()["user"], node=node, event="bmc_open", result="ok")
                self.send_response(302)
                self.send_header("Location", entry.url)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                for key, value in _SECURITY_HEADERS.items():
                    self.send_header(key, value)
                self.end_headers()
                return
            action = (parse_qs(query).get("action") or [""])[0]
            if action not in ACTIONS:
                self._json(400, {"error": "invalid_action"})
                return
            self._json(200, tools.power.plan(node, action, user=self._viewer()["user"]))

        def _quick(self, node: str, tool_id: str) -> None:
            """The instant preliminary result shown under a Node tool; reads only local data."""
            report = source.state().get("report")
            if not report or report.get("error"):
                self._json(409, {"error": "no_current_report"})
                return
            record = next((n for n in report.get("nodes") or [] if n["name"] == node), None)
            if record is None:
                self._json(404, {"error": "node_not_in_report"})
                return
            if not any(t["id"] == tool_id for t in node_tools_for(record, tools.power.hostname)):
                self._json(404, {"error": "unknown_tool"})
                return
            workloads = tools.notebooks.workloads

            def reports() -> List[Dict[str, Any]]:
                ids = store.report_ids()
                rows = [] if report.get("report_id") in ids else [report]
                for report_id in reversed(ids[-quick.HISTORY_REPORTS:]):
                    try:
                        rows.append(store.load(report_id))
                    except (OSError, ValueError):
                        continue
                return rows

            try:
                result = quick.build(
                    tool_id, node, report,
                    snapshot=lambda: workloads.snapshot() if workloads is not None else None,
                    plan=lambda: tools.power.plan(node, "reboot", user=self._viewer()["user"]),
                    reports=reports,
                )
            except Exception as exc:  # a preliminary result must never break the page
                self._json(500, {"error": "quick_failed", "detail": f"{type(exc).__name__}: {exc}"[:200]})
                return
            self._json(200, {"tool": tool_id, "node": node, **result})

        def _host_check(self, path: str, body: Dict[str, Any]) -> None:
            node = self._node_name(path)
            if node is not None:
                self._json(*tools.power.host_check(node, self._viewer()["user"]))

        def _resume(self, path: str, body: Dict[str, Any]) -> None:
            node = self._node_name(path)
            if node is not None:
                self._json(*tools.power.resume(
                    node, self._viewer()["user"], body.get("reason"), body.get("confirm"),
                    body.get("operation_id"),
                ))

        def _power(self, path: str, body: Dict[str, Any]) -> None:
            node = self._node_name(path)
            if node is None:
                return
            action = body.get("action")
            if action not in ACTIONS:
                self._json(400, {"error": "invalid_action"})
                return
            status, payload = tools.power.start(
                node, action, self._viewer()["user"], body.get("reason"), body.get("confirm"),
                checkpoint=body.get("checkpoint"), notified=body.get("notified"),
                approved=body.get("approved_workload_uids"), review_id=body.get("review_id"),
                acknowledged=body.get("acknowledged_local_data_uids"),
            )
            self._json(status, payload)

        def _opencode(self, path: str, body: Dict[str, Any]) -> None:
            """Build the prompt here; with /session also open it in OpenCode."""
            kind = body.get("kind")
            user = self._viewer()["user"]
            note = body.get("note")
            if kind == "node":
                node = body.get("node")
                if not isinstance(node, str) or not _NODE_NAME_RE.fullmatch(node):
                    self._json(400, {"error": "invalid_node_name"})
                    return
                state = source.state()
                report = state.get("report")
                if not report or report.get("error"):
                    self._json(409, {"error": "no_current_report"})
                    return
                try:
                    prompt = node_prompt(handoff_prompt(report, node, state.get("events")), note)
                except KeyError:
                    self._json(404, {"error": "node_not_in_report"})
                    return
                key, title, skill = f"node:{node}", f"AI 修復 {node}", NODE_SKILL
                meta = {"source": "node-health", "kind": "node", "node": node, "report_id": report["report_id"]}
            elif kind == "node_tool":
                node = body.get("node")
                if not isinstance(node, str) or not _NODE_NAME_RE.fullmatch(node):
                    self._json(400, {"error": "invalid_node_name"})
                    return
                report = source.state().get("report") or {}
                record = next((n for n in report.get("nodes") or [] if n["name"] == node), None)
                if record is None:
                    self._json(404, {"error": "node_not_in_report"})
                    return
                tool = next((t for t in node_tools_for(record, tools.power.hostname)
                             if t["id"] == body.get("tool")), None)
                if tool is None:
                    self._json(404, {"error": "unknown_tool"})
                    return
                prompt = node_tool_prompt(tool["id"], node, note, user, str(store.root))
                key, title, skill = f"node_tool:{tool['id']}:{node}", f"{tool['title']} {node}", tool["skill"]
                meta = {"source": "node-health", "kind": "node_tool", "tool": tool["id"], "node": node}
            elif kind == "tool":
                try:
                    prompt = tool_prompt(body.get("tool"), body.get("params"), note, user, str(store.root))
                except KeyError:
                    self._json(404, {"error": "unknown_tool"})
                    return
                except ValueError as exc:
                    self._json(400, {"error": "invalid_params", "detail": str(exc)})
                    return
                tool = next(t for t in CLUSTER_TOOLS if t["id"] == body.get("tool"))
                node = None
                key, title, skill = f"tool:{tool['id']}", tool["title"], tool["skill"]
                meta = {"source": "node-health", "kind": "tool", "tool": tool["id"]}
            else:
                self._json(400, {"error": "invalid_kind"})
                return
            if path.endswith("/prompt"):
                self._json(200, {"prompt": prompt, "skill": skill})
                return
            if tools.opencode is None:
                self._json(503, {"error": "opencode_api_unavailable", "prompt": prompt, "skill": skill})
                return
            try:
                loaded = tools.opencode.skills()
            except OpenCodeError:
                loaded = None  # create_session reports the connection problem below
            if loaded is not None and skill not in loaded:
                self._json(409, {"error": "skill_not_loaded", "skill": skill, "prompt": prompt})
                return
            now = time.monotonic()
            if now - tools.last_session.get(key, -SESSION_COOLDOWN_SECONDS) < SESSION_COOLDOWN_SECONDS:
                self._json(429, {"error": "too_soon", "prompt": prompt, "skill": skill})
                return
            tools.last_session[key] = now
            audit = {"user": user, "node": node, "event": "ai_session", "skill": skill, "title": title,
                     "note": clean_text(note, 120) or None}
            try:
                result = tools.opencode.create_session(title, prompt, meta)
            except OpenCodeError as exc:
                tools.audit.record(**audit, result="failed", detail=str(exc))
                self._json(502, {"error": "opencode_failed", "detail": str(exc), "prompt": prompt, "skill": skill})
                return
            tools.audit.record(
                **audit,
                result="ok" if result["prompt_sent"] else "prompt_not_sent",
                session_id=result["session_id"],
                detail=result["warning"],
            )
            self._json(201, {**result, "prompt": prompt, "skill": skill})

        def _handoff(self, query: str) -> None:
            if not self._viewer()["is_admin"]:
                self._json(403, {"error": "admin_only"})
                return
            node = (parse_qs(query).get("node") or [""])[0]
            if not _NODE_NAME_RE.fullmatch(node):
                self._json(400, {"error": "invalid_node_name"})
                return
            state = source.state()
            report = state.get("report")
            if not report or report.get("error"):
                self._json(409, {"error": "no_current_report"})
                return
            try:
                prompt = handoff_prompt(report, node, state.get("events"))
            except KeyError:
                self._json(404, {"error": "node_not_in_report"})
                return
            self._json(200, {"node": node, "report_id": report["report_id"], "prompt": prompt})

        def _stream(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for key, value in _SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()
            version = -1
            try:
                while True:
                    current = source.wait_for_change(version, STREAM_KEEPALIVE_SECONDS)
                    if current == version:
                        self.wfile.write(b": keepalive\n\n")
                    else:
                        version = current
                        data = json.dumps(self._state(), ensure_ascii=False)
                        self.wfile.write(f"event: state\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

    return Handler


def serve(
    source: Any,
    store: ReportStore,
    host: str,
    port: int,
    token: Optional[str],
    proxy_secret: Optional[str] = None,
    admin_user: Optional[str] = None,
    opencode_url: Optional[str] = None,
    admin: Optional[AdminTools] = None,
) -> ThreadingHTTPServer:
    if not is_loopback(host):
        raise ValueError("the dashboard only listens on loopback; use SSH or VS Code port forwarding")
    secret = proxy_secret if proxy_secret is not None else token
    if secret is None or len(secret) < 16:
        raise ValueError("token or proxy secret is too short")
    if opencode_url is not None and not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+/?", opencode_url):
        raise ValueError("opencode_url must be an http(s) origin")
    handler = make_handler(source, store, token, proxy_secret, admin_user, opencode_url, admin)
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
