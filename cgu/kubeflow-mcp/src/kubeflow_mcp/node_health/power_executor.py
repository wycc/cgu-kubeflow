"""Reboot executor: the only dashboard component that can cordon, drain and reboot a Node.

It runs as its own account with a maintenance kubeconfig, an SSH key for the Nodes and the
node-maintenance inventory. The web process holds none of these and asks over a Unix socket;
every request is checked again here:

- only the peer uid given with --allow-uid may connect (SO_PEERCRED), and only Nodes given
  with --allow-node can be touched;
- the work is node_ops.NodeOperations.reboot: control-plane Nodes and this host are refused,
  drain honours PDBs, a new boot ID proves the reboot, and a failure leaves the Node cordoned
  with its maintenance record for repair.node_resume;
- one job at a time, and each request is logged as a JSON line on stdout (journald);
- with --allow-notebook-stop it also stops one Kubeflow notebook at a time
  (workload_ops.notebook_stop: the stop annotation; the Notebook and its PVCs are kept).

Protocol: one JSON object per line in each direction, one request per connection.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import socket
import socketserver
import struct
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from kubeflow_mcp.node_health import reboot_history as history
from kubeflow_mcp.node_health.management import REASON_MAX, REASON_MIN, audit_text, clean_text

_NODE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_UID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
_NAMESPACE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
MAX_REQUEST_BYTES = 32 * 1024
MAX_APPROVED_UIDS = 200
STAGES = ["precheck", "cordon", "drain", "wait_replacements", "reboot", "wait_ready", "uncordon"]
DEFAULT_TIMEOUT = 1200
# The web client waits 120 s per call; stop waiting for the Pods well before that.
NOTEBOOK_POD_WAIT = 90
# Pods a notebook stop ends: the server's StatefulSet Pod and a VM notebook's virt-launcher.
STOPPED_OWNERS = {"StatefulSet", "VirtualMachineInstance"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log(**fields: Any) -> None:
    print(json.dumps({"at": _now(), **fields}, ensure_ascii=False), flush=True)


def _valid_uids(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= MAX_APPROVED_UIDS
        and all(isinstance(u, str) and _UID_RE.fullmatch(u) for u in value)
    )


_BLOCKER_KEYS = (
    "reason", "target", "volumes", "uid", "acknowledgeable",
    # Why a check failed: SSH probe result, the SSH target vs the Node's IP, the refused query.
    "detail", "ssh_target", "node_ip", "query", "api_status", "api_reason",
)


def _failure(report: Dict[str, Any], node: str) -> Dict[str, Any]:
    """Which Node, which step and why, for the dialog and the run record."""
    error = report.get("error") if isinstance(report.get("error"), dict) else {}
    maintenance = report.get("maintenance") if isinstance(report.get("maintenance"), dict) else None
    return {
        "target": node,
        "failed_step": report.get("failed_step"),
        "retained": report.get("retained"),
        "reason": audit_text(report.get("reason"), 300) or None,
        "query": error.get("query"),
        "api_status": error.get("api_status", error.get("status")),
        "api_reason": audit_text(error.get("api_reason", error.get("reason")), 100) or None,
        "maintenance_stage": (maintenance or {}).get("stage"),
        "maintenance_id": (maintenance or {}).get("operation_id"),
        "restore_schedulable": (maintenance or {}).get("restore_schedulable"),
    }


def _preflight_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    """What the confirmation dialog needs; the full report stays in this process."""
    host = (report.get("findings") or {}).get("host") or {}
    return {
        "eligible": bool(report.get("eligible")),
        "node_info": report.get("node_info"),
        "review_id": report.get("review_id"),
        "inventory": [{k: v for k, v in row.items() if k not in ("spec_hash", "waiting_reasons")}
                      for row in report.get("inventory", [])],
        "workloads_known": report.get("workloads_known") is not False,
        "result": report.get("result"),
        "blockers": [
            {k: audit_text(b[k], 300) if k in {"api_reason", "detail"} and b[k] else b[k]
             for k in _BLOCKER_KEYS if k in b}
            for b in report.get("blockers") or []
        ],
        "acknowledged_local_data": [
            {k: b[k] for k in ("target", "volumes", "uid") if k in b}
            for b in report.get("acknowledged_local_data") or []
        ],
        "affected_work": [
            {
                "namespace": p["namespace"],
                "name": p["name"],
                "uid": p["uid"],
                "phase": p.get("phase"),
                "owner_kind": (p.get("owner") or {}).get("kind"),
                **({"action": p["action"]} if "action" in p else {}),
            }
            for p in report.get("affected_work") or []
        ],
        "candidate_nodes": report.get("candidate_nodes") or [],
        "host_status": host.get("status"),
    }


def _host_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    """Host evidence for the page. Raw SSH output and boot IDs stay in this process."""
    findings = report.get("findings") or {}
    host = findings.get("host") or {}
    gpu = host.get("gpu") or {}
    return {
        "result": report.get("result"),
        "status": host.get("status"),
        "reason": host.get("reason"),
        "ssh_target": host.get("ssh_target"),
        "services": {name: bool(s.get("active")) for name, s in (host.get("services") or {}).items()},
        "gpu": {k: gpu.get(k) for k in ("status", "count", "expected")},
        "causes": [c.get("cause") for c in report.get("suspected_causes") or []],
    }


def _resume_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    state = report.get("maintenance") or {}
    verification = report.get("verification") or {}
    return {
        "operation_id": state.get("operation_id"),
        "stage": state.get("stage"),
        "restore_schedulable": state.get("restore_schedulable"),
        "lease_active": (state.get("lease_expires_at") or 0) > time.time(),
        "healthy": verification.get("healthy") is True,
        "reason": verification.get("reason") or None,
        "host": _host_summary(verification.get("report") or {}),
    }


class Executor:
    """Validates requests and runs at most one reboot job in a background thread."""

    def __init__(
        self,
        core_factory: Callable[[], Any],
        allowed_nodes: Iterable[str],
        timeout: int = DEFAULT_TIMEOUT,
        run_operation: Optional[Callable[..., Dict[str, Any]]] = None,
        custom_factory: Optional[Callable[[], Any]] = None,
        allow_notebook_stop: bool = False,
        stop_notebook: Optional[Callable[..., Dict[str, Any]]] = None,
        pod_wait: float = NOTEBOOK_POD_WAIT,
        poll_seconds: float = 3.0,
        history_path=None,
        require_review=False,
        workload_namespaces=(),
        allow_workload_vm_stop=False,
    ):
        if run_operation is None:
            from kubeflow_mcp.node_ops import run_operation
        if stop_notebook is None:
            from kubeflow_mcp.workload_ops import notebook_stop as stop_notebook
        self._run_operation = run_operation
        self._stop_notebook = stop_notebook
        self.core_factory = core_factory
        self.custom_factory = custom_factory
        self.allow_notebook_stop = bool(allow_notebook_stop and custom_factory)
        self.pod_wait = pod_wait
        self.poll_seconds = poll_seconds
        self._notebook_lock = threading.Lock()
        self._check_lock = threading.Lock()
        self.allowed = sorted(set(allowed_nodes))
        for node in self.allowed:
            if not _NODE_NAME_RE.fullmatch(node):
                raise ValueError(f"invalid node name: {node!r}")
        self.timeout = timeout
        self._lock = threading.Lock()
        self.history = history.History(history_path)
        self._jobs = self.history.jobs
        self.require_review = require_review
        from kubeflow_mcp.node_health.workload_stops import StopQueue
        self.workloads = StopQueue(self, workload_namespaces, allow_workload_vm_stop, _log)
        self._permissions = {"allow_notebook_stop": self.allow_notebook_stop, "allow_vm_stop": True}

    def _running(self) -> Optional[str]:
        return next((i for i, j in self._jobs.items() if j["status"] == "running"), None)

    def handle(self, request: Any) -> Dict[str, Any]:
        if not isinstance(request, dict):
            return {"ok": False, "error": "bad_request"}
        op = request.get("op")
        if op == "info":
            with self._lock:
                return {
                    "ok": True, "allowed_nodes": self.allowed, "running": self._running(),
                    "notebook_stop": self.allow_notebook_stop,
                    **({"workload_namespaces": self.workloads.namespaces} if self.workloads.namespaces else {}),
                }
        if op in ("workload_plan", "workload_stop", "workload_status"):
            return self.workloads.handle(request)
        if op == "history":
            with self._lock:
                return {"ok": True, "jobs": copy.deepcopy(list(self._jobs.values()))}
        if op == "status":
            job_id = request.get("job")
            with self._lock:
                job = self._jobs.get(job_id) if isinstance(job_id, str) else None
                return {"ok": True, "job": copy.deepcopy(job)} if job else {"ok": False, "error": "unknown_job"}
        if op == "notebook_stop":
            return self._notebook_stop(request)
        node = request.get("node")
        if not isinstance(node, str) or not _NODE_NAME_RE.fullmatch(node):
            return {"ok": False, "error": "invalid_node"}
        if node not in self.allowed:
            return {"ok": False, "error": "node_not_allowed"}
        if op == "preflight":
            acknowledged = request.get("acknowledged_local_data_uids") or []
            if not _valid_uids(acknowledged):
                return {"ok": False, "error": "invalid_acknowledged_local_data_uids"}
            report = self._run_operation(
                self.core_factory, "preflight", node, acknowledged_local_data_uids=acknowledged, **self._permissions
            )
            if report.get("status") != "OK":
                return {
                    "ok": False, "error": "preflight_failed", "detail": report.get("reason"),
                    "failure": _failure({"failed_step": "precheck", **report}, node),
                }
            summary = _preflight_summary(report)
            summary["require_review"] = self.require_review or any(
                r["action"] in ("stop_vm", "stop_notebook") for r in summary["inventory"]
            )
            with self._lock:
                if self._running():
                    summary["eligible"] = False
                    summary["blockers"].append({"reason": "executor_busy"})
            return {"ok": True, "preflight": summary}
        if op == "reboot":
            return self._start(node, request)
        if op in ("host_check", "resume_plan", "resume"):
            # Each takes several SSH probes; one at a time.
            if not self._check_lock.acquire(blocking=False):
                return {"ok": False, "error": "check_busy"}
            try:
                return self._resume(node, request) if op == "resume" else self._inspect(op, node)
            except Exception as exc:  # report, never crash the executor
                return {"ok": False, "error": f"{op}_failed", "detail": type(exc).__name__}
            finally:
                self._check_lock.release()
        return {"ok": False, "error": "unknown_op"}

    def _inspect(self, op: str, node: str) -> Dict[str, Any]:
        """Read-only: host services and GPU, or what clearing the maintenance record would do."""
        if op == "host_check":
            report, expected = self._run_operation(self.core_factory, "diagnose", node), "OK"
        else:
            report, expected = self._run_operation(
                self.core_factory, "resume", node, plan=True, confirm=False
            ), "PLAN"
        if report.get("status") != expected:
            return {"ok": False, "error": f"{op}_failed", "detail": report.get("reason"),
                    "failure": _failure(report, node)}
        if op == "host_check":
            return {"ok": True, "host": _host_summary(report)}
        return {"ok": True, "resume": _resume_summary(report)}

    def _resume(self, node: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """Clear the reviewed maintenance record; node_ops verifies the host again first."""
        reason = clean_text(request.get("reason"), REASON_MAX)
        operation_id = request.get("operation_id")
        if len(reason) < REASON_MIN or not clean_text(request.get("user"), 64):
            return {"ok": False, "error": "reason_and_user_required"}
        if request.get("confirm") is not True:
            return {"ok": False, "error": "confirmation_required"}
        if not isinstance(operation_id, str) or not _UID_RE.fullmatch(operation_id):
            return {"ok": False, "error": "invalid_operation_id"}
        with self._lock:
            if self._running():
                return {"ok": False, "error": "busy"}
        report = self._run_operation(
            self.core_factory, "resume", node, plan=False, confirm=True, operation_id=operation_id
        )
        if report.get("status") != "OK":
            return {"ok": False, "error": "resume_failed", "detail": report.get("reason"),
                    "failure": _failure(report, node)}
        with self._lock:
            for job in self._jobs.values():
                failure = (job.get("result") or {}).get("failure") or {}
                if job["node"] == node and failure.get("maintenance_id") == operation_id:
                    job["resolved"] = {"at": _now(), "user": audit_text(request.get("user"), 64)}
                    job["updated_at"] = job["resolved"]["at"]
                    try:
                        self.history.save()
                    except OSError:
                        job["storage_error"] = True
                    break
        return {"ok": True, "result": report.get("result"),
                "actions": [a.get("action") for a in report.get("actions") or []]}

    def _start(self, node: str, request: Dict[str, Any]) -> Dict[str, Any]:
        reason = clean_text(request.get("reason"), REASON_MAX)
        user = audit_text(request.get("user"), 64) or None
        uids = request.get("approved_workload_uids") or []
        acknowledged = request.get("acknowledged_local_data_uids") or []
        if len(reason) < REASON_MIN or not user:
            return {"ok": False, "error": "reason_and_user_required"}
        if not _valid_uids(uids):
            return {"ok": False, "error": "invalid_approved_workload_uids"}
        # Only work the admin reviewed can have its scratch data waved through.
        if not _valid_uids(acknowledged) or set(acknowledged) - set(uids):
            return {"ok": False, "error": "invalid_acknowledged_local_data_uids"}
        with self._lock:
            if self._running() or self._notebook_lock.locked():
                return {"ok": False, "error": "busy"}
            op_id = request.get("op_id")
            if op_id and (not isinstance(op_id, str) or not _UID_RE.fullmatch(op_id)
                          or any(j.get("op_id") == op_id for j in self._jobs.values())):
                return {"ok": False, "error": "invalid_operation_id"}
            review = request.get("review_id")
            if self.require_review and (not isinstance(review, str) or not re.fullmatch("[a-f0-9]{64}", review)):
                return {"ok": False, "error": "review_required"}
            job_id = f"job-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
            job = {
                "id": job_id, "node": node, "user": user, "op_id": op_id,
                "acknowledged_local_data_uids": acknowledged,
                "status": "running", "stage": "precheck",
                "started_at": _now(), "finished_at": None, "result": None,
            }
            history.begin(job, self.timeout)
            while len(self._jobs) >= history.LIMIT:
                del self._jobs[next(iter(self._jobs))]
            self._jobs[job_id] = job
            try:
                self.history.save()
            except OSError:
                del self._jobs[job_id]
                return {"ok": False, "error": "history_unavailable"}
            initial = copy.deepcopy(job)
        kwargs = {
            "plan": False,
            "confirm": True,
            "checkpoint": request.get("checkpoint") is True,
            "notified": request.get("notified") is True,
            "reason": f"{reason}（{user}，Node 監控平台）",
            "timeout": self.timeout,
            "approved_workload_uids": uids,
            "acknowledged_local_data_uids": acknowledged,
            # An operator's manual reboot may target a healthy Node (kernel/driver updates).
            "require_unhealthy": False,
            "review_id": review,
            **self._permissions,
            "observe": lambda text, **fields: self._observe(job_id, text, **fields),
        }
        threading.Thread(
            target=self._run, args=(job_id, node, kwargs), name=job_id, daemon=True
        ).start()
        return {"ok": True, "job": initial}

    def _notebook_stop(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Stop one notebook now, then wait briefly for its Pods to go."""
        if not self.allow_notebook_stop:
            return {"ok": False, "error": "notebook_stop_disabled"}
        namespace, notebook = request.get("namespace"), request.get("notebook")
        if namespace in self.workloads.namespaces:
            return {"ok": False, "error": "use_workload_review", "detail": "請使用工作負載清單確認關聯資源"}
        if not (
            isinstance(namespace, str) and _NAMESPACE_RE.fullmatch(namespace)
            and isinstance(notebook, str) and _NODE_NAME_RE.fullmatch(notebook)
        ):
            return {"ok": False, "error": "invalid_target"}
        reason = clean_text(request.get("reason"), REASON_MAX)
        user = audit_text(request.get("user"), 64) or None
        if len(reason) < REASON_MIN or not user:
            return {"ok": False, "error": "reason_and_user_required"}
        with self._lock:
            if self._running() or not self._notebook_lock.acquire(blocking=False):
                return {"ok": False, "error": "busy"}
        try:
            core = self.core_factory()
            result = self._stop_notebook(
                self.custom_factory(), core, namespace, notebook,
                plan=False, confirm_stop=True, stop_reason=f"{reason}（{user}，Node 監控平台）",
            )
            if result.get("status") != "OK":
                return {"ok": False, "error": result.get("reason") or "stop_failed", "detail": result.get("error")}
            if result.get("result") == "already_stopped":
                return {"ok": True, "result": {"result": "already_stopped"}}
            remaining = self._wait_pods_gone(core, namespace, notebook)
            return {"ok": True, "result": {
                "result": result.get("result"),
                "gpus_released": (result.get("impact") or {}).get("gpus_released") or 0,
                "pods_remaining": remaining,
            }}
        except Exception as exc:  # report, never crash the executor
            return {"ok": False, "error": "stop_failed", "detail": type(exc).__name__}
        finally:
            self._notebook_lock.release()

    def _wait_pods_gone(self, core: Any, namespace: str, notebook: str) -> Optional[int]:
        """Pods the stop ends that are still present after the wait; None when they cannot be listed.

        Only the notebook server (StatefulSet) and its VM (virt-launcher) stop. Helpers that share
        the notebook-name label, such as a VM's vnc-bridge Deployment, keep running by design.
        """
        from kubernetes.client import ApiException

        from kubeflow_mcp.workload_ops import _owner_kind

        deadline = time.monotonic() + self.pod_wait
        while True:
            try:
                pods = [
                    p for p in core.list_namespaced_pod(namespace, label_selector=f"notebook-name={notebook}").items or []
                    if _owner_kind(p) in STOPPED_OWNERS
                ]
            except ApiException:
                return None
            if not pods or time.monotonic() >= deadline:
                return len(pods)
            time.sleep(self.poll_seconds)

    def _stage(self, job_id: str, stage: str) -> None:
        with self._lock:
            history.advance(self._jobs[job_id], stage)
            self.history.save()

    def _observe(self, job_id, text, **fields):
        with self._lock:
            history.observe(self._jobs[job_id], text, **fields)
            self.history.save()

    def _run(self, job_id: str, node: str, kwargs: Dict[str, Any]) -> None:
        try:
            result = self._run_operation(
                self.core_factory, "reboot", node,
                progress=lambda stage: self._stage(job_id, stage), **kwargs,
            )
        except Exception as exc:  # node_ops reports its own errors; this is a last resort
            result = {"status": "FAIL", "reason": f"執行異常 {type(exc).__name__}，請人工核對維護紀錄"}
        summary = {
            "status": result.get("status"),
            "reason": audit_text(result.get("reason"), 300) or None,
            "result": result.get("result"),
            "recovery_tool": result.get("recovery_tool"),
            "restore_schedulable": next((a["action"] == "uncordon" for a in result.get("actions", [])
                                         if a["action"] in ("uncordon", "preserve_original_cordon")), None),
            "blockers": _preflight_summary(result)["blockers"],
            **({"failure": _failure(result, node)} if result.get("status") != "OK" else {}),
        }
        with self._lock:
            job = self._jobs[job_id]
            history.finish(job, summary)
            if job["status"] == "failed" and job["stage"] != "precheck":
                job["manual"] = True
            try:
                self.history.save()
            except OSError:
                job["storage_error"] = True
                _log(event="history_write_failed", job=job_id)
        _log(event="reboot_finished", job=job_id, node=node, user=job["user"], result=summary)


