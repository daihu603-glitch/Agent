"""Integrated offline runtime checks; scripted inference is not a model evaluation."""
from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

import agent
import capability_hub
import manage
import tools
import tools_development
import tools_delivery
from capability_hub import SkillsCatalog
from evolution import EvolutionJournal
from session_runtime import SessionStore


class SDK:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.messages = self

    def create(self, **request):
        self.requests.append(copy.deepcopy(request))
        return next(self.responses)


def text(value="done"):
    return {"content": [{"type": "text", "text": value}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 2, "output_tokens": 3}}


def calls(*items):
    return {"content": [{"type": "tool_use", "id": name + str(index), "name": name, "input": arguments}
                        for index, (name, arguments) in enumerate(items)], "stop_reason": "tool_use"}


class RuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-integration-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = SessionStore(self.root, "alpha")
        self.enterContext(patch.dict(tools._PROJECT_ROOTS, {}, clear=True))
        tools.register_project_root(str(self.root), "app")

    def runner(self, sdk, **kwargs):
        return agent.Agent(client=sdk, model="fixture", provider="anthropic", verbose=False,
                           allowed_tools=kwargs.pop("allowed_tools", {"calculator"}), **kwargs)

    def test_save_resume_keeps_usage_and_original_history(self):
        first = self.runner(SDK(text("first answer")), session_store=self.store, session_id="chat")
        self.assertEqual(first.run("first task"), "first answer")
        sdk = SDK(text("second answer"))
        second = self.runner(sdk, session_store=self.store, session_id="chat", resume=True)
        self.assertEqual(second.run("second task"), "second answer")
        self.assertIn("first task", json.dumps(sdk.requests))
        self.assertEqual(second.lifetime_usage, {"input_tokens": 4, "output_tokens": 6})
        self.assertEqual(len(self.store.load("chat")["messages"]), 4)

    def test_resume_never_replays_interrupted_command(self):
        self.store.create("interrupted")
        self.store.save("interrupted", {"provider": "anthropic", "model": "fixture", "messages": [
            {"role": "user", "content": "run build"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "pending",
              "name": "run_project_command", "input": {"root": "app", "argv": ["python", "--version"]}}]}]})
        sdk = SDK(text())
        runner = self.runner(sdk, session_store=self.store, session_id="interrupted", resume=True)
        with patch.object(tools, "execute_tool") as execute:
            runner.run("check state first")
        execute.assert_not_called()
        pair = sdk.requests[0]["messages"][2]["content"][0]
        self.assertEqual(pair["tool_use_id"], "pending")
        self.assertTrue(pair["is_error"])
        self.assertIn("未知", pair["content"])

    def test_completed_result_survives_interruption_mid_batch(self):
        from tool_results import ToolResult
        sdk = SDK(calls(("calculator", {"expression": "1+1"}),
                        ("calculator", {"expression": "2+2"})))
        runner = self.runner(sdk, session_store=self.store, session_id="mid-batch")
        with patch.object(tools, "execute_tool", side_effect=[ToolResult(True, "2"), KeyboardInterrupt()]), \
                self.assertRaises(KeyboardInterrupt):
            runner.run("calculate two values")
        resumed = self.runner(SDK(text()), session_store=self.store, session_id="mid-batch", resume=True)
        results = resumed.messages[-1]["content"]
        self.assertEqual([item["tool_use_id"] for item in results], ["calculator0", "calculator1"])
        self.assertEqual(results[0]["content"], "2")
        self.assertFalse(results[0].get("is_error", False))
        self.assertTrue(results[1]["is_error"])
        self.assertEqual(resumed.tool_calls[0]["result"], "2")
        with patch.object(tools, "execute_tool") as execute:
            self.assertEqual(resumed.run("check state before continuing"), "done")
        execute.assert_not_called()

    def test_journal_failure_persists_failed_status_and_can_resume(self):
        journal = EvolutionJournal(self.root, "alpha")
        runner = self.runner(SDK(text()), session_store=self.store, session_id="journal-error",
                             evolution_journal=journal)
        with patch.object(journal, "record", side_effect=OSError("journal disk full")):
            self.assertIn("AGENT_ERROR", runner.run("task"))
        state = self.store.load("journal-error")
        self.assertEqual(state["last_status"], "failed")
        self.assertIn("journal disk full", state["last_error"])
        resumed = self.runner(SDK(text()), session_store=self.store, session_id="journal-error", resume=True)
        self.assertEqual(resumed.last_error, state["last_error"])
        self.assertEqual(resumed.usage, {"input_tokens": 2, "output_tokens": 3})

    def test_context_failure_is_saved_without_requesting_model(self):
        sdk = SDK()
        runner = self.runner(sdk, session_store=self.store, session_id="context-error", context_chars=4000)
        task = "large current task " * 1000
        self.assertIn("AGENT_ERROR", runner.run(task))
        self.assertEqual(sdk.requests, [])
        state = self.store.load("context-error")
        self.assertEqual(state["last_status"], "failed")
        self.assertEqual(state["messages"][-1]["content"], task)
        self.assertIn("预算", state["last_error"])

    def test_workflow_failure_resume_uses_real_agent_and_keeps_evidence(self):
        import workflow
        spec = self.root / "resume.yaml"
        spec.write_text(yaml.safe_dump({"steps": [
            {"id": "first", "task": "calculate then finish", "allowed_tools": ["calculator"], "required_tools": ["calculator"]},
            {"id": "second", "task": "calculate again then finish", "allowed_tools": ["calculator"], "required_tools": ["calculator"]}
        ]}), encoding="utf-8")
        first_sdk = SDK(calls(("calculator", {"expression": "6*6"})), text("STEP_STATUS: COMPLETED"))
        second_sdk = SDK(calls(("calculator", {"expression": "6*7"})), text("STEP_STATUS: COMPLETED"))
        with patch.object(workflow, "WORKSPACE", self.root), \
                patch.object(capability_hub, "_catalog", SkillsCatalog([])), redirect_stdout(io.StringIO()):
            with patch.object(agent, "create_model_client", return_value=first_sdk):
                failed = workflow.run_workflow(str(spec), {}, return_result=True)
            self.assertEqual(failed["step_states"], {"first": "completed", "second": "failed"})
            session_id = failed["step_evidence"]["second"]["session_id"]
            store = SessionStore(self.root, str(spec))
            self.assertEqual(store.load(session_id)["last_status"], "failed")
            with patch.object(agent, "create_model_client", return_value=second_sdk):
                resumed = workflow.run_workflow(str(spec), {}, resume_file=failed["state_file"], return_result=True)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["step_states"], {"first": "completed", "second": "completed"})
        self.assertEqual(resumed["step_evidence"]["first"], failed["step_evidence"]["first"])
        self.assertEqual(resumed["step_evidence"]["second"]["tool_calls"][0]["result"], "42")
        self.assertNotEqual(resumed["step_evidence"]["second"]["session_id"], session_id)

    def test_new_model_cannot_silently_reuse_session(self):
        runner = self.runner(SDK(text()), session_store=self.store, session_id="original")
        runner.run("task")
        with self.assertRaisesRegex(ValueError, "模型配置"):
            agent.Agent(client=SDK(), model="different", provider="anthropic", session_store=self.store,
                        session_id="original", resume=True)

    def test_pending_memory_does_not_enter_prompt_and_host_can_approve(self):
        candidate = self.store.remember("PENDING_UNTRUSTED_NOTE", approved=False)
        sdk = SDK(text(), text())
        runner = self.runner(sdk, session_store=self.store)
        runner.run("task")
        self.assertNotIn("PENDING_UNTRUSTED_NOTE", json.dumps(sdk.requests))
        self.store.approve(candidate)
        runner.run("another task")
        self.assertIn("PENDING_UNTRUSTED_NOTE", json.dumps(sdk.requests[-1]))

    def test_model_can_only_propose_memory(self):
        sdk = SDK(calls(("propose_memory", {"content": "user prefers local tests"})), text())
        runner = self.runner(sdk, session_store=self.store, allowed_tools={"propose_memory"})
        self.assertEqual(runner.run("store a candidate"), "done")
        self.assertEqual(len(self.store.pending_memories()), 1)
        self.assertEqual(self.store.memories(), [])
        self.assertNotIn("approve", {item["name"] for item in tools.schemas()})

    def test_generic_tools_cannot_edit_or_package_memory_database(self):
        path = self.store.path if hasattr(self.store, "path") else next(self.root.rglob("runtime.sqlite3"))
        relative = path.relative_to(self.root).as_posix()
        for name in ("project_write_file", "project_read_file"):
            arguments = {"root": "app", "path": relative}
            if name == "project_write_file":
                arguments["content"] = "overwrite"
            result = tools.execute_tool(name, arguments)
            self.assertFalse(result.success)
        self.assertTrue(tools_delivery._excluded(path.parent.parent))

    def test_nested_runtime_directory_cannot_be_packaged(self):
        nested = self.store.db_path.parent
        self.assertTrue(tools_delivery._excluded(nested))
        self.assertEqual(list(tools_delivery._selected_files(nested)), [])

    def test_trace_report_cannot_overwrite_memory_database(self):
        import tools_requirements
        from requirement_templates import requirement_template
        from unittest.mock import patch
        spec = self.root / "requirements.yaml"
        spec.write_text("fixture", encoding="utf-8")
        before = self.store.db_path.read_bytes()
        with patch.object(tools_requirements, "_load_spec", return_value=(spec, requirement_template("web_app", "fixture"))):
            result = tools.execute_tool("traceability_report", {"spec_path": str(spec), "output_path": str(self.store.db_path)})
        self.assertFalse(result.success)
        self.assertEqual(before, self.store.db_path.read_bytes())

    def test_escaped_history_cannot_exceed_serialized_request_budget(self):
        sdk = SDK(*(text("采用路径 " + "\\\\" * 1000) for _ in range(12)))
        runner = self.runner(sdk, session_store=self.store, context_chars=10000)
        for index in range(12):
            runner.run(f"task {index} " + "\\\\" * 600)
        self.assertEqual(runner.last_status, "completed")
        for request in sdk.requests:
            size = len(json.dumps({key: request[key] for key in ("system", "tools", "messages")}, ensure_ascii=False))
            self.assertLessEqual(size, 10000)

    def test_long_context_keeps_raw_history_searchable(self):
        sdk = SDK(*(text("answer " + "x" * 1600) for _ in range(12)))
        runner = self.runner(sdk, session_store=self.store, context_chars=10000)
        for index in range(12):
            runner.run(f"task-{index} ORIGINAL_DETAIL_{index} " + "z" * 900)
        self.assertEqual(runner.last_status, "completed")
        self.assertTrue(runner.context_summary)
        self.assertEqual(len(runner.messages), 24)
        self.assertTrue(self.store.search_history(runner.session_id, "ORIGINAL_DETAIL_0"))
        request = sdk.requests[-1]
        self.assertLess(len(json.dumps(request["messages"], ensure_ascii=False)), 10000)
        self.assertIn("ORIGINAL_DETAIL_11", json.dumps(request))

    def test_store_failure_is_agent_failure(self):
        runner = self.runner(SDK(text()), session_store=self.store)
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            self.assertTrue(runner.run("task").startswith("AGENT_ERROR:"))
        self.assertEqual(runner.last_status, "failed")

    def test_observation_records_failure_without_approving_lesson(self):
        journal = EvolutionJournal(self.root, "alpha")
        runner = self.runner(SDK(calls(("write_file", {"path": "forbidden", "content": "bad"})), text()),
                             session_store=self.store, evolution_journal=journal)
        runner.run("try forbidden write")
        self.assertEqual(runner.tool_calls[0]["error_code"], "ALLOWLIST_DENIED")
        self.assertTrue(journal.review()["pending"])
        self.assertEqual(self.store.memories(), [])

    def test_frontend_backend_fixture_uses_real_commands_and_skills(self):
        skills_root = self.root / "skills" / "fullstack"
        skills_root.mkdir(parents=True)
        (skills_root / "SKILL.md").write_text("---\nname: fullstack-fixture\ndescription: React frontend Python backend\n---\nRun real tests and preserve authorization.", encoding="utf-8")
        catalog = SkillsCatalog([skills_root.parent])
        skill_id = catalog.search("Python")[0]["id"]
        backend = "def add(a, b):\n    return a + b\n"
        test = "import unittest\nfrom backend import add\nclass TestAdd(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
        frontend = "function view(state){return state === 'loading' ? 'Loading' : 'Ready'}; require('node:assert/strict').equal(view('loading'),'Loading'); console.log('frontend assertions passed');\n"
        sdk = SDK(calls(("load_skill", {"skill_id": skill_id})), calls(
            ("project_write_file", {"root": "app", "path": "backend.py", "content": backend}),
            ("project_write_file", {"root": "app", "path": "test_backend.py", "content": test}),
            ("project_write_file", {"root": "app", "path": "frontend.cjs", "content": frontend})),
            calls(("run_project_command", {"root": "app", "argv": ["python", "-m", "unittest", "test_backend", "-v"]}),
                  ("run_project_command", {"root": "app", "argv": ["node", "frontend.cjs"]})), text("offline fixture completed"))
        approvals = []
        def approve(operation):
            approvals.append(operation)
            return True
        original = tools_development._which
        with patch.object(capability_hub, "_catalog", catalog), \
                patch.object(tools_development, "_which", side_effect=lambda name, env: sys.executable if name == "python" else original(name, env)):
            runner = self.runner(sdk, session_store=self.store, skill_catalog=catalog, tool_authorizer=approve,
                                 allowed_tools={"load_skill", "project_write_file", "run_project_command"})
            self.assertEqual(runner.run("Implement frontend and Python backend fixture"), "offline fixture completed")
        self.assertEqual(len(approvals), 2)
        self.assertTrue(all(call["success"] for call in runner.tool_calls), runner.tool_calls)
        commands = [json.loads(call["result"]) for call in runner.tool_calls if call["name"] == "run_project_command"]
        self.assertEqual([result["exit_code"] for result in commands], [0, 0])
        self.assertIn("Ran 1 test", commands[0]["output"])
        self.assertIn("frontend assertions passed", commands[1]["output"])
        self.assertTrue(self.store.search_history(runner.session_id, "frontend assertions passed"))


if __name__ == "__main__":
    unittest.main()
