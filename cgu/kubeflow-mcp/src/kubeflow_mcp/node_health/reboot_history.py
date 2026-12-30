"""Executor-owned, bounded reboot snapshots. Restart never replays a mutation."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .management import STEP_TEXT, _SSH_STEPS, clean_text

LIMIT = 20
LOG_LIMIT = 16  # rows per step; the whole history must stay below the client's 4 MiB reply cap
HINTS = {
    "precheck": "核對 SSH、API 權限與控制器，重新預檢。",
    "cordon": "核對 Node UID、排程與維護紀錄。",
    "drain": "檢查停止註記、VMI、PDB 與終止中的 Pod，勿強制刪除。",
    "wait_replacements": "檢查 Pending Pod 的排程事件、配額及 PVC 掛載。",
    "reboot": "先查主機 Boot ID 和電源狀態，勿重送指令。",
    "wait_ready": "核對 SSH、Boot ID、kubelet、runtime、GPU 與 Node conditions。",
    "uncordon": "核對 Node 排程狀態與維護紀錄，健康後才人工恢復。",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def begin(job, timeout):
    job.update(
        updated_at=job["started_at"],
        timeout_seconds=timeout,
        stopped=[],
        events=[],
        steps=[
            {
                "id": k,
                "label": STEP_TEXT[k],
                "text": text.format(node=job["node"]),
                "status": "pending",
                "started_at": None,
                "finished_at": None,
            }
            for k, text in _SSH_STEPS
        ],
    )
    advance(job, "precheck")


def current(job):
    return next(step for step in job["steps"] if step["id"] == job["stage"])


def advance(job, stage):
    at = now()
    previous = current(job)
    if previous["status"] == "running" and previous["id"] != stage:
        previous.update(status="done", finished_at=at, retry=False, result="已完成")
    job.update(stage=stage, updated_at=at)
    step = current(job)
    step.update(
        status="running",
        started_at=step["started_at"] or at,
        detail=step["text"],
        hint=HINTS[stage],
        retry=False,
        checks=0,
    )


def log(step, text, at, wait):
    """One row per distinct action. Polling repeats the same few for minutes, so count those."""
    rows = step.setdefault("log", [])
    text = text[:240]
    row = next((r for r in rows if r["text"] == text), None)
    if row:
        row.update(last=at, count=row["count"] + 1)
        return
    if len(rows) >= LOG_LIMIT:
        rows.remove(next((r for r in rows if r["wait"]), rows[0]))
    rows.append({"text": text, "at": at, "last": at, "count": 1, "wait": wait})


def observe(job, text, **fields):
    at = now()
    step = current(job)
    text = clean_text(text, 320)
    step.update(
        detail=text, checked_at=at, retry=fields.get("retry", False), checks=step["checks"] + 1
    )
    if step["retry"]:
        step["last_wait"] = text
    log(step, text, at, step["retry"])
    for k in ("ip", "command_at", "ssh_exit"):
        if k in fields:
            job[k] = fields[k]
    if fields.get("stopped"):
        job["stopped"].append(fields["stopped"])
    event = {"stage": job["stage"], "at": at, "detail": text}
    if not job["events"] or job["events"][-1]["detail"] != text:
        job["events"] = job["events"][-19:] + [event]
    job["updated_at"] = at


def finish(job, summary, interrupted=False):
    at = now()
    ok = summary.get("status") == "OK"
    reason = summary.get("reason") or ""
    timed_out = any(term in reason.lower() for term in ("timed out", "deadline expired", "timeout"))
    state = "manual" if interrupted else "done" if ok else "timeout" if timed_out else "failed"
    step = current(job)
    step.update(status=state, finished_at=at, retry=False, result="已完成" if ok else reason)
    job.update(
        status="succeeded" if ok else "failed",
        finished_at=at,
        updated_at=at,
        timed_out=timed_out,
        manual=interrupted or bool(summary.get("recovery_tool")),
        result=summary,
    )


class History:
    """Used under the executor lock. Do not persist free-form operator input or SSH output."""

    def __init__(self, path):
        self.path = Path(path) if path else None
        self.jobs = {}
        if self.path and self.path.exists():
            self.jobs = json.loads(self.path.read_text(encoding="utf-8"))
            for job in self.jobs.values():
                if job["status"] == "running":
                    finish(
                        job,
                        {
                            "status": "FAIL",
                            "reason": "執行器中斷，結果未知，請核對維護紀錄與主機，禁止自動重送",
                            "failure": {"failed_step": job["stage"]},
                        },
                        interrupted=True,
                    )
            self.save()

    def save(self):
        if not self.path:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=self.path.parent, mode="w", encoding="utf-8", delete=False
        ) as f:
            try:
                json.dump(self.jobs, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
                os.replace(f.name, self.path)
            finally:
                Path(f.name).unlink(missing_ok=True)
