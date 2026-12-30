"""Optional local HTTPS test using nginx, Chromium and a mock SSH session."""

import contextlib
import http.client
import ssl
import json
import socket
import subprocess
import threading
import time
from pathlib import Path

from browser_reboot import Source
from kubeflow_mcp.node_health import terminal, web
from kubeflow_mcp.node_health.history import ReportStore
from kubeflow_mcp.node_health.management import AuditLog
from test_node_health_deploy import _installer
from test_node_health_management import ADMIN, SECRET, cluster
from test_terminal import CONFIG


def test_browser_terminal(tmp_path, monkeypatch):
    installer = _installer()
    port = installer.free_port("127.0.0.1", 43200)
    origin = f"https://127.0.0.1:{port}"
    path = tmp_path / "terminal.json"
    path.write_text(json.dumps(dict(CONFIG, origin=origin)))
    monkeypatch.setenv("NODE_HEALTH_TERMINAL_CONFIG", str(path))
    received = []

    @contextlib.contextmanager
    def fake(ip, key, login, command, port):
        assert port == 22
        left, right = socket.socketpair()
        with left, right:
            right.sendall(b"Mock session ready\r\n")
            yield left.fileno()
            right.settimeout(2)
            received.append((login, command, right.recv(1024)))

    monkeypatch.setattr(terminal, "ssh_pty", fake)
    monkeypatch.setattr(terminal, "resize", lambda *args: None)
    source = Source(cluster(("cp", "True"), ("worker", "False")))
    tools = web.AdminTools.build(source, audit=AuditLog(str(tmp_path / "audit")))
    app = web.serve(source, ReportStore(str(tmp_path)), "127.0.0.1", 0, None, SECRET, ADMIN, admin=tools)
    meta = dict(root=str(tmp_path), host="127.0.0.1", https_port=port, backend_port=app.server_port,
                admin_user=ADMIN)
    (tmp_path / "tmp").mkdir()
    (tmp_path / "nginx.conf").write_text(installer.nginx_config(meta, SECRET, "team"))
    passwd = installer.run(["openssl", "passwd", "-apr1", "-stdin"], data="browser-test").stdout
    (tmp_path / "htpasswd").write_text(f"{ADMIN}:{passwd}team:{passwd}")
    installer.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                   "-days", "1", "-keyout", str(tmp_path / "server.key"), "-out", str(tmp_path / "server.crt")])
    proxy = subprocess.Popen(["nginx", "-c", str(tmp_path / "nginx.conf"), "-p", str(tmp_path),
                              "-g", "daemon off;"])
    threading.Thread(target=app.serve_forever, daemon=True).start()
    try:
        # Directly verify the actual nginx response, including WWW-Authenticate.
        for _ in range(50):
            if (tmp_path / "nginx.pid").exists():
                break
            time.sleep(.05)
        tls = ssl.create_default_context(cafile=str(tmp_path / "server.crt"))
        for path in ("/api/terminal/socket", "/api/terminal/ticket", "/api/admin", "/"):
            conn = http.client.HTTPSConnection("localhost", port, context=tls, timeout=4)
            conn.request("GET", path, headers={"Connection": "Upgrade", "Upgrade": "websocket",
                         "Origin": origin, "X-Node-Health-User": ADMIN})
            resp = conn.getresponse()
            if path == "/api/terminal/socket":
                assert resp.status == 403 and not resp.getheader("WWW-Authenticate")
            else:
                assert resp.status == 401 and resp.getheader("WWW-Authenticate")
            conn.close()
        subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), origin, ADMIN], check=True, timeout=35)
        for _ in range(30):
            if received:
                break
            time.sleep(.1)
        assert received == [("alice", [], b"hello")]
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)
        app.shutdown()
        app.server_close()
