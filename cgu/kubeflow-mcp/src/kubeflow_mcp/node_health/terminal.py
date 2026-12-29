"""Admin diagnostic console and optional, individually authenticated OpenSSH PTYs."""

from __future__ import annotations

import base64
import collections
import contextlib
import fcntl
import ipaddress
import json
import os
import pty
import re
import secrets
import select
import struct
import subprocess
import tempfile
import termios
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from wsproto import ConnectionType, WSConnection, events
from wsproto.utilities import ProtocolError

IDLE = 900
LIFETIME = 4 * 3600
TICKET_TTL = 20
COMPONENT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
QUERIES = {
    "status": "status", "kubectl describe node": "status",
    "nodes": "nodes", "kubectl get nodes": "nodes",
    "top": "top", "kubectl top nodes": "top",
    "pods": "pods", "kubectl get pods": "pods",
    "gpu": "gpu", "disk": "disk", "services": "services",
}


def diagnostic(source, tools, user, body):
    """Map exact spellings to report views. No local shell, kubectl or user-supplied argv."""
    name, command = body.get("node"), body.get("command")
    query = QUERIES.get(command) if isinstance(command, str) else None
    if not query or not isinstance(name, str):
        return 400, {"error": "不支援這個診斷指令，請輸入 help"}
    report = source.state().get("report") or {}
    nodes = report.get("nodes") or []
    node = next((n for n in nodes if n["name"] == name), None)
    if report.get("error") or not node:
        return 409, {"error": "目前沒有這台節點的健診報告"}
    tools.audit.record(user=user, node=name, event="terminal_query", action=query)
    at = report.get("generated_at")
    lines = []
    if query == "services":
        status, result = tools.power.host_check(name, user)
        if status != 200:
            return status, {"error": "此節點的主機檢查不可用，請確認執行器支援範圍"}
        host = result.get("host") if isinstance(result, dict) else None
        if not isinstance(host, dict):
            return 502, {"error": "主機檢查回應格式錯誤"}
        host_status = host.get("status")
        if not isinstance(host_status, str) or not host_status:
            host_status = "未回報"
        lines.append("主機檢查  " + host_status)
        services = host.get("services")
        if not isinstance(services, dict):
            lines.append("服務狀態未回報")
        elif not services:
            lines.append("沒有服務資料")
        else:
            for service, active in services.items():
                state = "未回報"
                if isinstance(active, bool):
                    state = "active" if active else "inactive"
                lines.append(f"{service:<20} {state}")
        return 200, {"lines": lines}
    if query == "pods":
        data = tools.notebooks.workloads
        snapshot = (data.snapshot() if data else None) or {}
        if not snapshot or snapshot.get("error") or "node_work" not in snapshot:
            return 503, {"error": "無法讀取工作負載快照"}
        at = snapshot.get("generated_at")
        lines.append("本節點的工作快照（完整清單請登入 Kubernetes）")
        items = snapshot["node_work"].get(name) or []
        for p in items[:200]:
            lines.append(f"{p.get('phase', '?'):<12} {p['namespace']}/{p['name']}")
        if not items:
            lines.append("快照中沒有工作負載")
        if len(items) > 200:
            lines.append(f"顯示前 200 筆，共 {len(items)} 筆")
    elif query == "nodes":
        lines.append("NODE                  READY     SCHEDULING      HEALTH")
        for n in nodes:
            mode = "cordon" if n.get("unschedulable") else "enabled"
            lines.append(f"{n['name']:<22}{str(n.get('ready') or '?'):<10}{mode:<16}{n['status']}")
    elif query == "top":
        lines.append("NODE                  CPU       MEMORY")
        for n in nodes:
            usage = n["resources"].get("usage") or {}
            def ratio(key):
                v = usage.get(key + "_ratio")
                return f"{v:.1%}" if usage.get("available") and v is not None else "—"
            lines.append(f"{n['name']:<22}{ratio('cpu'):<10}{ratio('memory')}")
    elif query == "gpu":
        g = node["gpu"]
        if g.get("gpu_node"):
            lines.append(f"GPU 可分配 {g.get('allocatable')} / 容量 {g.get('capacity')}" +
                         (" （舊值）" if g.get("stale") else ""))
            for p in g.get("device_plugin") or []:
                lines.append(f"{p.get('name', 'Device plugin')}  Ready={p.get('ready')}")
        else:
            lines.append("這台節點未回報 GPU")
    elif query == "disk":
        pressure = next((c["status"] for c in node.get("conditions", [])
                         if c["type"] == "DiskPressure"), "Unknown")
        lines.append(f"DiskPressure={pressure}    查看掛載點與可用空間請登入 SSH 執行 df -h")
    else:
        lines += [f"{name}  {node['status']}  Ready={node.get('ready')}",
                  "排程已暫停" if node.get("unschedulable") else "未設定 cordon"]
        lines.extend(f"{c['type']}={c['status']}" for c in node.get("conditions", []))
        lines.extend(f"[{f['severity']}] {f['message']}" for f in node.get("findings", []))
    return 200, {"lines": lines, "at": at}


