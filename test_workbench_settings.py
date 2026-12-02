"""Offline configuration, isolation and pre-dispatch cancellation regressions."""
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock
from model_settings import validate_model, atomic_json

SETTINGS = dict(provider="openai-compatible", model="offline-model", base_url="http://localhost:9999/v1", api_key_env="OFFLINE_TEST_KEY")


class SettingsTests(unittest.TestCase):
    def test_validation_and_atomic_failure(self):
        self.assertEqual(validate_model(SETTINGS), SETTINGS)
        for values in ({"api_key_env": "sk-secret-value"}, {"api_key": "secret"},
                       {"base_url": "https://user:pass@host/v1"}, {"base_url": "file:///tmp"},
                       {"base_url": "https://host/v1?key=secret"}, {"base_url": "https://host:bad"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_model({**SETTINGS, **values})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            atomic_json(path, SETTINGS)
            with patch("model_settings.os.replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    atomic_json(path, {**SETTINGS, "model": "changed"})
            self.assertEqual(json.loads(path.read_text()), SETTINGS)
            self.assertEqual(len(list(path.parent.iterdir())), 1)

    def test_core_settings_explicit_client_and_isolation(self):
        from ide_service import HostCore
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for name in ("a", "b"):
                (base / name).mkdir()
            first = HostCore(base / "a", base / "data")
            first.dispatch("model_set", SETTINGS)
            first_workspace = first.workspace
            (first_workspace / "private.txt").write_text("a")
            second = HostCore(base / "b", base / "data")
            self.assertNotEqual(first_workspace, second.workspace)
            self.assertFalse((second.workspace / "private.txt").exists())
            self.assertEqual(second.dispatch("model_get")["model"], SETTINGS["model"])
            second.dispatch("model_set", SETTINGS)
            with self.assertRaises(ValueError):
                second.dispatch("run", {"task": "x", "session_id": "old"})
            session_id = second.store.create("new")
            second.store.save(session_id, {"messages": [], "tool_calls": [], "last_status": "completed"})
            runner = Mock(session_id=session_id, usage={}, tool_calls=[], last_status="completed")
            runner.run.return_value = "offline"
            client = object()
            with patch.dict(os.environ, {"OFFLINE_TEST_KEY": "offline-test-only"}), patch("model_client.create_model_client", return_value=client) as factory, patch.object(second.agent_module, "Agent", return_value=runner) as agent:
                result = second.dispatch("run", {"task": "test"})
                self.assertEqual(result["text"], "offline")
                factory.assert_called_once_with(SETTINGS["provider"], SETTINGS["base_url"], SETTINGS["api_key_env"])
                self.assertIs(agent.call_args.kwargs["client"], client)
                self.assertEqual(agent.call_args.kwargs["model"], SETTINGS["model"])
            self.assertNotIn("offline-test-only", second.model_path.read_text())
            with patch.dict(os.environ, {"OFFLINE_TEST_KEY": "offline-test-only"}), patch("model_client.create_model_client", return_value=client), patch.object(second.agent_module, "Agent", return_value=runner), patch("project_experience.distill_session", side_effect=ValueError("SQLite locked")):
                result = second.dispatch("run", {"task": "task completed before distillation"})
            self.assertEqual(result["text"], "offline")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["experience"]["status"], "save_failed")

    def test_cancel_between_thread_start_and_dispatch(self):
        from ide_bridge import Bridge
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            output = io.StringIO()
            bridge = Bridge(base, base / "data", output)
            entered, release = threading.Event(), threading.Event()
            execute = bridge.execute
            def delayed(*args):
                entered.set()
                release.wait(5)
                execute(*args)
            bridge.execute = delayed
            with patch.object(bridge.core, "_call") as call:
                bridge.handle({"id": 1, "method": "call", "params": {"name": "calculator"}})
                self.assertTrue(entered.wait(5))
                bridge.handle({"id": 2, "method": "cancel"})
                release.set()
                bridge.worker.join(5)
                call.assert_not_called()
            replies = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(next(item for item in replies if item.get("id") == 1)["result"]["status"], "cancelled")
            # Synchronous callers start a fresh call after a previous cancel.
            result = bridge.core.dispatch("call", {"name": "calculator", "arguments": {"expression": "6*7"}})
            self.assertEqual(result["content"], "42")
            bridge.close()
