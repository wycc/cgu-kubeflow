"""Web terminal tests use a socket pair in place of SSH. No cluster or credentials."""
import base64
import contextlib
import json
import socket
import threading
import time
from unittest.mock import Mock

import pytest
import websocket
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster

from kubeflow_mcp.node_health import power_executor, terminal, web
from kubeflow_mcp.node_health.history import ReportStore
from kubeflow_mcp.node_health.management import AuditLog

ORIGIN = "https://example.test"
KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(32)).decode()
CONFIG = {"origin": ORIGIN, "control": "cp", "nodes": {
    "cp": {"ip": "192.0.2.1", "key": KEY}, "worker": {"ip": "192.0.2.2"}}}
TICKET = "/api/terminal/ticket"
WS = "/api/terminal/socket"
QUERY = "/api/terminal/query"
REQUEST = {"mode": "ssh", "login": "alice", "node": "cp"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    conf = tmp_path / "console.json"
    conf.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("NODE_HEALTH_TERMINAL_CONFIG", str(conf))
    source = FakeSource(cluster(("cp", "True"), ("worker", "True")))
    tools = web.AdminTools.build(source, audit=AuditLog(str(tmp_path / "audit")))
    httpd = web.serve(source, ReportStore(str(tmp_path)), "127.0.0.1", 0, None, SECRET, ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield httpd, tools
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_admin_only_and_diagnostic_whitelist(site):
    httpd, tools = site
    for method, path in (("POST", QUERY), ("POST", TICKET), ("GET", WS)):
        assert call(httpd, method, path, user="team")[0].status == 403
    for cmd in ["top; uname", ["top"], "kubectl exec", "sudo", "pods\nexit"]:
        assert call(httpd, "POST", QUERY, body={"node": "cp", "command": cmd})[0].status == 400
    assert not tools.audit.recent()
    for cmd in ["top", "kubectl get nodes", "gpu", "disk", "status"]:
        res, data = call(httpd, "POST", QUERY, body={"node": "cp", "command": cmd})
        assert res.status == 200 and data["lines"]
    assert len(tools.audit.recent()) == 5


def test_services_renders_executor_summary_for_admin_only(site):
    httpd, tools = site
    services = {"kubelet": {"active": True}, "containerd": {"active": False}}
    report = {"findings": {"host": {"status": "ok", "services": services}}}
    host = power_executor._host_summary(report)
    executor = Mock()
    tools.power.executor = executor
    executor.call.return_value = {"ok": True, "host": host}
    body = {"node": "worker", "command": "services"}
    assert call(httpd, "POST", QUERY, user="team", body=body)[0].status == 403
    executor.call.assert_not_called()
    response, data = call(httpd, "POST", QUERY, body=body)
    assert response.status == 200
    executor.call.assert_called_once_with({"op": "host_check", "node": "worker", "user": ADMIN})
    assert dict(line.split() for line in data["lines"][1:]) == {
        "kubelet": "active", "containerd": "inactive",
    }


@pytest.mark.parametrize(
    "host, expected",
    [
        ({"status": "ok", "services": {}}, ["主機檢查 ok", "沒有服務資料"]),
        ({"status": "ok"}, ["主機檢查 ok", "服務狀態未回報"]),
        ({"status": None, "services": []}, ["主機檢查 未回報", "服務狀態未回報"]),
        (
            {"status": "ok", "services": {"a": "false", "b": 1, "c": None, "d": {"output": "raw"}}},
            ["主機檢查 ok", "a 未回報", "b 未回報", "c 未回報", "d 未回報"],
        ),
    ],
)
def test_services_empty_or_invalid_data(host, expected):
    source = FakeSource(cluster(("worker", "True")))
    executor = Mock()
    executor.call.return_value = {"ok": True, "host": host}
    tools = web.AdminTools.build(source, executor=executor)
    status, data = terminal.diagnostic(source, tools, ADMIN, {"node": "worker", "command": "services"})
    assert status == 200
    assert [" ".join(line.split()) for line in data["lines"]] == expected


def test_services_rejects_malformed_host(site):
    httpd, tools = site
    tools.power.executor = Mock()
    tools.power.executor.call.return_value = {"ok": True, "host": None}
    response, data = call(httpd, "POST", QUERY, body={"node": "worker", "command": "services"})
    assert response.status == 502
    assert data == {"error": "主機檢查回應格式錯誤"}


def test_ssh_policy_and_pod_arguments(site):
    httpd, _ = site
    assert call(httpd, "POST", TICKET, body=REQUEST)[0].status == 403
    assert call(httpd, "GET", WS, headers={"Origin": ORIGIN})[0].status == 403

    def issue(**kwargs):
        return call(httpd, "POST", TICKET, body={**REQUEST, **kwargs}, headers={"Origin": ORIGIN})[0].status

    assert issue(node="unknown") == 403
    assert issue(node="worker") == 400
    assert issue(node="worker", key=KEY) == 200
    for login in ("nodeops", "-v", "alice@host", "u; date", ["alice"]):
        assert issue(login=login) == 400
    for pod in ("-o", "bad pod", "a..b", "a;cat", "test\n"):
        assert issue(mode="pod", namespace="system", pod=pod) == 400
    assert issue(mode="pod", namespace="kube-system", pod="a-0", container="test") == 200
    assert terminal.pod_command({"namespace": "one", "pod": "a-0.x", "container": "two"}) == [
        "kubectl", "exec", "-it", "-n", "one", "a-0.x", "-c", "two", "--", "/bin/sh",
    ]


def test_one_use_socket_and_timeout(site, monkeypatch):
    httpd, tools = site
    client, peer = socket.socketpair()
    peer.settimeout(3)

    @contextlib.contextmanager
    def fake(ip, key, login, command, port):
        assert port == 22
        assert (ip, key, login, command) == ("192.0.2.1", KEY, "alice", [])
        with client:
            yield client.fileno()

    monkeypatch.setattr(terminal, "ssh_pty", fake)
    monkeypatch.setattr(terminal, "IDLE", 0.3)
    issued, result = call(httpd, "POST", TICKET, body=REQUEST, headers={"Origin": ORIGIN})
    header = issued.getheader("Set-Cookie")
    for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Max-Age=20", "Path=/api/terminal/socket"):
        assert flag in header
    cookie = header.split(";", 1)[0]
    assert cookie.split("=")[1] not in json.dumps(result)
    token = result["ticket"]

    def connect(origin, binding=cookie, user=None):
        return websocket.create_connection(
            f"ws://127.0.0.1:{httpd.server_port}{WS}", origin=origin, timeout=4,
            header=[f"X-Node-Health-Proxy: {SECRET}"] + ([f"X-Node-Health-User: {user}"] if user else []),
            cookie=binding,
            subprotocols=[token], http_no_proxy=["127.0.0.1"],
        )

    with pytest.raises(websocket.WebSocketBadStatusException):
        connect("https://other.example")
    for invalid in (None, cookie + "wrong"):
        with pytest.raises(websocket.WebSocketBadStatusException) as error:
            connect(ORIGIN, invalid)
        assert error.value.status_code == 403
    with pytest.raises(websocket.WebSocketBadStatusException):
        connect(ORIGIN, user="team")
    with peer, contextlib.closing(connect(ORIGIN)) as ws:
        ws.send_binary(b"private-keystrokes")
        assert peer.recv(128) == b"private-keystrokes"
        peer.sendall(b"secret-output")
        assert ws.recv() == b"secret-output"
        with pytest.raises(websocket.WebSocketBadStatusException):
            connect(ORIGIN)
        assert not ws.recv()
    for _ in range(20):
        if tools.audit.recent()[0]["event"] == "terminal_close":
            break
        time.sleep(.02)
    assert tools.audit.recent()[0]["result"] == "timeout"
    log = tools.audit.path.read_text()
    assert all(item not in log for item in ("private-keystrokes", "secret-output", token, cookie.split("=")[1], KEY))


def test_fixed_login_overrides_the_browser(tmp_path):
    gateway = terminal.Terminal({**CONFIG, "login": "shared"}, AuditLog(str(tmp_path / "audit")))
    assert gateway.overview()["login"] == "shared"
    report = {"nodes": [{"name": "cp"}]}
    for extra in ({}, {"login": "alice"}, {"login": "nodeops"}, {"login": ["x"]}):
        status, result = gateway.issue(ADMIN, {"mode": "ssh", "node": "cp", **extra}, report, "b")
        assert status == 200 and gateway.pending[result["ticket"]][1]["login"] == "shared"
    for login in ("", "nodeops", "-v", "a b", ["x"]):
        with pytest.raises(ValueError):
            terminal.Terminal({**CONFIG, "login": login}, None)


def test_expired_or_cross_tab_grant(site, monkeypatch):
    httpd, _ = site
    headers = {"Origin": ORIGIN}
    response, _ = call(httpd, "POST", TICKET, body=REQUEST, headers=headers)
    other = response.getheader("Set-Cookie").split(";", 1)[0]
    monkeypatch.setattr(terminal, "TICKET_TTL", -1)
    response, result = call(httpd, "POST", TICKET, body=REQUEST, headers=headers)
    cookie = response.getheader("Set-Cookie").split(";", 1)[0]
    assert other.split("=")[0] != cookie.split("=")[0]
    for value in (other, cookie):
        resp, _ = call(httpd, "GET", WS, user=None, headers={
            **headers, "Cookie": value, "Sec-WebSocket-Protocol": result["ticket"],
        })
        assert resp.status == 403