def public_key(text):
    """Only accept a single Ed25519 public key. No known_hosts patterns or options."""
    if not isinstance(text, str) or len(text) > 512:
        raise ValueError
    parts = text.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError
    blob = base64.b64decode(parts[1], validate=True)
    if len(blob) != 51 or not blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20"):
        raise ValueError
    return "ssh-ed25519 " + parts[1]


def valid_login(login):
    return (isinstance(login, str) and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", login) is not None
            and login not in ("nodeops", "kubeflow-node-power"))


def pod_command(body):
    ns, pod, container = (body.get(k, "") for k in ("namespace", "pod", "container"))
    if not all(isinstance(v, str) for v in (ns, pod, container)):
        raise ValueError
    if (not COMPONENT.fullmatch(ns) or len(pod) > 253
            or not all(COMPONENT.fullmatch(v) for v in pod.split("."))
            or (container and not COMPONENT.fullmatch(container))):
        raise ValueError
    cmd = ["kubectl", "exec", "-it", "-n", ns, pod]
    if container:
        cmd += ["-c", container]
    return [*cmd, "--", "/bin/sh"]


class Terminal:
    """Opt-in inventory. A ticket contains no remote credential and is consumed exactly once."""

    def __init__(self, config, audit):
        self.audit = audit
        self.origin = config["origin"]
        url = urlsplit(self.origin)
        if url.scheme != "https" or not url.hostname or self.origin != "https://" + url.netloc:
            raise ValueError("Expected an exact HTTPS origin")
        self.hosts = {name: (str(ipaddress.ip_address(item["ip"])),
                             public_key(item["key"]) if item.get("key") else None)
                      for name, item in config["nodes"].items()}
        self.ports = {name: item.get("port", 22) for name, item in config["nodes"].items()}
        if any(type(port) is not int or not 1 <= port <= 65535 for port in self.ports.values()):
            raise ValueError("Invalid SSH port")
        # Optional: every session signs in as this account, whatever the browser sends.
        self.login = config.get("login")
        if self.login is not None and not valid_login(self.login):
            raise ValueError("Invalid SSH login")
        self.control = config["control"]
        if self.control not in self.hosts or not self.hosts[self.control][1]:
            raise ValueError("Missing trusted Kubernetes terminal host")
        self.pending = {}
        self.starts = collections.deque()
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(8)

    @classmethod
    def configured(cls, audit):
        path = os.getenv("NODE_HEALTH_TERMINAL_CONFIG")
        if not path:
            return None
        return cls(json.loads(Path(path).read_text()), audit)

    def overview(self):
        return {"control": self.control, "nodes": list(self.hosts), "idle": IDLE,
                "login": self.login,
                "need_key": [n for n, (_, key) in self.hosts.items() if not key]}

    @staticmethod
    def cookie_name(token):
        # Per-ticket names allow independent, simultaneous tabs. Never use the full
        # subprotocol token as a cookie name or transmit it in a URL.
        return "__Secure-nhws-" + token[3:19]

    def issue(self, user, body, report, binding):
        kind, login = body.get("mode"), self.login or body.get("login")
        if kind not in ("ssh", "kube", "pod") or not valid_login(login):
            return 400, {"error": "請輸入個人的 SSH 帳號，不能使用維護服務帳號"}
        node = body.get("node") if kind == "ssh" else self.control
        if (not isinstance(node, str) or node not in self.hosts or not report or report.get("error")
                or not any(n["name"] == node for n in report["nodes"])):
            return 403, {"error": "此節點未開放 SSH"}
        ip, key = self.hosts[node]
        try:
            key = key or public_key(body.get("key"))
            cmd = pod_command(body) if kind == "pod" else []
        except (ValueError, TypeError):
            return 400, {"error": "請檢查主機公鑰或 Pod 欄位"}
        with self.lock:
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            while self.starts and self.starts[0] <= now - 60:
                self.starts.popleft()
            if len(self.starts) >= 12:
                return 429, {"error": "連線次數過多，請稍後重試"}
            self.starts.append(now)
            token = "nh-" + secrets.token_urlsafe(32)
            fields = dict(user=user, node=node, login=login, mode=kind, session=secrets.token_hex(6))
            if cmd:
                fields["target"] = body["namespace"] + "/" + body["pod"]
            self.pending[token] = (now + TICKET_TTL, fields, ip, key, cmd, binding)
        return 200, {"ticket": token}

    def upgrade(self, handler, admin_user):
        headers = handler.headers
        token = headers.get("Sec-WebSocket-Protocol", "")
        if headers.get_all("Origin") != [self.origin] or handler.path != "/api/terminal/socket":
            return handler._json(403, {"error": "forbidden"})
        if not re.fullmatch(r"nh-[A-Za-z0-9_-]{43}", token):
            return handler._json(403, {"error": "invalid_ticket"})
        try:
            cookies = SimpleCookie(headers.get("Cookie", ""))
            binding = cookies[self.cookie_name(token)].value
        except (CookieError, KeyError):
            return handler._json(403, {"error": "missing_binding"})
        with self.lock:
            ticket = self.pending.get(token)
            if (ticket and ticket[0] > time.monotonic() and ticket[1]["user"] == admin_user
                    and binding.isascii() and secrets.compare_digest(ticket[5], binding)):
                del self.pending[token]
            else:
                ticket = None
        if ticket is None:
            return handler._json(403, {"error": "invalid_ticket"})
        _, fields, ip, key, cmd, _ = ticket
        ws = WSConnection(ConnectionType.SERVER)
        try:
            ws.initiate_upgrade_connection(
                [(k.encode("ascii"), v.encode("latin1")) for k, v in headers.raw_items()],
                handler.path,
            )
            request = next(ws.events())
            if not isinstance(request, events.Request) or request.subprotocols != [token]:
                raise ValueError
            accept = ws.send(events.AcceptConnection(subprotocol=token))
        except (ValueError, ProtocolError, StopIteration):
            return handler._json(400, {"error": "bad_handshake"})
        if not self.slots.acquire(blocking=False):
            return handler._json(429, {"error": "busy"})
        result = "disconnected"
        try:
            self.audit.record(**fields, event="terminal_open")
            if not self.audit.persistent or self.audit.write_error:
                result = "audit_failed"
                return handler._json(503, {"error": result})
            handler.close_connection = True
            sock = handler.connection
            sock.settimeout(5)
            sock.sendall(accept)
            with ssh_pty(ip, key, fields["login"], cmd, self.ports[fields["node"]]) as master:
                result = relay(sock, master, ws)
        except (OSError, ProtocolError, ValueError):
            result = "disconnected"
        finally:
            self.slots.release()
            self.audit.record(**fields, event="terminal_close", result=result)


