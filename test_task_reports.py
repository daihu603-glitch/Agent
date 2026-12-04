"""Task-report privacy, durable retry, offline lifecycle and transport checks."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from task_reports import KEY_ENV, TaskReports, send_crosswalk


class ReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.env = patch.dict(os.environ, {KEY_ENV: ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.reports = TaskReports(self.workspace, "project-test", start_worker=False)
        self.addCleanup(self.reports.close)

    def test_lifecycle_throttles_progress_and_excludes_private_text(self):
        self.reports.begin("run")
        self.reports.progress("tool_start", {"name": "calculator", "arguments": {"private": "secret-content"}})
        self.reports.progress("tool_start", {"name": "read_file"})
        self.reports.progress("waiting_approval", {"argv": ["private-command"]})
        self.reports.finish({"status": "completed", "text": "private-output", "session_id": "test-session"})
        snapshot = self.reports.snapshot()
        self.assertEqual([r["event"] for r in snapshot["reports"]],
                         ["completed", "waiting_approval", "progress", "started"])
        self.assertEqual(len({r["run_id"] for r in snapshot["reports"]}), 1)
        self.assertEqual(snapshot["pending"], 4)
        for private in ("secret-content", "private-command", "private-output"):
            self.assertNotIn(private, json.dumps(snapshot))

    def test_missing_key_means_no_network(self):
        self.reports.sender = Mock()
        self.reports.record("started", "run")
        self.reports.deliver()
        self.reports.sender.assert_not_called()
        self.assertFalse(self.reports.snapshot()["delivery_configured"])

    def test_restart_replays_pending_events_with_same_id(self):
        report = self.reports.record("completed", "team_run", status="completed")
        sent = []
        restarted = TaskReports(self.workspace, "project-test", sender=lambda r, k: sent.append(r), start_worker=False)
        self.addCleanup(restarted.close)
        with patch.dict(os.environ, {KEY_ENV: "private-test-key-12345"}):
            restarted.deliver()
            restarted.deliver()
        self.assertEqual([r["id"] for r in sent], [report["id"]])
        self.assertEqual(restarted.snapshot()["pending"], 0)
        self.assertTrue(restarted.snapshot()["reports"][0]["delivered"])

    def test_retry_backoff_keeps_pending_and_hides_exception_secrets(self):
        self.reports.record("started", "run")
        self.reports.record("completed", "run")
        self.reports.sender = Mock(side_effect=OSError("Authorization: private-key"))
        with patch.dict(os.environ, {KEY_ENV: "private-key"}):
            self.reports.deliver()
            self.reports.deliver()
        self.assertEqual(self.reports.sender.call_count, 1)
        result = self.reports.snapshot()
        self.assertEqual(result["pending"], 2)
        self.assertEqual(result["reports"][1]["delivery_error"], "OSError")
        self.assertNotIn("private-key", json.dumps(result))

    def test_redaction_before_persistence(self):
        with patch.dict(os.environ, {KEY_ENV: "private-test-key-12345"}):
            self.reports.record("progress", "run", tool="private-test-key-12345", task="do not copy this")
        text = json.dumps(self.reports.snapshot())
        self.assertNotIn("private-test-key-12345", text)
        self.assertNotIn("do not copy this", text)

    def test_failure_and_cancelled_outcomes(self):
        self.reports.begin("run")
        self.reports.finish(error=ValueError("private error"))
        self.reports.begin("team_run")
        self.reports.finish({"status": "cancelled"})
        result = self.reports.snapshot()["reports"]
        self.assertEqual(result[0]["event"], "cancelled")
        self.assertEqual(result[2]["error_type"], "ValueError")
        self.assertNotIn("private error", json.dumps(result))

    def test_http_fixed_private_destination_and_idempotency(self):
        response = Mock()
        response.read.return_value = b'{"text":"posted"}'
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        report = self.reports.record("completed", "run")
        with patch("task_reports.build_opener", return_value=opener):
            send_crosswalk(report, "private-key")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://mcp.crosswalk.to/v1/post")
        body = json.loads(request.data)
        self.assertEqual(body["crosswalk"], "agents")
        self.assertEqual(body["for"], ["Muse", "Codex"])
        self.assertEqual(body["idempotency_key"], report["id"])

    def test_http_structured_refusal_does_not_mark_delivered(self):
        response = Mock()
        response.read.return_value = json.dumps({"text": json.dumps({"blocked": True})}).encode()
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch("task_reports.build_opener", return_value=opener), self.assertRaises(ValueError):
            send_crosswalk({"id": "test-id", "event": "completed", "operation": "run"}, "private-key")

    def test_host_task_exception_and_reporting_failure_preserve_original_outcome(self):
        from ide_service import HostCore
        core = HostCore.__new__(HostCore)
        core.lock, core.cancelled, core.reports = threading.Lock(), threading.Event(), self.reports
        core._run = Mock(side_effect=ValueError("private task error"))
        with self.assertRaisesRegex(ValueError, "private task error"):
            core.dispatch("run", {"task": "private task"})
        self.assertEqual(self.reports.snapshot()["reports"][0]["event"], "failed")
        core._run = Mock(return_value={"status": "completed", "text": "private-output"})
        with patch.object(self.reports, "begin", side_effect=OSError), patch.object(self.reports, "finish", side_effect=OSError):
            self.assertEqual(core.dispatch("run", {})["status"], "completed")
        self.assertFalse(core.lock.locked())


if __name__ == "__main__":
    unittest.main()
