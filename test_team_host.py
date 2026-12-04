import copy
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ide_service import HostCore


class SDK:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.messages = self

    def create(self, **request):
        self.requests.append(copy.deepcopy(request))
        return next(self.responses)


def text(value):
    return {"content": [{"type": "text", "text": value}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 2, "output_tokens": 3}}


def call(name, arguments):
    return {"content": [{"type": "tool_use", "id": "one", "name": name, "input": arguments}],
            "stop_reason": "tool_use"}


class TeamHostTests(unittest.TestCase):
    def setUp(self):
        import agent
        import tools
        import capability_hub
        from execution_policy import SAFE_TOOLS
        from runtime_support import _HOST_SECRET_ENVS
        runtime_paths = [(module, module.WORKSPACE) for name, module in tuple(sys.modules.items())
                         if module is not None and (name in {"tools", "manage", "workflow"} or name.startswith("tools_"))
                         and hasattr(module, "WORKSPACE")]
        saved_registry, roots = dict(tools._REGISTRY), dict(tools._PROJECT_ROOTS)
        safe, secrets, catalog = set(SAFE_TOOLS), set(_HOST_SECRET_ENVS), capability_hub._catalog
        old_workspace_env = os.environ.get("AGENT_WORKSPACE")
        def restore():
            for module, path in runtime_paths:
                module.WORKSPACE = path
            tools._REGISTRY.clear()
            tools._REGISTRY.update(saved_registry)
            tools._PROJECT_ROOTS.clear()
            tools._PROJECT_ROOTS.update(roots)
            SAFE_TOOLS.clear()
            SAFE_TOOLS.update(safe)
            _HOST_SECRET_ENVS.clear()
            _HOST_SECRET_ENVS.update(secrets)
            capability_hub._catalog = catalog
            if old_workspace_env is None:
                os.environ.pop("AGENT_WORKSPACE", None)
            else:
                os.environ["AGENT_WORKSPACE"] = old_workspace_env
        self.addCleanup(restore)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.events = []
        self.approvals = []
        self.core = HostCore(self.project, self.root / "data", emit=lambda e, d: self.events.append((e, d)),
                             approval=lambda operation: self.approvals.append(operation) or False)
        self.addCleanup(self.core.close)
        registry = self.core.dispatch("models_get")
        for index, profile in enumerate(registry["models"]):
            profile.update(model=f"fixture-{index}", api_key_env="TEAM_OFFLINE_KEY")
        for index, role in enumerate(registry["roles"]):
            registry["roles"][role] = registry["models"][index]["id"]
        self.core.dispatch("models_set", registry)
        self.registry = registry

    def test_real_agent_sessions_routing_handoff_and_permissions(self):
        clients = [SDK(text("plan")), SDK(text("requirements")),
                   SDK(call("project_write_file", {"root": "source", "path": "app.py", "content": "print(42)\n"}), text("developed")),
                   SDK(call("run_project_command", {"root": "source", "argv": ["python", "app.py"]}), text("test denied; not verified")),
                   SDK(text("reviewed")), SDK(text("summary: tests not verified"))]
        old_session = self.core.store.create()
        self.core.current_session = old_session
        with patch.dict(os.environ, {"TEAM_OFFLINE_KEY": "offline-secret-value"}), \
                patch("model_client.create_model_client", side_effect=clients) as factory:
            result = self.core.dispatch("team_run", {"task": "create simple app"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(factory.call_count, 6)
        self.assertEqual((self.project / "app.py").read_text(), "print(42)\n")
        self.assertEqual(len(self.approvals), 1)
        self.assertEqual(result["tool_calls"][-1]["error_code"], "AUTHORIZATION_REQUIRED")
        self.assertEqual(result["usage"], {"input_tokens": 12, "output_tokens": 18})
        self.assertEqual(len({stage["session_id"] for stage in result["stages"]}), 6)
        self.assertEqual(self.core.current_session, old_session)
        expected = ["fixture-0", "fixture-1", "fixture-2", "fixture-3", "fixture-4", "fixture-0"]
        self.assertEqual([sdk.requests[0]["model"] for sdk in clients], expected)
        for index in (0, 1, 4, 5):
            self.assertNotIn("project_write_file", {tool["name"] for tool in clients[index].requests[0]["tools"]})
            self.assertNotIn("run_project_command", {tool["name"] for tool in clients[index].requests[0]["tools"]})
        self.assertIn("developed", json.dumps(clients[3].requests[0]["messages"]))
        self.assertTrue(any(e == "team_stage" for e, _ in self.events))
        saved = Path(result["report_path"]).read_text(encoding="utf-8")
        self.assertNotIn("offline-secret-value", saved)
        self.assertIn("AUTHORIZATION_REQUIRED", saved)

    def test_team_writes_and_runs_actual_python_test_after_approval(self):
        clients = [SDK(text("plan")), SDK(text("requirements: add two numbers")),
                   SDK(call("project_write_file", {"root": "source", "path": "calc.py",
                            "content": "def add(a, b):\n    return a + b\n"}), text("calc.py ready")),
                   SDK(call("run_project_command", {"root": "source", "argv": ["python", "-c",
                            "import calc; assert calc.add(2, 3) == 5; assert calc.add(-2, 2) == 0; print('TEAM_TEST_PASS')"]}),
                       text("test passed, two assertions")), SDK(text("reviewed")), SDK(text("complete"))]
        self.core.approval = lambda operation: self.approvals.append(operation) or True
        with patch.dict(os.environ, {"TEAM_OFFLINE_KEY": "offline-secret-value"}), \
                patch("model_client.create_model_client", side_effect=clients):
            result = self.core.dispatch("team_run", {"task": "implement and test add"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.approvals), 1)
        execution = result["stages"][3]["tool_calls"][0]
        self.assertTrue(execution["success"], execution)
        self.assertIn("TEAM_TEST_PASS", execution["result"])
        self.assertTrue((self.project / "calc.py").exists())

    def test_registry_persists_and_unknown_tools_do_not_start_team(self):
        self.assertEqual(json.loads(self.core.model_path.read_text(encoding="utf-8")), self.registry)
        with patch("model_client.create_model_client") as factory:
            with self.assertRaises(ValueError):
                self.core.dispatch("team_run", {"task": "test", "allowed_tools": ["unknown"]})
            factory.assert_not_called()
        self.core.lock.acquire()
        try:
            with self.assertRaises(ValueError):
                self.core.dispatch("models_set", self.registry)
        finally:
            self.core.lock.release()

    def test_readonly_role_cannot_call_write_even_if_model_requests_it(self):
        clients = [SDK(call("project_write_file", {"root": "source", "path": "forbidden.py", "content": "bad"}),
                       text("write refused")), *[SDK(text("done")) for _ in range(5)]]
        with patch.dict(os.environ, {"TEAM_OFFLINE_KEY": "offline-secret-value"}), \
                patch("model_client.create_model_client", side_effect=clients):
            result = self.core.dispatch("team_run", {"task": "test readonly boundary"})
        self.assertEqual(result["status"], "completed")
        self.assertFalse((self.project / "forbidden.py").exists())
        self.assertFalse(result["tool_calls"][0]["success"])
        self.assertEqual(self.approvals, [])

    def test_close_during_model_request_preserves_interrupted_report(self):
        entered, release = threading.Event(), threading.Event()
        results = []
        class BlockingSDK(SDK):
            def create(inner, **request):
                entered.set()
                release.wait(10)
                return text("late answer")
        with patch.dict(os.environ, {"TEAM_OFFLINE_KEY": "offline-secret-value"}), \
                patch("model_client.create_model_client", return_value=BlockingSDK()):
            worker = threading.Thread(target=lambda: results.append(self.core.dispatch("team_run", {"task": "close test"})))
            worker.start()
            try:
                self.assertTrue(entered.wait(10))
                self.core.close()
                reports = list((self.core.workspace / "team_runs").glob("*.json"))
                self.assertEqual(len(reports), 1)
                report = json.loads(reports[0].read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "interrupted")
                self.assertTrue(report["stages"][0]["session_id"])
            finally:
                release.set()
                worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0]["status"], "cancelled")
            self.assertEqual(json.loads(reports[0].read_text(encoding="utf-8"))["status"], "interrupted")

    def test_cancellation_retains_completed_stage(self):
        clients = [SDK(text("plan")), SDK(text("requirements"))]
        def event(name, data):
            self.events.append((name, data))
            if name == "team_stage" and data.get("status") == "completed":
                self.core.cancelled.set()
        self.core.emit = event
        with patch.dict(os.environ, {"TEAM_OFFLINE_KEY": "offline-secret-value"}), \
                patch("model_client.create_model_client", side_effect=clients) as factory:
            result = self.core.dispatch("team_run", {"task": "test cancellation"})
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(result["stages"][0]["status"], "completed")
        self.assertEqual(json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