@contextlib.contextmanager
def ssh_pty(ip, key, login, command, port=22):
    # No local interactive shell, ssh config, forwarded credentials or client escape commands.
    with tempfile.TemporaryDirectory(prefix="node-ssh-") as root:
        known = Path(root) / "hosts"
        host = ip if port == 22 else f"[{ip}]:{port}"
        known.write_text(f"{host} {key}\n")
        argv = ["/usr/bin/setsid", "--ctty", "/usr/bin/ssh", "-F", "/dev/null", "-tt",
                "-o", "EscapeChar=none", "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
                "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known}",
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
                "-o", "IdentityAgent=none", "-o", "PubkeyAuthentication=yes",
                "-o", "PreferredAuthentications=publickey,keyboard-interactive,password",
                "-o", "NumberOfPasswordPrompts=1", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=2",
                "-p", str(port), "-l", login, ip, *command]
        master, slave = pty.openpty()
        try:
            # OpenSSH controls echo during authentication and forwards the normal PTY
            # settings to the remote shell once the session is established.
            try:
                resize(master, 100, 26)
                proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, cwd=root,
                                        env={"TERM": "xterm-256color", "LANG": "C.UTF-8",
                                             "HOME": root, "PATH": "/usr/bin:/bin"})
            finally:
                os.close(slave)
            try:
                os.set_blocking(master, False)
                yield master
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        finally:
            os.close(master)


def resize(master, cols, rows):
    if not (10 <= cols <= 500 and 2 <= rows <= 200):
        raise ValueError
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def relay(sock, master, ws):
    """Binary frames are PTY bytes. The only text control is a bounded window resize."""
    start = last = time.monotonic()
    queued = bytearray()
    control = ""
    while True:
        now = time.monotonic()
        if now - last >= IDLE or now - start >= LIFETIME:
            sock.sendall(ws.send(events.CloseConnection(code=1000, reason="timeout")))
            return "timeout"
        readers, writers, _ = select.select([sock, master], [master] if queued else [], [], 1)
        if writers:
            del queued[:os.write(master, queued)]
        if sock in readers:
            data = sock.recv(16384)
            if not data:
                return "disconnected"
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, events.BytesMessage):
                    queued.extend(event.data)
                    if len(queued) > 65536:
                        raise ValueError
                    last = time.monotonic()
                elif isinstance(event, events.TextMessage):
                    control += event.data
                    if len(control) > 32:
                        raise ValueError
                    if event.message_finished:
                        if not re.fullmatch(r"[0-9]{1,3}x[0-9]{1,3}", control):
                            raise ValueError
                        resize(master, *map(int, control.split("x")))
                        control = ""
                elif isinstance(event, events.Ping):
                    sock.sendall(ws.send(event.response()))
                elif isinstance(event, events.CloseConnection):
                    sock.sendall(ws.send(event.response()))
                    return "closed"
        if master in readers:
            try:
                data = os.read(master, 16384)
            except OSError:
                data = b""
            if not data:
                sock.sendall(ws.send(events.CloseConnection(code=1000, reason="exit")))
                return "exit"
            sock.sendall(ws.send(events.BytesMessage(data=data)))
