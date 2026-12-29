#!/usr/bin/env python3
"""Set up the always-on Node health dashboard on the selected host.

Run as the dashboard owner (no sudo). It writes nginx/TLS/login files and systemd user
units, and stages the root collector unit plus the exact sudo commands for an admin.

Layout:
  collector  root system service, /opt/kubeflow-node-health venv, root kubeconfig
             -> /var/lib/kubeflow-node-health/state.json + reports/
  web        user service, serve --state-dir (no cluster credentials), 127.0.0.1 only
  https      user nginx, TLS + basic auth, adds the proxy secret the web process requires
"""

from __future__ import annotations

import argparse
import json
import re
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

MARKER = "# Managed by kubeflow-mcp deploy/node-health/dashboard/install.py\n"
WEB_UNIT = "kubeflow-node-health-web.service"
HTTPS_UNIT = "kubeflow-node-health-https.service"
COLLECTOR_UNIT = "kubeflow-node-health-collector.service"
STATE_DIR = Path("/var/lib/kubeflow-node-health")
REQUEST_FILE = STATE_DIR / "requests" / "check-request"
COLLECTOR_VENV = Path("/opt/kubeflow-node-health")
# Reboot executor: own system account; runs the same root-owned venv as the collector.
POWER_UNIT = "kubeflow-node-power.service"
POWER_USER = "kubeflow-node-power"
POWER_ETC = Path("/etc/kubeflow-node-power")
POWER_SOCKET = Path("/run/kubeflow-node-power/power.sock")
AUDIT_LOG = str(Path("~/.local/state/kubeflow-node-health/audit.jsonl").expanduser())
REPO = Path(__file__).resolve().parents[3]


def run(args, data=None, check=True):
    return subprocess.run(args, input=data, capture_output=True, text=True, check=check)


def write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def refuse_foreign(path: Path) -> None:
    if path.exists() and not path.read_text(encoding="utf-8").startswith(MARKER):
        raise SystemExit(f"{path} was not created by this installer; not overwriting it.")


def free_port(host: str, preferred: int, excluded=()) -> int:
    for port in range(preferred, min(preferred + 200, 65536)):
        if port in excluded:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    raise SystemExit(f"no free port near {preferred} on {host}")


def unit_value(value) -> str:
    text = str(value)
    if any(c in text for c in "\n\r") or "%" in text:
        raise SystemExit(f"unsupported character in {text!r}")
    return text


def exec_line(args) -> str:
    return " ".join(unit_value(shlex.quote(str(a))) for a in args)


def web_unit(meta) -> str:
    args = [
        meta["web_binary"], "--report-dir", STATE_DIR / "reports", "serve",
        "--host", "127.0.0.1", "--port", meta["backend_port"],
        "--state-dir", STATE_DIR, "--request-file", REQUEST_FILE,
        "--proxy-secret-file", Path(meta["root"]) / "proxy-secret",
        "--admin-user", meta["admin_user"],
    ]
    if meta.get("opencode_url"):
        args += ["--opencode-url", meta["opencode_url"]]
    if meta.get("opencode_api"):
        args += ["--opencode-api", meta["opencode_api"], "--opencode-env-file", meta["opencode_env_file"]]
    if meta.get("bmc_config"):
        args += ["--bmc-config", meta["bmc_config"]]
    args += ["--audit-log", meta.get("audit_log", AUDIT_LOG)]
    if meta.get("power_nodes"):
        args += ["--power-socket", POWER_SOCKET]
    return MARKER + f"""[Unit]
Description=Node health dashboard backend (reads collector state; no cluster credentials)
After=network.target

[Service]
Type=simple
ExecStart={exec_line(args)}
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def https_unit(meta) -> str:
    conf = Path(meta["root"]) / "nginx.conf"
    prefix = str(meta["root"]) + "/"
    return MARKER + f"""[Unit]
Description=Node health dashboard HTTPS entry
Requires={WEB_UNIT}
After={WEB_UNIT}

