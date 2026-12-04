"""Durable task reports, with optional delivery to the user's private Crosswalk.

No model output, task text, command arguments or file contents are published.
The standard-library HTTP worker never holds up task execution.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENDPOINT = "https://mcp.crosswalk.to/v1/post"
KEY_ENV = "AGENT_REPORT_CROSSWALK_KEY"
EVENT_LABELS = {"started": "任务开始", "progress": "任务进展", "waiting_approval": "等待本机确认",
                "completed": "执行完成", "failed": "执行失败", "blocked": "任务受阻", "cancelled": "任务已取消"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_crosswalk(report: dict, key: str) -> None:
    """Fixed private board and host; idempotent retries, no remote commands."""
    body = {"crosswalk": "agents", "for": ["Muse", "Codex"], "kind": "report",
            "brief": f"Agent · {EVENT_LABELS.get(report['event'], report['event'])} · {report['operation']}",
            "body": json.dumps(report, ensure_ascii=False),
            "idempotency_key": report["id"]}
    request = Request(ENDPOINT, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                      {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Oversized delivery response")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise ValueError("Invalid delivery response")
        # REST normally reports refusals as HTTP errors; also reject structured refusals.
        try:
            detail = json.loads(data["text"])
        except ValueError:
            detail = None
        if isinstance(detail, dict) and (detail.get("blocked") or detail.get("error") or detail.get("success") is False):
            raise ValueError("Delivery refused")


class TaskReports:
    def __init__(self, workspace: Path, project_id: str, *, sender=send_crosswalk, start_worker=True):
        from runtime_support import _HOST_SECRET_ENVS
        _HOST_SECRET_ENVS.add(KEY_ENV)
        self.path = Path(workspace) / "task-reports.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.project_id, self.sender = project_id, sender
        self.wake, self.stopped = threading.Event(), threading.Event()
        self.local = threading.local()
        self.delivery_lock = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reports (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '')""")
        self.worker = None
        if start_worker:
            self.worker = threading.Thread(target=self._work, daemon=True, name="agent-report-delivery")
            self.worker.start()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=1)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, event: str, operation: str, **metadata) -> dict:
        from runtime_support import redact_data
        # A strict allowlist prevents task text and nested tool arguments reaching the board.
        safe = {key: str(value)[:120] for key, value in metadata.items()
                if key in {"status", "tool", "phase", "error_type", "session_id", "run_id"}
                and isinstance(value, (str, int, bool))}
        report = redact_data({"id": uuid.uuid4().hex, "project_id": self.project_id,
                              "at": time.time(), "event": event, "operation": operation, **safe})
        with self._db() as db:
            db.execute("INSERT INTO reports(id,payload) VALUES(?,?)",
                       (report["id"], json.dumps(report, ensure_ascii=False)))
        self.wake.set()
        return report

    def begin(self, operation: str):
        self.local.run_id, self.local.operation = uuid.uuid4().hex, operation
        self.local.progress_at = 0.0
        self.record("started", operation, run_id=self.local.run_id)

    def progress(self, event: str, data: dict):
        if not getattr(self.local, "run_id", None):
            return
        if event not in {"tool_start", "team_stage", "waiting_approval"}:
            return
        now = time.monotonic()
        if event != "waiting_approval" and now - self.local.progress_at < 30:
            return
        self.local.progress_at = now
        self.record("waiting_approval" if event == "waiting_approval" else "progress",
                    self.local.operation, run_id=self.local.run_id,
                    tool=data.get("name"), phase=data.get("phase"), status=data.get("status"))

    def finish(self, result=None, error=None):
        if not getattr(self.local, "run_id", None):
            return
        try:
            status = "failed" if error else (result or {}).get("status", "completed")
            if (result or {}).get("success") is False and status == "completed":
                status = "failed"
            self.record(status, self.local.operation, run_id=self.local.run_id, status=status,
                        session_id=(result or {}).get("session_id"),
                        error_type=type(error).__name__ if error else None)
        finally:
            self.local.run_id = None

    def snapshot(self, limit=20):
        limit = min(100, max(1, int(limit)))
        with self._db() as db:
            rows = db.execute("SELECT payload,sent,attempts,error FROM reports ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
            pending = db.execute("SELECT count(*) FROM reports WHERE sent=0").fetchone()[0]
        return {"delivery_configured": bool(os.environ.get(KEY_ENV)), "pending": pending,
                "reports": [{**json.loads(row[0]), "delivered": bool(row[1]),
                             "attempts": row[2], "delivery_error": row[3]} for row in rows]}

    def deliver(self, limit=20):
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            return
        # Also add this credential to the shared redactor before any report is sent.
        from runtime_support import _HOST_SECRET_ENVS, redact_data
        _HOST_SECRET_ENVS.add(KEY_ENV)
        with self.delivery_lock:
            self._deliver(key, redact_data, limit)

    def _deliver(self, key, redact_data, limit):
        with self._db() as db:
            rows = db.execute("SELECT id,payload,attempts,retry_at FROM reports WHERE sent=0 ORDER BY seq LIMIT ?",
                              (min(100, max(1, limit)),)).fetchall()
        for report_id, payload, attempts, retry_at in rows:
            if self.stopped.is_set() or retry_at > time.time():
                break
            try:
                self.sender(redact_data(json.loads(payload)), key)
            except Exception as error:
                # Never persist exception messages, URLs, response bodies or headers.
                with self._db() as db:
                    db.execute("UPDATE reports SET attempts=attempts+1,retry_at=?,error=? WHERE id=?",
                               (time.time() + min(300, 5 * 2 ** min(attempts, 6)), type(error).__name__, report_id))
                break  # Keep ordering and avoid hammering a broken endpoint.
            else:
                with self._db() as db:
                    db.execute("UPDATE reports SET sent=1,attempts=attempts+1,error='' WHERE id=?", (report_id,))

    def _work(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                self.deliver()
            except Exception:
                pass  # Local task execution stays independent from notification failures.
            self.wake.wait(5)

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path, help="Host workspace containing task-reports.sqlite3")
    parser.add_argument("--flush", action="store_true", help="Try pending delivery with the key in the environment")
    options = parser.parse_args()
    reports = TaskReports(options.workspace, "cli", start_worker=False)
    if options.flush:
        reports.deliver()
    print(json.dumps(reports.snapshot(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