class ExecutorError(RuntimeError):
    pass


class ExecutorClient:
    """Used by the web process: one request per connection over the executor's socket."""

    def __init__(self, path: str, timeout: float = 120.0):
        self.path = path
        self.timeout = timeout

    def call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(self.path)
                sock.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
                data = b""
                while not data.endswith(b"\n") and len(data) <= 4 * 1024 * 1024:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    data += chunk
        except OSError as exc:
            raise ExecutorError(f"重啟執行器無法連線：{type(exc).__name__}") from exc
        try:
            response = json.loads(data)
        except ValueError as exc:
            raise ExecutorError("重啟執行器回應格式錯誤") from exc
        if not isinstance(response, dict):
            raise ExecutorError("重啟執行器回應格式錯誤")
        return response


def _peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def make_server(executor: Executor, path: str, allow_uid: int) -> socketserver.UnixStreamServer:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            uid = _peer_uid(self.connection)
            if uid != allow_uid:
                _log(event="rejected_peer", uid=uid)
                return
            line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            try:
                if len(line) > MAX_REQUEST_BYTES:
                    raise ValueError("too large")
                request = json.loads(line)
            except ValueError:
                request = None
            try:
                response = executor.handle(request)
            except Exception as exc:
                # Never let socketserver print raw Kubernetes or SSH exceptions to the journal.
                response = {"ok": False, "error": "executor_error", "detail": type(exc).__name__}
            if isinstance(request, dict) and request.get("op") in (
                "preflight", "reboot", "host_check", "resume_plan", "resume"
            ):
                _log(
                    event=request["op"], node=request.get("node"), user=audit_text(request.get("user"), 64),

                    ok=response.get("ok"), error=response.get("error"), detail=response.get("detail"),
                    operation_id=clean_text(request.get("operation_id"), 64) or None,
                    job=(response.get("job") or {}).get("id"),
                    acknowledged_local_data=(response.get("job") or {}).get("acknowledged_local_data_uids") or None,
                )
            elif isinstance(request, dict) and request.get("op") == "notebook_stop":
                _log(
                    event="notebook_stop", user=clean_text(request.get("user"), 64) or None,
                    target=clean_text(f"{request.get('namespace')}/{request.get('notebook')}", 320),

                    ok=response.get("ok"), error=response.get("error"),
                    result=response.get("result"),
                )
            self.wfile.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    socket_path = Path(path)
    if socket_path.is_socket():
        socket_path.unlink()
    server = Server(str(socket_path), Handler)
    # The peer-uid check is the gate; the mode only lets the web account reach the socket.
    os.chmod(socket_path, 0o666)
    return server


