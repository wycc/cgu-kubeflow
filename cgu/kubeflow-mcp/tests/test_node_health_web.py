import http.client
import json
import threading
from datetime import timedelta

import pytest

from kubeflow_mcp.node_health import web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health import NOW, FakeCustom, ReadOnlyCore, make_node, run

TOKEN = "t" * 32
COOKIE = f"{web.COOKIE_NAME}={TOKEN}"


class Checks:
    """Returns prepared reports in order, like successive live checks."""

    def __init__(self, *reports):
        self.reports = list(reports)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        item = self.reports[min(self.calls, len(self.reports)) - 1]
        if isinstance(item, Exception):
            raise item
        return item


def healthy(hours=0):
    later = NOW + timedelta(hours=hours)
    return run(ReadOnlyCore(nodes=[make_node(heartbeat=later)]), now=later)


def not_ready(hours=0):
    later = NOW + timedelta(hours=hours)
    return run(ReadOnlyCore(nodes=[make_node(ready="False", heartbeat=later)]), now=later)


def test_monitor_records_status_changes_and_recoveries():
    monitor = web.LiveMonitor(Checks(healthy(), not_ready(1), healthy(2)), 60)
    monitor.run_once()
    assert monitor.events[0]["kind"] == "check_ok"
    monitor.run_once()
    kinds = [e["kind"] for e in monitor.events]
    assert kinds[:2] == ["status", "new"]
    assert monitor.events[0]["to"] == "critical"
    monitor.run_once()
    assert {"resolved"} <= {e["kind"] for e in list(monitor.events)[:3]}
    assert monitor.state()["version"] == 6  # "checking" and "done" both notify


def test_monitor_survives_check_exceptions_and_api_outages():
    core = ReadOnlyCore()
    core.node_error = ConnectionRefusedError("refused")
    outage = run(core)
    monitor = web.LiveMonitor(Checks(healthy(), RuntimeError("boom"), outage), 60)
    monitor.run_once()
    monitor.run_once()
    assert monitor.state()["failure"].startswith("RuntimeError")
    assert monitor.report["overall_status"] == "healthy"  # last good report is kept
    monitor.run_once()
    assert monitor.events[0]["kind"] == "check_failed"
    assert monitor.state()["failure"] is None


def test_interval_has_a_floor_and_manual_checks_are_rate_limited():
    monitor = web.LiveMonitor(Checks(healthy()), 1)
    assert monitor.interval == web.MIN_INTERVAL_SECONDS
    monitor.run_once()
    assert monitor.request_check() is False  # just ran
    monitor.last_started -= web.MANUAL_CHECK_COOLDOWN_SECONDS + 1
    assert monitor.request_check() is True


def test_dashboard_refuses_non_loopback(tmp_path):
    monitor = web.LiveMonitor(Checks(healthy()), 60)
    for host in ("0.0.0.0", "192.168.1.10", "example.com"):
        with pytest.raises(ValueError):
            web.serve(monitor, ReportStore(str(tmp_path)), host, 0, TOKEN)
    with pytest.raises(ValueError):
        web.serve(monitor, ReportStore(str(tmp_path)), "127.0.0.1", 0, "short")
    assert web.is_loopback("127.0.0.1") and web.is_loopback("::1") and web.is_loopback("localhost")


@pytest.fixture
def server(tmp_path):
    store = ReportStore(str(tmp_path))
    store.save(healthy())
    monitor = web.LiveMonitor(Checks(healthy(), not_ready(1)), 60)
    monitor.run_once()
    httpd = web.serve(monitor, store, "127.0.0.1", 0, TOKEN)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, monitor, store
    monitor.stop()
    httpd.shutdown()
    httpd.server_close()


def request(httpd, method, path, host="127.0.0.1", headers=None, cookie=COOKIE):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
    base = {"Host": f"{host}:{httpd.server_port}"}
    if cookie:
        base["Cookie"] = cookie
    conn.request(method, path, headers={**base, **(headers or {})})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response, body