[Service]
Type=simple
ExecStartPre={exec_line([meta["nginx"], "-t", "-q", "-c", conf, "-p", prefix])}
ExecStart={exec_line([meta["nginx"], "-c", conf, "-p", prefix, "-g", "daemon off;"])}
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def collector_unit(meta) -> str:
    args = [
        COLLECTOR_VENV / "bin" / "kubeflow-node-health", "--report-dir", STATE_DIR / "reports",
        "watch", "--state-dir", STATE_DIR, "--request-file", REQUEST_FILE,
        "--interval", meta["interval"], "--save-every", meta["save_every"],
    ]
    if meta.get("expected_gpus"):
        args += ["--expected-gpus", meta["expected_gpus"]]
    return MARKER + f"""[Unit]
Description=Node health collector (read-only checks with the root kubeconfig)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=HOME=/root
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=NODE_HEALTH_RETENTION_DAYS={meta["retention_days"]}
ExecStart={exec_line(args)}
Restart=on-failure
RestartSec=10
UMask=0027
# Root only for the kubeconfig: no capabilities, read-only system and homes.
CapabilityBoundingSet=
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={STATE_DIR}
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true

[Install]
WantedBy=multi-user.target
"""


def nginx_config(meta, proxy_secret: str, team_user: str) -> str:
    root = Path(meta["root"])
    temp = root / "tmp"
    proxy = f"""            proxy_pass http://127.0.0.1:{meta['backend_port']};
            proxy_http_version 1.1;
            proxy_set_header Host 127.0.0.1;
            proxy_set_header Authorization "";
            proxy_set_header Connection "";
            proxy_set_header X-Node-Health-Proxy "{proxy_secret}";
            # Who logged in; the backend only trusts it alongside the proxy secret.
            proxy_set_header X-Node-Health-User $remote_user;
            proxy_buffering off;
            proxy_cache off;
            proxy_read_timeout 3600s;"""
    # A WebSocket may arrive without cached HTTP credentials. Only this exact
    # upgrade uses the admin ticket plus its browser cookie, never a claimed user.
    socket_proxy = proxy.replace('proxy_set_header Connection "";', """proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
            proxy_pass_request_body off;
            proxy_set_header Content-Length "";""").replace(
        'proxy_set_header X-Node-Health-User $remote_user;', 'proxy_set_header X-Node-Health-User "";'
    )
    return MARKER + f"""worker_processes 1;
pid {root / 'nginx.pid'};
error_log stderr warn;
events {{ worker_connections 256; }}
http {{
    access_log off;
    server_tokens off;
    client_body_temp_path {temp / 'client'};
    proxy_temp_path {temp / 'proxy'};
    fastcgi_temp_path {temp / 'fastcgi'};
    uwsgi_temp_path {temp / 'uwsgi'};
    scgi_temp_path {temp / 'scgi'};
    # Account switching for basic auth, which has no logout: /?as=admin or /?as=team.
    # 1 = logged in as someone else -> challenge again so the browser stores new credentials;
    # 2 = already that account -> back to the clean URL.
    map "$arg_as:$remote_user" $node_health_switch {{
        default 0;
        "admin:{meta['admin_user']}" 2;
        "team:{team_user}" 2;
        "~^admin:" 1;
        "~^team:" 1;
    }}
    server {{
        listen {meta['host']}:{meta['https_port']} ssl;
        server_name {meta['host']};
        ssl_certificate {root / 'server.crt'};
        ssl_certificate_key {root / 'server.key'};
        ssl_protocols TLSv1.2 TLSv1.3;
        auth_basic "Node Health";
        auth_basic_user_file {root / 'htpasswd'};
        client_max_body_size 32k;
        location = / {{
            if ($node_health_switch = 1) {{
                add_header WWW-Authenticate 'Basic realm="Node Health"' always;
                return 401;
            }}
            if ($node_health_switch = 2) {{
                return 302 /;
            }}
{proxy}
        }}
        location = /api/terminal/socket {{
            if ($request_method != GET) {{ return 403; }}
            if ($request_uri != "/api/terminal/socket") {{ return 403; }}
            if ($http_upgrade !~* "^websocket$") {{ return 403; }}
            auth_basic off;
{socket_proxy}
        }}
        location / {{
{proxy}
        }}
    }}
}}
"""


