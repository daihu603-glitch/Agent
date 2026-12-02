"""Offline evidence distillation and automatic instruction loading regressions."""
import json
import tempfile
import unittest
from pathlib import Path

from capability_hub import SkillsCatalog
from project_experience import distill_session, relevant_workflows
from session_runtime import SessionStore
from test_agent_runtime import SDK, text
from agent import Agent


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = SessionStore(self.root, "alpha")

    def test_distillation_is_pending_deduplicated_and_evidence_linked(self):
        sid = self.store.create()
        self.store.save(sid, {"messages": [{"role": "user", "content": "Python backend tests"}],
            "last_status": "completed", "tool_calls": [
                {"name": "run_project_command", "arguments": {"root": "source", "argv": ["python", "-m", "unittest"]},
                 "success": True, "status": "completed", "result": "Ran 2 tests OK", "artifacts": []}]})
        first = distill_session(self.store, sid)
        self.assertEqual(first["status"], "pending_review")
        self.assertEqual(first["candidate_id"], distill_session(self.store, sid)["candidate_id"])
        self.assertEqual(relevant_workflows(self.store, "Python"), [])
        self.store.approve(first["candidate_id"])
        found = relevant_workflows(self.store, "Python")
        self.assertEqual(found[0]["tools"], ["run_project_command"])
        self.assertEqual(found[0]["source_session"], sid)
        self.assertIn("argv", found[0]["steps"][0]["input_fields"])
        self.assertNotIn("unittest", json.dumps(found))
        other = SessionStore(self.root, "beta")
        self.assertEqual(relevant_workflows(other, "Python"), [])
        self.assertIn("not_proven", first["workflow"]["data_flow"][0]["relation"])

    def test_declared_artifact_flow_is_evidence_linked(self):
        sid = self.store.create()
        self.store.save(sid, {"messages": [], "tool_calls": [
            {"name": "build", "success": True, "status": "completed", "artifacts": ["firmware.bin"]},
            {"name": "verify", "arguments": {"artifact_path": "firmware.bin"}, "success": False, "status": "failed"}]})
        result = distill_session(self.store, sid)
        linked = [edge for edge in result["workflow"]["data_flow"] if edge["relation"] == "declared_artifact_matches_input"]
        self.assertEqual(linked[0]["from"], "step:1")
        self.assertEqual(linked[0]["to"], "step:2")
        self.assertFalse(result["workflow"]["steps"][1]["success"])

    def test_no_tools_does_not_create_verified_workflow(self):
        sid = self.store.create()
        self.assertEqual(distill_session(self.store, sid)["status"], "no_tool_evidence")

    def test_related_skill_body_loaded_without_model_tool_call(self):
        folder = self.root / "skills" / "python-backend"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: python-backend\ndescription: Python backend tests\n---\nRead existing tests before changing code.\n", encoding="utf-8")
        sdk = SDK(text())
        events = []
        runner = Agent(client=sdk, model="fixture", provider="anthropic", verbose=False,
                       allowed_tools={"load_skill", "calculator"}, skill_catalog=SkillsCatalog([folder.parent]),
                       event_callback=lambda event, data: events.append((event, data)))
        self.assertEqual(runner.run("Python backend"), "done")
        self.assertIn("Read existing tests", json.dumps(sdk.requests))
        self.assertTrue(any(event == "skill_loaded" for event, data in events))
        denied = SDK(text())
        runner = Agent(client=denied, model="fixture", provider="anthropic", verbose=False,
                       allowed_tools={"calculator"}, skill_catalog=SkillsCatalog([folder.parent]))
        runner.run("Python backend")
        self.assertNotIn("Read existing tests", json.dumps(denied.requests))


if __name__ == "__main__":
    unittest.main()
