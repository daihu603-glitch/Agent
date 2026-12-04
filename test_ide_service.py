"""Shared UI bridge regressions with isolated, offline host processes."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class BridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workbench-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "中文项目"
        self.project.mkdir()
        self.env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            self.env.pop(key, None)
        self.process = subprocess.Popen([sys.executable, str(ROOT / "ide_bridge.py"), "--project", str(self.project),
                                         "--data-dir", str(self.root / "data")],
                                        cwd=ROOT, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(self.close)
        self.lines = queue.Queue()
        def read():
            for line in self.process.stdout:
                self.lines.put(json.loads(line))
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        self.counter = 0

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.reader.join(timeout=2)
        for stream in (self.process.stdout, self.process.stderr):
            stream.close()

    def send(self, method, params=None):
        self.counter += 1
        self.process.stdin.write(json.dumps({"id": self.counter, "method": method, "params": params or {}}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        return self.counter

    def reply(self, request_id):
        events = []
        while True:
            message = self.lines.get(timeout=15)
            if message.get("id") == request_id:
                return message, events
            events.append(message)

    def test_discovery_skills_and_missing_key(self):
        result, _ = self.reply(self.send("status"))
        self.assertGreaterEqual(result["result"]["tools_count"], 100)
        self.assertFalse(result["result"]["key_configured"])
        result, _ = self.reply(self.send("tools"))
        self.assertIn("calculator", {item["name"] for item in result["result"]["tools"]})
        result, _ = self.reply(self.send("run", {"task": "检查项目"}))
        self.assertEqual(result["result"]["status"], "blocked")
        reports, _ = self.reply(self.send("reports"))
        self.assertEqual([item["event"] for item in reports["result"]["reports"]], ["blocked", "started"])
        self.assertNotIn("检查项目", json.dumps(reports))
        result, _ = self.reply(self.send("sessions"))
        self.assertEqual(result["result"]["sessions"], [])

    def test_calculator_and_project_file_boundary(self):
        result, _ = self.reply(self.send("call", {"name": "calculator", "arguments": {"expression": "6*7"}}))
        self.assertEqual(result["result"]["content"], "42")
        session_id = result["result"]["session_id"]
        history, _ = self.reply(self.send("history", {"session_id": session_id}))
        self.assertEqual(history["result"]["messages"][-1]["content"][0]["content"], "42")
        distilled, _ = self.reply(self.send("call", {"name": "distill_project_workflow", "arguments": {}}))
        self.assertEqual(json.loads(distilled["result"]["content"])["status"], "pending_review")
        result, _ = self.reply(self.send("call", {"name": "project_write_file", "arguments": {"root": "source", "path": "../escape", "content": "bad"}}))
        self.assertFalse(result["result"]["success"])
        self.assertFalse((self.root / "escape").exists())

    def test_guarded_tool_denied_by_host_reply(self):
        request_id = self.send("call", {"name": "run_project_command", "arguments": {"root": "source", "argv": ["python", "--version"]}})
        while True:
            event = self.lines.get(timeout=15)
            if event.get("event") == "approval":
                break
        approval_id = event["data"]["approval_id"]
        self.send("approval", {"approval_id": approval_id, "allowed": False})
        result, _ = self.reply(request_id)
        self.assertEqual(result["result"]["error_code"], "AUTHORIZATION_REQUIRED")

    def test_model_settings_apply_and_reject_secret_fields(self):
        settings = {"provider": "openai-compatible", "model": "local-model", "base_url": "http://127.0.0.1:11434/v1", "api_key_env": "WORKBENCH_TEST_MISSING_KEY"}
        result, _ = self.reply(self.send("model_set", settings))
        self.assertEqual(result["result"]["model"], "local-model")
        result, _ = self.reply(self.send("status"))
        self.assertEqual(result["result"]["provider"], "openai-compatible")
        self.assertEqual(result["result"]["key_env"], settings["api_key_env"])
        result, _ = self.reply(self.send("run", {"task": "test new profile"}))
        self.assertEqual(result["result"]["status"], "blocked")
        self.assertIn(settings["api_key_env"], result["result"]["text"])
        stored = json.loads((self.root / "data/model-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["schema_version"], 2)
        self.assertEqual({key: stored["models"][0][key] for key in settings}, settings)
        self.assertGreaterEqual(len(stored["models"]), 8)
        result, _ = self.reply(self.send("model_set", {**settings, "api_key": "fixture-secret"}))
        self.assertIn("error", result)
        self.assertNotIn("fixture-secret", (self.root / "data/model-settings.json").read_text())

    def test_multi_models_and_team_preflight_over_real_bridge(self):
        result, _ = self.reply(self.send("models_get"))
        registry = result["result"]
        self.assertEqual(len(registry["models"]), 8)
        registry["roles"]["reviewer"] = registry["models"][7]["id"]
        result, _ = self.reply(self.send("models_set", registry))
        self.assertEqual(result["result"]["roles"]["reviewer"], registry["models"][7]["id"])
        result, _ = self.reply(self.send("team_run", {"task": "offline preflight only"}))
        self.assertEqual(result["result"]["status"], "blocked")
        self.assertEqual(result["result"]["stages"], [])
        result, _ = self.reply(self.send("sessions"))
        self.assertEqual(result["result"]["sessions"], [])
        result, _ = self.reply(self.send("models_set", {**registry, "api_key": "must-not-save"}))
        self.assertIn("error", result)
        self.assertNotIn("must-not-save", (self.root / "data/model-settings.json").read_text())

    def test_imported_workflow_requires_separate_approval(self):
        content = json.dumps({"type": "project_workflow_candidate", "task": "Python build", "source_session": "external", "steps": [{"tool": "calculator"}]})
        result, _ = self.reply(self.send("experience", {"action": "import", "document": {"schema_version": 1, "workflows": [content]}}))
        candidate = result["result"]["candidate_ids"][0]
        result, _ = self.reply(self.send("experience", {"action": "search", "query": "Python"}))
        self.assertEqual(result["result"]["workflows"], [])
        self.reply(self.send("memory", {"action": "approve", "id": candidate}))
        result, _ = self.reply(self.send("experience", {"action": "search", "query": "Python"}))
        self.assertEqual(result["result"]["workflows"][0]["tools"], ["calculator"])

    def test_pending_memory_not_automatically_approved(self):
        result, _ = self.reply(self.send("call", {"name": "propose_memory", "arguments": {"content": "fixture pending note"}}))
        self.assertTrue(result["result"]["success"])
        result, _ = self.reply(self.send("memory", {"action": "list"}))
        self.assertEqual(result["result"]["memories"], [])
        result, _ = self.reply(self.send("memory", {"action": "pending"}))
        memory_id = result["result"]["memories"][0]["memory_id"]
        result, _ = self.reply(self.send("memory", {"action": "approve", "id": memory_id}))
        self.assertEqual(result["result"]["memories"][0]["memory_id"], memory_id)


if __name__ == "__main__":
    unittest.main()