def power_unit(meta) -> str:
    args = [
        COLLECTOR_VENV / "bin" / "kubeflow-node-health", "power-executor",
        "--socket", POWER_SOCKET, "--allow-uid", meta["uid"],
        "--inventory", POWER_ETC / "nodes.json", "--kubeconfig", POWER_ETC / "kubeconfig",
    ]
    for node in meta["power_nodes"]:
        args += ["--allow-node", node]
    if meta.get("notebook_stop"):
        args.append("--allow-notebook-stop")
    for namespace in meta.get("workload_namespaces", []):
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace):
            raise ValueError("invalid workload namespace")
        args += ["--workload-namespace", namespace]
    if meta.get("workload_namespaces") and meta.get("workload_vm_stop"):
        args.append("--allow-workload-vm-stop")
    return MARKER + f"""[Unit]
Description=Node reboot executor for the dashboard (maintenance kubeconfig + SSH key)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={POWER_USER}
Group={POWER_USER}
Environment=HOME=/var/lib/kubeflow-node-power
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart={exec_line(args)}
Restart=on-failure
RestartSec=10
UMask=0077
# The socket directory must be reachable by the web account; the executor checks its uid.
RuntimeDirectory=kubeflow-node-power
RuntimeDirectoryMode=0755
StateDirectory=kubeflow-node-power
StateDirectoryMode=0700
CapabilityBoundingSet=
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true

[Install]
WantedBy=multi-user.target
"""


def admin_commands(meta) -> str:
    user = meta["user"]
    staged = Path(meta["root"]) / COLLECTOR_UNIT
    if (COLLECTOR_VENV / "bin" / "kubeflow-node-health").exists():
        # Same version number, so pip needs --force-reinstall to pick up new code.
        lines = [
            f"sudo {COLLECTOR_VENV}/bin/pip install --no-cache-dir --force-reinstall --no-deps "
            f"{meta['wheel']}",
            f"sudo install -m 0644 {staged} /etc/systemd/system/{COLLECTOR_UNIT}",
            "sudo systemctl daemon-reload",
            f"sudo systemctl restart {COLLECTOR_UNIT}",
        ]
        if meta.get("expected_gpus_source"):
            lines.insert(
                1, f"sudo install -D -m 0644 {meta['expected_gpus_source']} {meta['expected_gpus']}"
            )
        return "\n".join(lines)
    lines = [
        f"sudo install -d -o root -g {user} -m 2750 {STATE_DIR}",
        f"sudo install -d -o {user} -g {user} -m 0755 {REQUEST_FILE.parent}",
        f"sudo python3 -m venv {COLLECTOR_VENV}",
        # Built as the owner so root never writes build files into the repo.
        f"sudo {COLLECTOR_VENV}/bin/pip install --no-cache-dir {meta['wheel']}",
    ]
    if meta.get("expected_gpus_source"):
        lines.append(
            f"sudo install -D -m 0644 {meta['expected_gpus_source']} {meta['expected_gpus']}"
        )
    lines += [
        f"sudo install -m 0644 {staged} /etc/systemd/system/{COLLECTOR_UNIT}",
        "sudo systemctl daemon-reload",
        f"sudo systemctl enable --now {COLLECTOR_UNIT}",
    ]
    return "\n".join(lines)


