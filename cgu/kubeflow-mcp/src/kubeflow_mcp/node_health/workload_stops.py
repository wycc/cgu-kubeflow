"""Administrator-reviewed stop operations. The web process never gets cluster credentials."""

from __future__ import annotations
import copy
import re
import secrets
import threading
from datetime import datetime, timezone

from kubernetes.client import ApiException

from kubeflow_mcp.node_health.management import audit_text, REASON_MIN, REASON_MAX
from kubeflow_mcp.workload_control import WorkloadControl, PROTECTED


def _now():
    return datetime.now(timezone.utc).isoformat()


def _message(exc):
    if isinstance(exc, ApiException):
        return f"Kubernetes API 回覆 HTTP {exc.status}，請檢查權限及工作版本"
    if type(exc) is ValueError:
        return audit_text(str(exc), 240)
    return "無法核對工作狀態，請檢查執行器紀錄"


class StopQueue:
    def __init__(self, executor, namespaces, vm, log):
        self.executor = executor
        self.namespaces = sorted(set(namespaces))
        for ns in self.namespaces:
            if (
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", ns)
                or ns in PROTECTED
                or ns.startswith("kube-")
            ):
                raise ValueError("only explicit teaching namespaces are allowed")
        self.vm = vm
        self.log = log
        self.jobs = {}

    def control(self):
        e = self.executor
        return WorkloadControl(
            e.core_factory(), self.namespaces, e.allowed, e.allow_notebook_stop, self.vm
        )

    def handle(self, req):
        e = self.executor
        if not self.namespaces:
            return dict(ok=False, error="workload_stop_disabled")
        if req["op"] == "workload_status":
            with e._lock:
                job = self.jobs.get(str(req.get("id")))
                return (
                    dict(ok=True, job=copy.deepcopy(job))
                    if job
                    else dict(ok=False, error="unknown_job")
                )
        scope = req.get("node", "")
        if not isinstance(scope, str) or scope and scope not in e.allowed:
            return dict(ok=False, error="node_not_allowed")
        if req["op"] == "workload_plan":
            try:
                rows = [r for r, _, _ in self.control().catalog(scope)]
                with e._lock:
                    last = next(reversed(self.jobs.values()), None)
                    return dict(ok=True, items=rows, last=copy.deepcopy(last))
            except Exception as exc:
                return dict(
                    ok=False, error="workload_plan_failed", detail=_message(exc)
                )
        reason = audit_text(req.get("reason"), REASON_MAX)
        user = audit_text(req.get("user"), 64)
        selected = req.get("selected")
        if (
            not user
            or not isinstance(req.get("reason"), str)
            or len(reason) < REASON_MIN
            or req.get("notified") is not True
            or req.get("checkpoint") is not True
            or not isinstance(selected, list)
            or not 1 <= len(selected) <= (100 if scope else 1)
            or not all(
                isinstance(k, str) and re.fullmatch("[a-f0-9]{64}", k) for k in selected
            )
            or len(set(selected)) != len(selected)
            or not isinstance(req.get("confirm"), str)
            or not req["confirm"]
            or (scope and req["confirm"] != scope)
        ):
            return dict(
                ok=False,
                error="confirmation_required",
                detail="請重新核對工作、通知、持久化、原因及確認文字",
            )
        with e._lock:
            if e._running() or not e._notebook_lock.acquire(blocking=False):
                return dict(ok=False, error="busy", detail="另有維護或停止操作進行中")
            job = dict(
                id="stop-" + secrets.token_hex(10),
                user=user,
                node=scope,
                started_at=_now(),
                status="running",
                total=len(selected),
                done=[],
                current=None,
            )
            if len(self.jobs) >= 20:
                self.jobs.pop(next(iter(self.jobs)))
            self.jobs[job["id"]] = job
            result = copy.deepcopy(job)
        try:
            threading.Thread(
                target=self._run,
                args=(
                    job,
                    selected,
                    reason,
                    req["confirm"],
                    req.get("scratch") is True,
                ),
                name=job["id"],
                daemon=True,
            ).start()
        except Exception:
            with e._lock:
                self.jobs.pop(job["id"], None)
                e._notebook_lock.release()
            raise
        return dict(ok=True, job=result)

    def _run(self, job, selected, reason, confirm, scratch):
        e = self.executor

        def progress(row, done):
            with e._lock:
                job["current"] = None if done else row["target"]
                if done:
                    job["done"].append(row["target"])
            self.log(
                event="workload_stopped" if done else "workload_stop_requested",
                user=job["user"],
                job=job["id"],
                target=row["target"],
                effect=row["effect"],
                reason=reason,
            )

        try:
            self.control().execute(
                job["node"],
                selected,
                reason,
                progress,
                confirm=confirm,
                scratch=scratch,
            )
            status, detail = "succeeded", "已確認選取的工作停止"
        except Exception as exc:
            status, detail = "failed", _message(exc)
        finally:
            with e._lock:
                job.update(status=status, detail=detail, finished_at=_now())
                e._notebook_lock.release()
        self.log(
            event="workload_stop_finished",
            job=job["id"],
            user=job["user"],
            status=status,
            detail=detail,
        )
