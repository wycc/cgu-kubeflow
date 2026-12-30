from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from kubernetes import client, config
from kubernetes.config.config_exception import ConfigException

from kubeflow_mcp.node_health.collect import collect, error_snapshot
from kubeflow_mcp.node_health.evaluate import HealthConfig, UsageTracker, load_config, evaluate
from kubeflow_mcp.node_health.history import ReportStore, validate_report
from kubeflow_mcp.node_health.report import (
    build_report,
    compare_reports,
    render_comparison_markdown,
    render_markdown,
    render_summary,
)

LOG_MARKER = "NODE_HEALTH_REPORT_JSON="
DEFAULT_REPORT_DIR = "~/.local/share/kubeflow-mcp/node-health"
_NODE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
# Exit codes: findings are not job failures; only a check that could not run is.
EXIT_OK = 0
EXIT_THRESHOLD = 1
EXIT_COLLECTION_FAILED = 2
EXIT_USAGE = 3


def _env_bool(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _load_clients(args: argparse.Namespace) -> tuple:
    if _env_bool("KUBEFLOW_MCP_INCLUSTER"):
        config.load_incluster_config()
    else:
        config.load_kube_config(config_file=args.kubeconfig, context=args.context)
    return client.CoreV1Api(), client.CustomObjectsApi()


def _print_report(report: Dict[str, Any], output: str) -> None:
    if output == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif output == "markdown":
        print(render_markdown(report), end="")
    else:
        print(render_summary(report))


def _check_inputs(args: argparse.Namespace) -> Optional[HealthConfig]:
    """Validate --node and load the expected-GPU config; print the reason and return None if bad."""
    for name in args.node or []:
        if not _NODE_NAME_RE.fullmatch(name) or len(name) > 253:
            print(f"invalid node name: {name}", file=sys.stderr)
            return None
    try:
        return load_config(
            args.expected_gpus or os.getenv("NODE_HEALTH_EXPECTED_GPUS"),
            os.getenv("KUBEFLOW_MCP_NODE_CONFIG"),
        )
    except (OSError, ValueError) as exc:
        print(f"invalid expected-GPU configuration: {exc}", file=sys.stderr)
        return None


def run_check(
    args: argparse.Namespace,
    health_config: HealthConfig,
    mode: str,
    previous: Optional[Dict[str, Any]] = None,
    tracker: Optional[UsageTracker] = None,
) -> Dict[str, Any]:
    """Collect, evaluate and build one report. Read-only; does not save anything.

    ``tracker`` (long-running processes only) lets high usage escalate once sustained.
    """
    now = datetime.now(timezone.utc)
    try:
        core, custom = _load_clients(args)
    except ConfigException as exc:
        snapshot = error_snapshot("kubernetes_configuration_unavailable", str(exc), now)
    else:
        snapshot = collect(
            core,
            None if args.no_metrics else custom,
            args.node,
            plugin_namespaces=health_config.device_plugin_namespaces,
            now=now,
            usage_threshold=min(
                health_config.thresholds["cpu_usage_warning"],
                health_config.thresholds["memory_usage_warning"],
            ),
        )
    evaluation = evaluate(
        snapshot, health_config, now=now, full_scope=not args.node, tracker=tracker
    )
    return build_report(
        snapshot,
        evaluation,
        health_config,
        node_names=args.node,
        mode=mode,
        now=now,
        previous=previous,
    )


def _cmd_check(args: argparse.Namespace) -> int:
    health_config = _check_inputs(args)
    if health_config is None:
        return EXIT_USAGE
    store = None if args.no_save else ReportStore(args.report_dir)
    previous = store.previous_full() if store else None
    report = run_check(args, health_config, os.getenv("NODE_HEALTH_MODE", "manual"), previous)
    now = datetime.now(timezone.utc)
    if store:
        path = store.save(report)
        store.prune(int(os.getenv("NODE_HEALTH_RETENTION_DAYS", "90")), now=now)
        print(f"report saved: {path}", file=sys.stderr)
    _print_report(report, args.output)
    if args.log_json or _env_bool("NODE_HEALTH_LOG_JSON"):
        print(LOG_MARKER + json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    if report["error"]:
        return EXIT_COLLECTION_FAILED
    rank = {"healthy": 0, "warning": 1, "critical": 2}[report["overall_status"]]
    limit = {"never": 3, "warning": 1, "critical": 2}[args.fail_on]
    return EXIT_THRESHOLD if rank >= limit else EXIT_OK


def _store(args: argparse.Namespace) -> ReportStore:
    return ReportStore(args.report_dir)


def _cmd_latest(args: argparse.Namespace) -> int:
    report = _store(args).latest()
    if report is None:
        print("no full-scope report found; run `kubeflow-node-health check` first", file=sys.stderr)
        return EXIT_USAGE
    _print_report(report, args.output)
    return EXIT_OK


def _cmd_show(args: argparse.Namespace) -> int:
    _print_report(_store(args).load(args.report), args.output)
    return EXIT_OK


def _cmd_list(args: argparse.Namespace) -> int:
    print(json.dumps(_store(args).list(args.limit), ensure_ascii=False, indent=2))
    return EXIT_OK


def _cmd_compare(args: argparse.Namespace) -> int:
    store = _store(args)
    new = store.load(args.to) if args.to else store.latest()
    if new is None:
        print("no report to compare", file=sys.stderr)
        return EXIT_USAGE
    old = store.load(args.base) if args.base else store.previous_full(before=new["report_id"])
    if old is None:
        print("no earlier successful full-scope report to compare against", file=sys.stderr)
        return EXIT_USAGE
    comparison = compare_reports(old, new)
    if args.output == "json":
        print(json.dumps(comparison, ensure_ascii=False, indent=2))
    else:
        print(render_comparison_markdown(comparison), end="")
    return EXIT_OK


def extract_report(text: str) -> Dict[str, Any]:
    """Read a report from raw JSON or from CronJob logs containing LOG_MARKER lines."""
    lines = [line for line in text.splitlines() if LOG_MARKER in line]
    payload = lines[-1].split(LOG_MARKER, 1)[1] if lines else text
    try:
        return validate_report(json.loads(payload))
    except json.JSONDecodeError as exc:
        raise ValueError(f"no report JSON found: {exc}") from exc


def _cmd_ingest(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.source == "-" else open(args.source, encoding="utf-8").read()
    try:
        report = extract_report(text)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    store = _store(args)
    if report["report_id"] in store.report_ids():
        print(f"report {report['report_id']} already stored", file=sys.stderr)
        return EXIT_OK
    print(f"report saved: {store.save(report)}", file=sys.stderr)
    return EXIT_OK


def _read_secret(path: str) -> str:
    secret = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if len(secret) < 16:
        raise ValueError(f"{path} must hold a secret of at least 16 characters")
    return secret


def _admin_tools(args: argparse.Namespace, source: Any) -> Any:
    """Bad BMC or OpenCode settings disable that feature for the admin; monitoring keeps running."""
    from kubeflow_mcp.node_health.management import AuditLog, load_bmc_config
    from kubeflow_mcp.node_health.notebooks import WORKLOADS_FILE, WORKLOADS_REQUEST_FILE, FileWorkloadSource
    from kubeflow_mcp.node_health.opencode import OpenCodeClient
    from kubeflow_mcp.node_health.power_executor import ExecutorClient
    from kubeflow_mcp.node_health.web import AdminTools

    bmc, bmc_error = {}, None
    try:
        bmc = load_bmc_config(args.bmc_config)
    except (OSError, ValueError) as exc:
        bmc_error = f"BMC 設定無法載入：{exc}"[:300]
        print(bmc_error, file=sys.stderr)
    opencode, opencode_error = None, None
    if args.opencode_api and args.opencode_env_file and args.opencode_url:
        try:
            opencode = OpenCodeClient.from_env_file(
                args.opencode_api, args.opencode_url, args.opencode_env_file
            )
        except (OSError, ValueError) as exc:
            opencode_error = f"OpenCode API 設定無法載入：{exc}"[:300]
            print(opencode_error, file=sys.stderr)
    else:
        opencode_error = "未設定 OpenCode API（--opencode-api、--opencode-env-file、--opencode-url）"
    executor = ExecutorClient(args.power_socket) if args.power_socket else None
    # Only the collector's service mode writes workloads.json; standalone serve has none.
    workloads = FileWorkloadSource(
        Path(args.state_dir) / WORKLOADS_FILE,
        Path(args.request_file).parent / WORKLOADS_REQUEST_FILE if args.request_file else None,
    ) if args.state_dir else None
    return AdminTools.build(
        source,
        bmc=bmc,
        audit=AuditLog(args.audit_log),
        opencode=opencode,
        bmc_error=bmc_error,
        opencode_error=opencode_error,
        executor=executor,
        workloads=workloads,
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    from kubeflow_mcp.node_health.service import FileStateSource
    from kubeflow_mcp.node_health.web import LiveMonitor, is_loopback, new_token, serve

    if not is_loopback(args.host):
        print(
            "the dashboard only listens on loopback (127.0.0.1 / ::1); "
            "reach it with SSH or VS Code port forwarding",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.state_dir:
        # Service mode: show the collector's results; this process holds no cluster credentials.
        source = FileStateSource(args.state_dir, args.request_file)
    else:
        health_config = _check_inputs(args)
        if health_config is None:
            return EXIT_USAGE
        tracker = UsageTracker()
        source = LiveMonitor(
            lambda: run_check(args, health_config, "live", tracker=tracker), args.interval
        )
    proxy_secret = _read_secret(args.proxy_secret_file) if args.proxy_secret_file else None
    token = None if proxy_secret else new_token()
    try:
        server = serve(
            source,
            _store(args),
            args.host,
            args.port,
            token,
            proxy_secret,
            admin_user=args.admin_user,
            opencode_url=args.opencode_url,
            admin=_admin_tools(args, source),
        )
    except OSError as exc:
        print(f"cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    source.start()
    host = f"[{args.host}]" if ":" in args.host else args.host
    url = f"http://{host}:{server.server_port}/"
    if token:
        print(
            f"node-health dashboard: {url}?token={token}\n"
            "  read-only; the token changes on every start; Ctrl+C to stop",
            file=sys.stderr,
        )
    else:
        print(f"node-health dashboard backend on {url} (requests only via the proxy)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        source.stop()
        server.server_close()
    return EXIT_OK


def _cmd_watch(args: argparse.Namespace) -> int:
    from kubeflow_mcp.node_health.service import SHARED_FILE_MODE, Collector
    from kubeflow_mcp.node_health.web import LiveMonitor

    health_config = _check_inputs(args)
    if health_config is None:
        return EXIT_USAGE
    tracker = UsageTracker()
    monitor = LiveMonitor(
        lambda: run_check(args, health_config, "service", tracker=tracker), args.interval
    )
    store = ReportStore(args.report_dir, file_mode=SHARED_FILE_MODE) if args.save_every else None
    collector = Collector(
        monitor,
        args.state_dir,
        store,
        args.save_every,
        int(os.getenv("NODE_HEALTH_RETENTION_DAYS", "90")),
        args.request_file,
    )
    collector.start_request_watcher()
    refresher = None
    if args.workloads_every > 0:
        from kubeflow_mcp.node_health.notebooks import WORKLOADS_REQUEST_FILE, WorkloadRefresher
        from kubeflow_mcp.workload_ops import prometheus_query

        refresher = WorkloadRefresher(
            lambda: _load_clients(args), prometheus_query(args.prometheus_url),
            args.state_dir, args.workloads_every, policy=client.PolicyV1Api,
            request_file=Path(args.request_file).parent / WORKLOADS_REQUEST_FILE if args.request_file else None,
        )
        refresher.start()
    print(
        f"node-health collector: check every {monitor.interval}s -> "
        f"{collector.state_file}; history every {args.save_every}s",
        file=sys.stderr,
    )
    try:
        monitor._loop()
    except KeyboardInterrupt:
        pass
    finally:
        collector.stop()
        if refresher:
            refresher.stop()
    return EXIT_OK


def _cmd_prune(args: argparse.Namespace) -> int:
    removed = _store(args).prune(args.retention_days)
    print(json.dumps({"removed": removed}, ensure_ascii=False))
    return EXIT_OK


def _cmd_power_executor(args: argparse.Namespace) -> int:
    from kubeflow_mcp.node_health.power_executor import main as executor_main

    return executor_main(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kubeflow-node-health",
        description="Read-only Kubernetes Node / GPU health check. Never repairs anything.",
    )
    parser.add_argument(
        "--report-dir",
        default=os.getenv("NODE_HEALTH_REPORT_DIR", DEFAULT_REPORT_DIR),
        help="report history directory (env NODE_HEALTH_REPORT_DIR)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    output = {"choices": ["summary", "json", "markdown"], "default": "summary"}

    check = sub.add_parser("check", help="run a health check now")
    check.add_argument("--node", action="append", help="check only this Node (repeatable)")
    check.add_argument("--expected-gpus", help="expected-GPU YAML/JSON (env NODE_HEALTH_EXPECTED_GPUS)")
    check.add_argument("--kubeconfig")
    check.add_argument("--context")
    check.add_argument("--output", **output)
    check.add_argument("--no-save", action="store_true", help="do not write report history")
    check.add_argument("--no-metrics", action="store_true", help="skip metrics.k8s.io usage")
    check.add_argument("--log-json", action="store_true", help=f"also print {LOG_MARKER}<json>")
    check.add_argument("--fail-on", choices=["never", "warning", "critical"], default="never")
    check.set_defaults(func=_cmd_check)

    latest = sub.add_parser("latest", help="show the newest full-scope report")
    latest.add_argument("--output", **output)
    latest.set_defaults(func=_cmd_latest)

    show = sub.add_parser("show", help="show a stored report by id or path")
    show.add_argument("report")
    show.add_argument("--output", **output)
    show.set_defaults(func=_cmd_show)

    history = sub.add_parser("list", help="list stored reports, newest first")
    history.add_argument("--limit", type=int, default=20)
    history.set_defaults(func=_cmd_list)

    compare = sub.add_parser("compare", help="compare two reports (default: latest vs previous)")
    compare.add_argument("--from", dest="base", help="older report id or path")
    compare.add_argument("--to", help="newer report id or path (default: latest)")
    compare.add_argument("--output", choices=["markdown", "json"], default="markdown")
    compare.set_defaults(func=_cmd_compare)

    ingest = sub.add_parser("ingest", help="store a report from a JSON file or CronJob logs ('-' = stdin)")
    ingest.add_argument("source")
    ingest.set_defaults(func=_cmd_ingest)

    web = sub.add_parser("serve", help="live web dashboard on loopback (re-runs the check)")
    web.add_argument("--host", default="127.0.0.1", help="loopback address only")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--interval", type=int, default=60, help="seconds between checks (min 15)")
    web.add_argument("--node", action="append", help="watch only this Node (repeatable)")
    web.add_argument("--expected-gpus", help="expected-GPU YAML/JSON (env NODE_HEALTH_EXPECTED_GPUS)")
    web.add_argument("--kubeconfig")
    web.add_argument("--context")
    web.add_argument("--no-metrics", action="store_true", help="skip metrics.k8s.io usage")
    web.add_argument("--state-dir", help="show a collector's state instead of checking (no kubeconfig)")
    web.add_argument("--request-file", help="file touched for 'check now' (with --state-dir)")
    web.add_argument("--proxy-secret-file", help="only accept requests carrying this secret from nginx")
    web.add_argument("--admin-user", help="nginx login allowed to use the OpenCode handoff")
    web.add_argument("--opencode-url", help="OpenCode Web origin linked from the handoff panel")
    web.add_argument("--opencode-api", help="loopback OpenCode backend, e.g. http://127.0.0.1:41004")
    web.add_argument("--opencode-env-file", help="OpenCode server.env holding OPENCODE_SERVER_PASSWORD")
    web.add_argument("--bmc-config", help="admin-owned YAML/JSON: node name -> BMC https URL")
    web.add_argument("--audit-log", help="append-only JSONL of admin operations (default: memory only)")
    web.add_argument("--power-socket", help="reboot executor's Unix socket (without it reboots are dry-run)")
    web.set_defaults(func=_cmd_serve)

    executor = sub.add_parser(
        "power-executor", help="reboot executor service (own account: maintenance kubeconfig + SSH key)"
    )
    executor.add_argument("--socket", required=True, help="Unix socket the dashboard connects to")
    executor.add_argument("--allow-uid", type=int, required=True, help="uid of the dashboard web service")
    executor.add_argument("--allow-node", action="append", help="Node that may be rebooted (repeatable)")
    executor.add_argument("--workload-namespace", action="append", help="Teaching namespace for reviewed stops (repeatable)")
    executor.add_argument("--allow-workload-vm-stop", action="store_true", help="Allow reviewed VM stops in configured teaching namespaces")
    executor.add_argument("--inventory", help="node-maintenance nodes.json (SSH host and user per Node)")
    executor.add_argument("--timeout", type=int, default=1200, help="seconds for drain + reboot + verify")
    executor.add_argument(
        "--allow-notebook-stop", action="store_true",
        help="also stop Kubeflow notebooks for the dashboard (needs power/rbac-notebooks.yaml)",
    )
    executor.add_argument("--kubeconfig")
    executor.add_argument("--context")
    executor.set_defaults(func=_cmd_power_executor)

    watch = sub.add_parser("watch", help="collector service: check on an interval, write state")
    watch.add_argument("--state-dir", required=True, help="directory for state.json")
    watch.add_argument("--request-file", help="re-check early when this file's mtime changes")
    watch.add_argument("--interval", type=int, default=60, help="seconds between checks (min 15)")
    watch.add_argument("--save-every", type=int, default=14400, help="save history every N seconds (0 = off)")
    watch.add_argument("--node", action="append", help="watch only this Node (repeatable)")
    watch.add_argument("--expected-gpus", help="expected-GPU YAML/JSON (env NODE_HEALTH_EXPECTED_GPUS)")
    watch.add_argument("--kubeconfig")
    watch.add_argument("--context")
    watch.add_argument("--no-metrics", action="store_true", help="skip metrics.k8s.io usage")
    watch.add_argument(
        "--workloads-every", type=int, default=300,
        help="refresh GPU holders / idle notebooks (workloads.json) every N seconds (0 = off, min 60)",
    )
    watch.add_argument(
        "--prometheus-url", default=os.getenv("PROMETHEUS_URL"),
        help="Prometheus base URL for notebook CPU usage (env PROMETHEUS_URL; skipped if unset)",
    )
    watch.set_defaults(func=_cmd_watch)

    prune = sub.add_parser("prune", help="delete history older than N days")
    prune.add_argument("--retention-days", type=int, required=True)
    prune.set_defaults(func=_cmd_prune)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        print(f"report not found: {exc.filename}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