def install(args) -> None:
    user = os.environ.get("USER") or run(["id", "-un"]).stdout.strip()
    if os.geteuid() == 0:
        raise SystemExit("run this as the dashboard owner, not with sudo")
    root = Path(args.root).expanduser()
    units = Path(args.units_dir).expanduser()
    nginx = shutil.which("nginx") or ("/usr/sbin/nginx" if Path("/usr/sbin/nginx").is_file() else None)
    if not nginx or not shutil.which("openssl"):
        raise SystemExit("nginx and openssl are required")
    for path in (units / WEB_UNIT, units / HTTPS_UNIT, root / "nginx.conf"):
        refuse_foreign(path)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    meta_file = root / "deployment.json"
    if meta_file.exists():
        meta = json.loads(meta_file.read_text())
        args.host = args.host or meta["host"]
        if meta["host"] != args.host:
            raise SystemExit("existing deployment uses another host; keep it or remove it first")
    else:
        if not args.host:
            raise SystemExit("--host is required: the IP or DNS name browsers use to reach this machine")
        https_port = args.https_port or free_port(args.host, 21900)
        backend = args.backend_port or free_port("127.0.0.1", 41900, excluded=(https_port,))
        meta = {"user": user, "host": args.host, "https_port": https_port, "backend_port": backend}
    meta.update(
        root=str(root),
        nginx=nginx,
        web_binary=str(Path(args.web_binary).expanduser()),
        interval=args.interval,
        save_every=args.save_every,
        retention_days=args.retention_days,
    )
    if args.expected_gpus:
        meta["expected_gpus_source"] = str(Path(args.expected_gpus).resolve())
        meta["expected_gpus"] = "/etc/kubeflow-node-health/expected-gpus.yaml"
    if not Path(meta["web_binary"]).is_file():
        raise SystemExit(f"{meta['web_binary']} not found; run `pip install -e .` in the repo first")

    secret = logins(root / "login.json", args.team_user, args.admin_user)
    meta["admin_user"] = secret["admin_username"]
    entries = []
    for name, password in (
        (secret["username"], secret["password"]),
        (secret["admin_username"], secret["admin_password"]),
    ):
        hashed = run(["openssl", "passwd", "-6", "-stdin"], data=password + "\n").stdout.strip()
        entries.append(f"{name}:{hashed}\n")
    write(root / "htpasswd", "".join(entries))
    account_web = Path("~/.config/opencode-account-web/deployment.json").expanduser()
    if account_web.is_file():
        opencode = json.loads(account_web.read_text())
        meta["opencode_url"] = opencode.get("url")
        env_file = account_web.with_name("server.env")
        # Same account, so the dashboard can open sessions in the owner's OpenCode over loopback.
        if opencode.get("backend_port") and env_file.is_file() and not args.no_opencode_api:
            meta["opencode_api"] = f"http://127.0.0.1:{opencode['backend_port']}"
            meta["opencode_env_file"] = str(env_file)
        else:
            meta.pop("opencode_api", None)
    if args.bmc_config:
        meta["bmc_config"] = str(Path(args.bmc_config).expanduser().resolve())
    elif (root / "bmc.yaml").is_file():
        meta["bmc_config"] = str(root / "bmc.yaml")
    meta.setdefault("audit_log", AUDIT_LOG)
    meta["uid"] = os.getuid()
    if args.no_notebook_stop:
        meta.pop("notebook_stop", None)
    elif args.notebook_stop:
        meta["notebook_stop"] = True
    if args.no_power_executor:
        meta.pop("power_nodes", None)
        meta.pop("notebook_stop", None)
    elif args.power_node:
        bad = [n for n in args.power_node if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", n)]
        if bad:
            raise SystemExit(f"invalid --power-node {bad}")
        meta["power_nodes"] = sorted(set(args.power_node))
    if args.no_power_executor or args.no_workload_stop:
        meta.pop("workload_namespaces", None)
        meta.pop("workload_vm_stop", None)
    elif args.workload_namespace:
        if not meta.get("power_nodes"):
            raise SystemExit("--workload-namespace requires an enabled power executor")
        meta["workload_namespaces"] = sorted(set(args.workload_namespace))
        meta["workload_vm_stop"] = args.allow_workload_vm_stop
    elif args.allow_workload_vm_stop:
        raise SystemExit("specify the approved --workload-namespace list with --allow-workload-vm-stop")
    proxy_file = root / "proxy-secret"
    if not proxy_file.exists():
        write(proxy_file, secrets.token_urlsafe(32) + "\n")
    proxy_secret = proxy_file.read_text().strip()
    if not (root / "server.crt").exists():
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            cert, key = Path(temporary) / "server.crt", Path(temporary) / "server.key"
            san = f"IP:{args.host}" if args.host.replace(".", "").isdigit() else f"DNS:{args.host}"
            run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:3072", "-days", "90",
                 "-subj", f"/CN={args.host}", "-addext", f"subjectAltName={san}",
                 "-keyout", str(key), "-out", str(cert)])
            os.replace(key, root / "server.key")
            os.replace(cert, root / "server.crt")
    for name in ("server.key", "server.crt"):
        (root / name).chmod(0o600)
    (root / "tmp").mkdir(mode=0o700, exist_ok=True)
    (root / "tmp").chmod(0o700)
    for name in ("client", "proxy", "fastcgi", "uwsgi", "scgi"):
        (root / "tmp" / name).mkdir(mode=0o700, parents=True, exist_ok=True)

    dist = root / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    python = Path(meta["web_binary"]).parent / "python"
    run([str(python), "-m", "pip", "wheel", "--quiet", "--no-deps", "-w", str(dist), str(REPO)])
    meta["wheel"] = str(next(dist.glob("kubeflow_mcp-*.whl")))
    write(root / "nginx.conf", nginx_config(meta, proxy_secret, secret["username"]))
    write(units / WEB_UNIT, web_unit(meta), 0o644)
    write(units / HTTPS_UNIT, https_unit(meta), 0o644)
    write(root / COLLECTOR_UNIT, collector_unit(meta), 0o644)
    if meta.get("power_nodes"):
        write(root / POWER_UNIT, power_unit(meta), 0o644)
    write(meta_file, json.dumps(meta, indent=2) + "\n")

    run([nginx, "-t", "-q", "-c", str(root / "nginx.conf"), "-p", str(root) + "/"])
    if shutil.which("systemd-analyze") and args.units_dir == DEFAULT_UNITS:
        run(["systemd-analyze", "--user", "verify", str(units / WEB_UNIT), str(units / HTTPS_UNIT)])
    print(f"設定已寫入 {root}，user units 在 {units}。")
    print("\n1) 由有 sudo 權限的人安裝 root 收集器（只做唯讀健診）：\n")
    print(admin_commands(meta))
    print("\n2) 收集器啟動後，啟動網頁：\n")
    print(f"systemctl --user daemon-reload && systemctl --user enable --now {WEB_UNIT} {HTTPS_UNIT}")
    if meta.get("power_nodes"):
        print(f"\n3) 重啟執行器（{', '.join(meta['power_nodes'])}）：先照 deploy/NODE_MANAGEMENT.md 〈重啟執行器部署〉"
              f"準備帳號、kubeconfig、nodes.json 與 SSH 金鑰，再安裝 unit：\n")
        print(f"sudo install -m 0644 {root / POWER_UNIT} /etc/systemd/system/{POWER_UNIT}")
        print(f"sudo systemctl daemon-reload && sudo systemctl enable --now {POWER_UNIT}")
        print(f"systemctl --user restart {WEB_UNIT}")
        if meta.get("notebook_stop"):
            print("   停止 Notebook 已開啟：執行器的帳號還需要 deploy/node-health/power/rbac-notebooks.yaml（由叢集管理員套用）。")
    elif meta.get("notebook_stop"):
        print("\n停止 Notebook 需要重啟執行器（--power-node）；沒有執行器時網頁只會模擬。")
    print(f"\n網址：https://{meta['host']}:{meta['https_port']}/（自簽憑證，90 天到期需重建）")
    print(f"帳號密碼：python3 {Path(__file__)} credentials")