def test_token_is_required_and_exchanged_for_cookie(server):
    httpd, _, _ = server
    for path in ("/", "/api/live", "/api/stream", "/dashboard.js"):
        assert request(httpd, "GET", path, cookie=None)[0].status == 401
    assert request(httpd, "GET", "/api/live", cookie=f"{web.COOKIE_NAME}=wrong")[0].status == 401
    assert request(httpd, "GET", "/?token=wrong", cookie=None)[0].status == 401
    response, _ = request(httpd, "GET", f"/?token={TOKEN}", cookie=None)
    assert response.status == 303 and response.getheader("Location") == "/"
    cookie = response.getheader("Set-Cookie")
    assert cookie.startswith(COOKIE) and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    headers = {"X-Node-Health": "1"}
    assert request(httpd, "POST", "/api/check", headers=headers, cookie=None)[0].status == 403


def test_static_page_and_security_headers(server):
    httpd, _, _ = server
    response, body = request(httpd, "GET", "/")
    assert response.status == 200
    assert b"/dashboard.js" in body
    assert response.getheader("Content-Security-Policy").startswith("default-src 'self'")
    assert response.getheader("X-Frame-Options") == "DENY"
    for path in ("/dashboard.js", "/dashboard.css"):
        assert request(httpd, "GET", path)[0].status == 200


def test_live_state_and_history(server):
    httpd, _, store = server
    response, body = request(httpd, "GET", "/api/live")
    state = json.loads(body)
    assert state["report"]["overall_status"] == "healthy"
    assert state["interval_seconds"] == 60
    _, body = request(httpd, "GET", "/api/history")
    rows = json.loads(body)
    assert rows[0]["report_id"] == store.report_ids()[0]
    _, body = request(httpd, "GET", f"/api/report/{rows[0]['report_id']}")
    assert json.loads(body)["report_id"] == rows[0]["report_id"]


def test_bad_report_ids_and_unknown_paths(server):
    httpd, _, _ = server
    assert request(httpd, "GET", "/api/report/..%2f..%2fetc")[0].status == 400
    assert request(httpd, "GET", "/api/report/20990101T000000Z")[0].status == 404
    assert request(httpd, "GET", "/etc/passwd")[0].status == 404


def test_dns_rebinding_host_is_rejected(server):
    httpd, _, _ = server
    assert request(httpd, "GET", "/api/live", host="evil.example")[0].status == 403
    assert request(httpd, "GET", "/api/live", host="localhost")[0].status == 200
    assert request(httpd, "GET", "/api/live", host="[::1]")[0].status == 200


def test_manual_check_requires_custom_header_and_cooldown(server):
    httpd, monitor, _ = server
    assert request(httpd, "POST", "/api/check")[0].status == 403
    assert request(httpd, "POST", "/api/check", headers={"X-Node-Health": "1"})[0].status == 429
    monitor.last_started -= web.MANUAL_CHECK_COOLDOWN_SECONDS + 1
    assert request(httpd, "POST", "/api/check", headers={"X-Node-Health": "1"})[0].status == 202


def test_stream_pushes_state_then_updates(server):
    httpd, monitor, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
    conn.request(
        "GET", "/api/stream", headers={"Host": f"127.0.0.1:{httpd.server_port}", "Cookie": COOKIE}
    )
    response = conn.getresponse()
    assert response.getheader("Content-Type").startswith("text/event-stream")

    def next_state():
        lines = []
        while True:
            line = response.fp.readline().decode("utf-8").rstrip("\n")
            if line == "" and lines:
                break
            if line:
                lines.append(line)
        data = next(l for l in lines if l.startswith("data: "))[6:]
        return json.loads(data)

    first = next_state()
    assert first["report"]["overall_status"] == "healthy"
    threading.Thread(target=monitor.run_once).start()
    second = next_state()
    if second["checking"]:  # the "check started" notification may arrive first
        second = next_state()
    assert second["report"]["overall_status"] == "critical"
    assert second["events"][0]["kind"] == "status"
    conn.close()