def main(args: Any) -> int:
    from kubernetes import client, config

    if args.inventory:
        os.environ["KUBEFLOW_MCP_NODE_CONFIG"] = str(Path(args.inventory).resolve())
    if not os.environ.get("KUBEFLOW_MCP_NODE_CONFIG"):
        print("--inventory (node-maintenance nodes.json) is required for SSH reboot", file=sys.stderr)
        return 3
    config.load_kube_config(config_file=args.kubeconfig, context=args.context)
    executor = Executor(
        client.CoreV1Api, args.allow_node or [], timeout=args.timeout,
        custom_factory=client.CustomObjectsApi,
        allow_notebook_stop=getattr(args, "allow_notebook_stop", False),
        workload_namespaces=getattr(args, "workload_namespace", None) or (),
        allow_workload_vm_stop=getattr(args, "allow_workload_vm_stop", False),
        require_review=True, history_path=Path.home() / "reboot-jobs.json",
    )
    if not executor.allowed:
        print("give at least one --allow-node", file=sys.stderr)
        return 3
    server = make_server(executor, args.socket, args.allow_uid)
    _log(
        event="started", socket=args.socket, allowed_nodes=executor.allowed, allow_uid=args.allow_uid,
        notebook_stop=executor.allow_notebook_stop,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