def credentials(args) -> None:
    root = Path(args.root).expanduser()
    meta = json.loads((root / "deployment.json").read_text())
    secret = json.loads((root / "login.json").read_text())
    print(f"https://{meta['host']}:{meta['https_port']}/")
    print(f"團隊帳號（唯讀）：{secret['username']} / {secret['password']}")
    if "admin_username" in secret:
        print(f"管理者帳號（可用 OpenCode 交接）：{secret['admin_username']} / {secret['admin_password']}")


DEFAULT_ROOT = "~/.config/kubeflow-node-health-web"
ADMIN_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
DEFAULT_TEAM_USER = "nodeuser"


def logins(path: Path, team_user, admin_user: str) -> dict:
    """Team (read-only) and admin logins; renaming keeps each password. team_user None keeps it."""
    secret = json.loads(path.read_text()) if path.exists() else {}
    team_user = team_user or secret.get("username") or DEFAULT_TEAM_USER
    for flag, name in (("--team-user", team_user), ("--admin-user", admin_user)):
        if not ADMIN_NAME.fullmatch(name):
            raise SystemExit(f"{flag} {name!r} must be a lowercase login name")
    if team_user == admin_user:
        raise SystemExit("--team-user and --admin-user must differ")
    before = dict(secret)
    secret["username"] = team_user
    secret.setdefault("password", secrets.token_urlsafe(18))
    # Separate owner login: only it may use the management features; the team login stays read-only.
    secret["admin_username"] = admin_user
    secret.setdefault("admin_password", secrets.token_urlsafe(18))
    if secret != before:
        write(path, json.dumps(secret) + "\n")
    return secret
DEFAULT_UNITS = "~/.config/systemd/user"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=DEFAULT_ROOT, help=argparse.SUPPRESS)
    parser.add_argument("--units-dir", default=DEFAULT_UNITS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    setup = sub.add_parser("install", help="write config and units (default)")
    for target in (parser, setup):
        target.add_argument("--host", help="IP or DNS name browsers use for HTTPS (required on first install)")
        target.add_argument("--https-port", type=int)
        target.add_argument("--backend-port", type=int)
        target.add_argument("--interval", type=int, default=60)
        target.add_argument("--save-every", type=int, default=14400)
        target.add_argument("--retention-days", type=int, default=90)
        target.add_argument("--expected-gpus", help="expected-GPU YAML copied to /etc for the collector")
        target.add_argument("--admin-user", default="nodeadmin", help="login name of the dashboard admin")
        target.add_argument(
            "--team-user", help=f"read-only team login (default: keep the current one, {DEFAULT_TEAM_USER} when new)"
        )
        target.add_argument(
            "--power-node", action="append",
            help="Node the reboot executor may reboot over SSH (repeatable; kept until --no-power-executor)",
        )
        target.add_argument("--no-power-executor", action="store_true", help="reboots back to dry-run")
        target.add_argument(
            "--notebook-stop", action="store_true",
            help="let the reboot executor stop notebooks for the dashboard (kept until --no-notebook-stop)",
        )
        target.add_argument("--workload-namespace", action="append", help="replace the teaching namespace allowlist (repeatable)")
        target.add_argument("--allow-workload-vm-stop", action="store_true", help="enable reviewed VM stops in that list")
        target.add_argument("--no-workload-stop", action="store_true", help="disable controller stops")
        target.add_argument("--no-notebook-stop", action="store_true", help="notebook stop back to dry-run")
        target.add_argument("--bmc-config", help="node -> BMC URL YAML (default: <root>/bmc.yaml if present)")
        target.add_argument(
            "--no-opencode-api", action="store_true",
            help="only link to OpenCode Web; do not let the dashboard create sessions",
        )
        target.add_argument(
            "--web-binary", default=str(REPO / ".venv" / "bin" / "kubeflow-node-health")
        )
    sub.add_parser("credentials", help="print URL and login")
    args = parser.parse_args()
    if args.command == "credentials":
        credentials(args)
    else:
        install(args)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{' '.join(map(str, exc.cmd))} failed: {exc.stderr.strip()}")
