"""Offline model registry and serial team contract regressions."""
from copy import deepcopy
import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from model_settings import (ROLES, active_settings, atomic_json, default_models, load_model,
                            load_models, model_settings_for, validate_model, validate_models)
from multi_ai import MAX_PROMPT_CHARS, STAGES, SerialTeam

SETTINGS = dict(provider="deepseek", model="fixture-chat", base_url="", api_key_env="TEAM_FIXTURE_KEY")


def configured_registry():
    registry = default_models(SETTINGS)
    for index, (role, _) in enumerate(ROLES, 1):
        profile = registry["models"][index - 1]
        profile.update(model=f"fixture-{role}", api_key_env=f"TEAM_KEY_{index}")
        registry["roles"][role] = profile["id"]
    return registry


class RegistryTests(unittest.TestCase):
    def test_eight_slot_legacy_migration_and_active_compatibility(self):
        registry = default_models(SETTINGS)
        self.assertEqual(registry["schema_version"], 2)
        self.assertEqual(len(registry["models"]), 8)
        self.assertEqual(active_settings(registry), SETTINGS)
        self.assertEqual(registry["roles"], {role: "model-1" for role, _ in ROLES})
        for index, profile in enumerate(registry["models"][1:], 2):
            self.assertEqual(profile, dict(id=f"model-{index}", name=f"模型 {index}", provider="deepseek",
                                           model="", base_url="", api_key_env=f"MODEL_{index}_API_KEY"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            atomic_json(path, SETTINGS)
            original = path.read_bytes()
            self.assertEqual(load_models(path), registry)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_model(path), SETTINGS)
            registry["models"][1]["model"] = "second"
            registry["active_model"] = "model-2"
            atomic_json(path, registry)
            self.assertEqual(load_models(path), registry)
            self.assertEqual(load_model(path)["model"], "second")
            selected = model_settings_for(registry, "model-2")
            selected["model"] = "mutated"
            self.assertEqual(registry["models"][1]["model"], "second")
        self.assertEqual(SETTINGS["model"], "fixture-chat")

    def test_missing_file_defaults_and_invalid_json_are_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.json"
            with patch.multiple("config", AGENT_PROVIDER="deepseek", AGENT_MODEL="fixture-chat",
                                AGENT_BASE_URL="", AGENT_API_KEY_ENV="TEAM_FIXTURE_KEY"):
                self.assertEqual(load_models(path), default_models(SETTINGS))
            self.assertFalse(path.exists())
            path.write_text('{"api_key":"fixture-secret",', encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                load_models(path)
            self.assertNotIn("fixture-secret", str(caught.exception))

    def test_slot_counts_and_add_remove_references(self):
        registry = default_models(SETTINGS)
        registry["models"] = registry["models"][:1]
        self.assertEqual(len(validate_models(registry)["models"]), 1)
        for index in range(2, 101):
            registry["models"].append(dict(id=f"model-{index}", name=f"模型 {index}",
                                            provider="deepseek", model="", base_url="", api_key_env=f"MODEL_{index}_API_KEY"))
        self.assertEqual(len(validate_models(registry)["models"]), 100)
        registry["roles"]["tester"] = "model-100"
        self.assertEqual(validate_models(registry)["roles"]["tester"], "model-100")
        registry["models"].pop()
        with self.assertRaises(ValueError):
            validate_models(registry)
        registry["roles"]["tester"] = "model-1"
        self.assertEqual(len(validate_models(registry)["models"]), 99)
        registry["models"] = []
        with self.assertRaises(ValueError):
            validate_models(registry)
        registry = default_models(SETTINGS)
        registry["models"] *= 13
        with self.assertRaises(ValueError):
            validate_models(registry)

    def test_registry_validation_types_ids_names_and_links(self):
        changes = [lambda r: r.update(schema_version=True), lambda r: r.update(schema_version=1),
                   lambda r: r.update(extra="value"), lambda r: r.update(active_model="absent"),
                   lambda r: r.update(active_model="model-2"), lambda r: r.update(active_model=[]),
                   lambda r: r["roles"].pop("tester"), lambda r: r["roles"].update(extra="model-1"),
                   lambda r: r["roles"].update(tester="absent"), lambda r: r["roles"].update(tester=[]),
                   lambda r: r["models"][1].update(id="model-1"),
                   lambda r: r["models"][1].update(name=" 模型 1 "),
                   lambda r: r["models"][1].update(id="../invalid"),
                   lambda r: r["models"][1].update(id="x" * 65),
                   lambda r: r["models"][1].update(name=" "),
                   lambda r: r["models"][1].update(name="bad\nname"),
                   lambda r: r["models"][1].update(name="x" * 101),
                   lambda r: r["models"][1].update(api_key_env="bad key"),
                   lambda r: r["models"][1].update(provider="unknown")]
        for index, change in enumerate(changes):
            with self.subTest(index=index):
                registry = default_models(SETTINGS)
                change(registry)
                with self.assertRaises(ValueError):
                    validate_models(registry)
        for value in (None, [], {}, "invalid"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_models(value)
        with self.assertRaises(ValueError):
            model_settings_for(default_models(SETTINGS), "absent")

    def test_secrets_extra_fields_and_credential_urls_rejected_in_all_slots(self):
        for field in ("api_key", "password", "token", "credentials"):
            registry = default_models(SETTINGS)
            registry["models"][7][field] = "do-not-persist"
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_models(registry)
        for url in ("https://user:password@example.invalid/v1", "https://host/v1?api_key=secret",
                    "https://host/#secret", "https://host:bad", "file:///tmp/key", "https://host\\secret",
                    "https://host/%40credential", "https://host/token=do-not-save"):
            with self.subTest(url=url):
                registry = default_models(SETTINGS)
                registry["models"][7]["base_url"] = url
                with self.assertRaises(ValueError):
                    validate_models(registry)
        for field in ("model", "provider", "base_url", "api_key_env", "name"):
            registry = default_models(SETTINGS)
            registry["models"][7][field] = "sk-must-not-save-fixture-secret"
            with self.subTest(field=field), self.assertRaises(ValueError) as caught:
                validate_models(registry)
            self.assertNotIn("sk-must-not-save-fixture-secret", str(caught.exception))

    def test_known_credentials_and_google_key_shape_cannot_hide_in_metadata(self):
        registry = default_models(SETTINGS)
        registry["models"][7]["api_key_env"] = "CUSTOM_CREDENTIAL_SOURCE"
        with patch.dict(os.environ, {"CUSTOM_CREDENTIAL_SOURCE": "opaque-credential-fixture"}, clear=True):
            for field in ("id", "name", "model", "base_url", "api_key_env"):
                candidate = deepcopy(registry)
                candidate["models"][6][field] = "opaque-credential-fixture"
                with self.subTest(field=field), self.assertRaises(ValueError) as caught:
                    validate_models(candidate)
                self.assertNotIn("opaque-credential-fixture", str(caught.exception))
        for secret in ("AIza" + "Z" * 35, "sk-123456"):
            registry["models"][7]["name"] = secret
            with self.subTest(secret=secret), self.assertRaises(ValueError):
                validate_models(registry)

    def test_empty_slots_and_legacy_model_strictness(self):
        registry = default_models(SETTINGS)
        registry["models"][1]["provider"] = "openai_compatible"
        registry["roles"]["reviewer"] = "model-2"
        clean = validate_models(registry)
        self.assertEqual(clean["models"][1]["provider"], "openai-compatible")
        self.assertEqual(model_settings_for(clean, "model-2")["model"], "")
        with self.assertRaises(ValueError):
            validate_model({**SETTINGS, "model": ""})
        registry["models"][1]["model"] = "now-configured"
        with self.assertRaises(ValueError):
            validate_models(registry)


class SerialTeamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="team-offline-")
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.registry = configured_registry()
        env = {f"TEAM_KEY_{index}": f"offline-credential-{index}" for index in range(1, 6)}
        self.env_patch = patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.events = []
        self.cancelled = threading.Event()
        self.calls = []

    def execute(self, role, phase, prompt, settings, allowed_tools):
        self.calls.append((role, phase, prompt, settings, allowed_tools))
        index = len(self.calls)
        return {"status": "completed", "text": f"handoff-{phase}",
                "usage": {"input_tokens": index, "output_tokens": 2, "details": {"cached": 1}},
                "tool_calls": [{"name": "offline-check", "result": f"evidence-{phase}", "success": True}],
                "session_id": f"session-{index}"}

    def team(self, execute=None, emit=None, cancelled=None):
        return SerialTeam(self.workspace, self.registry, execute or self.execute,
                          emit or (lambda event, data: self.events.append((event, data))),
                          self.cancelled if cancelled is None else cancelled)

    def report(self, result):
        path = Path(result["report_path"])
        self.assertEqual(path.parent, self.workspace / "team_runs")
        self.assertEqual(path.stem, result["run_id"])
        saved = json.loads(path.read_text(encoding="utf-8"))
        for key, value in result.items():
            self.assertEqual(saved[key], value)
        return saved

    def test_multimodel_order_handoff_usage_events_and_report(self):
        snapshots = []
        def execute(*args):
            path = next((self.workspace / "team_runs").glob("*.json"))
            snapshots.append(json.loads(path.read_text(encoding="utf-8")))
            return self.execute(*args)
        def emit(event, data):
            self.events.append((event, deepcopy(data)))
            data["model_id"] = "mutated-event"
        allowed = ["offline-check"]
        result = self.team(execute, emit).run("原任务：实现离线功能", allowed)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["text"], "handoff-summary")
        self.assertEqual([(call[0], call[1]) for call in self.calls], list(STAGES))
        self.assertEqual(len({stage["session_id"] for stage in result["stages"]}), 6)
        for index, ((role, phase), call) in enumerate(zip(STAGES, self.calls)):
            self.assertEqual(call[3], model_settings_for(self.registry, self.registry["roles"][role]))
            self.assertEqual(call[4], allowed)
            self.assertIn("原任务：实现离线功能", call[2])
            self.assertIn("模型文字不能当作实测", call[2])
            for _, earlier_phase in STAGES[:index]:
                self.assertIn(f"handoff-{earlier_phase}", call[2])
                self.assertIn(f"evidence-{earlier_phase}", call[2])
            self.assertEqual(snapshots[index]["status"], "running")
            self.assertEqual(snapshots[index]["stages"][-1]["status"], "running")
            self.assertEqual(len(snapshots[index]["stages"]), index + 1)
        self.assertEqual(result["usage"], {"input_tokens": 21, "output_tokens": 12, "details": {"cached": 6}})
        self.assertEqual(len(result["tool_calls"]), 6)
        self.assertEqual(len(self.events), 12)
        self.assertTrue(all(event == "team_stage" for event, _ in self.events))
        self.assertEqual([data["status"] for _, data in self.events], ["running", "completed"] * 6)
        self.assertEqual([data["phase"] for _, data in self.events], [phase for _, phase in STAGES for _ in range(2)])
        report = self.report(result)
        self.assertEqual(set(report["profiles"]), {role for role, _ in ROLES})
        self.assertEqual(set(report["profiles"]["controller"]), {"model_id", "model", "provider"})
        serialized = json.dumps(report)
        self.assertNotIn("api_key_env", serialized)
        self.assertNotIn("base_url", serialized)

    def test_preflight_all_missing_roles_no_callback(self):
        for role, _ in ROLES:
            self.registry["roles"][role] = "model-8"
        execute = Mock()
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "blocked")
        for _, role_name in ROLES:
            self.assertIn(role_name, result["text"])
        self.assertEqual(result["text"].count("未配置 model"), 5)
        self.assertEqual(result["text"].count("MODEL_8_API_KEY"), 5)
        execute.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(result["stages"], [])
        self.report(result)

    def test_missing_or_blank_keys_block_all_execution(self):
        os.environ.pop("TEAM_KEY_2")
        os.environ["TEAM_KEY_4"] = "   "
        execute = Mock()
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("TEAM_KEY_2", result["text"])
        self.assertIn("TEAM_KEY_4", result["text"])
        self.assertNotIn("offline-credential", json.dumps(result))
        execute.assert_not_called()
        self.report(result)

    def test_invalid_registry_blocks_and_reports_without_echoing_values(self):
        self.registry["roles"]["tester"] = "unknown-role-reference"
        execute = Mock()
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("unknown-role-reference", json.dumps(self.report(result)))
        execute.assert_not_called()

    def test_invalid_registry_still_redacts_task_using_custom_environment(self):
        secret = "opaque-custom-preflight-credential"
        self.registry["models"][0]["api_key_env"] = "UNUSUAL_PREFLIGHT_SOURCE"
        self.registry["roles"]["tester"] = "absent"
        os.environ["UNUSUAL_PREFLIGHT_SOURCE"] = secret
        execute = Mock()
        result = self.team(execute).run("原任务意外包含 " + secret)
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn(secret, json.dumps(self.report(result)))
        execute.assert_not_called()

    def test_noncompleted_failure_preserves_partial_results_and_usage(self):
        for failed_status in ("failed", "blocked", "cancelled", "max_steps"):
            with self.subTest(status=failed_status):
                self.calls.clear()
                self.events.clear()
                def execute(*args):
                    result = self.execute(*args)
                    if len(self.calls) == 3:
                        result.update(status=failed_status, text="execution stopped")
                    return result
                result = self.team(execute).run("原任务")
                self.assertEqual(result["status"], failed_status)
                self.assertEqual(len(self.calls), 3)
                self.assertEqual([stage["status"] for stage in result["stages"]], ["completed", "completed", failed_status])
                self.assertEqual(result["stages"][2]["session_id"], "session-3")
                self.assertEqual(result["usage"]["input_tokens"], 6)
                self.assertEqual(len(result["tool_calls"]), 3)
                self.assertEqual(self.events[-1][1]["status"], failed_status)
                self.report(result)

    def test_exception_stops_without_summary_and_redacts_custom_env(self):
        secret = "custom-credential-without-key-prefix"
        self.registry["models"][2]["api_key_env"] = "ODD_CREDENTIAL_VARIABLE"
        os.environ["ODD_CREDENTIAL_VARIABLE"] = secret
        def execute(*args):
            if len(self.calls) == 2:
                raise RuntimeError("failure with " + secret)
            return self.execute(*args)
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(result["stages"]), 3)
        self.assertEqual(result["usage"]["input_tokens"], 3)
        self.assertNotIn(secret, json.dumps(self.report(result)))
        self.assertNotIn(secret, json.dumps(self.events))
        self.assertIn("REDACTED", result["text"])

    def test_cancellation_before_start_during_callback_and_between_stages(self):
        self.cancelled.set()
        execute = Mock()
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "cancelled")
        execute.assert_not_called()
        self.assertEqual(result["stages"], [])
        self.report(result)
        self.cancelled.clear()
        def during(*args):
            value = self.execute(*args)
            self.cancelled.set()
            return value
        result = self.team(during).run("原任务")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["stages"][0]["session_id"], "session-1")
        self.assertEqual(result["stages"][0]["execute_status"], "completed")
        self.assertEqual(result["usage"]["input_tokens"], 1)
        self.report(result)
        self.cancelled.clear()
        self.calls.clear()
        def between(event, data):
            if data["status"] == "completed":
                self.cancelled.set()
        result = self.team(emit=between).run("原任务")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["stages"][0]["status"], "completed")
        self.report(result)

    def test_cancellation_at_stage_start_or_exception_does_not_invoke_next(self):
        execute = Mock()
        result = self.team(execute, emit=lambda *_: self.cancelled.set()).run("原任务")
        self.assertEqual(result["status"], "cancelled")
        execute.assert_not_called()
        self.assertEqual(result["stages"][0]["status"], "cancelled")
        self.cancelled.clear()
        execute.side_effect = asyncio.CancelledError()
        result = self.team(execute, cancelled=lambda: False).run("原任务")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(execute.call_count, 1)
        self.report(result)

    def test_cancelled_flag_does_not_hide_callback_failure(self):
        def execute(*args):
            result = self.execute(*args)
            self.cancelled.set()
            result["status"] = "failed"
            return result
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["stages"][0]["status"], "failed")
        self.report(result)

    def test_redaction_for_task_handoffs_tools_session_and_report(self):
        secret = "custom-line\ncredential-unique"
        env_name = "UNUSUAL_ENV_FOR_TEAM"
        self.registry["models"][0]["api_key_env"] = env_name
        os.environ[env_name] = secret
        def execute(*args):
            result = self.execute(*args)
            result.update(text="evidence " + secret + " sk-unregistered-fixture-token api_key=unknown-literal "
                          "https://user:pass@host/v1 https://host/v1?token=url-secret",
                          session_id="session-" + secret,
                          tool_calls=[{"name": "offline-check", "arguments": {"password": "private-literal"},
                                       "result": {"text": secret, "token": "unregistered-token"},
                                       "escaped": json.dumps(secret), secret: "key-is-sensitive"}])
            return result
        result = self.team(execute).run("原任务包含 " + secret)
        serialized = json.dumps([result, self.report(result), self.events], ensure_ascii=False)
        for forbidden in (secret, "credential-unique", "sk-unregistered-fixture-token", "unknown-literal",
                          "private-literal", "unregistered-token", "user:pass", "url-secret"):
            self.assertNotIn(forbidden, serialized)
        self.assertTrue(all(secret not in call[2] for call in self.calls))
        self.assertIn("REDACTED", serialized)
        self.assertEqual(result["usage"]["input_tokens"], 21)

    def test_long_task_and_handoffs_have_marked_bounded_prompts(self):
        def execute(*args):
            result = self.execute(*args)
            result.update(text="模型交接" * 20000, tool_calls=[{"result": "工具记录" * 20000}])
            return result
        result = self.team(execute).run("原任务内容" * 15000)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(all(len(call[2]) <= MAX_PROMPT_CHARS for call in self.calls))
        self.assertTrue(all("已截断" in call[2] for call in self.calls))
        self.assertIn("session-5", self.calls[-1][2])
        self.report(result)

    def test_huge_session_metadata_cannot_exclude_later_handoffs(self):
        def execute(*args):
            result = self.execute(*args)
            result["session_id"] = result["session_id"] + "x" * 50000
            return result
        result = self.team(execute).run("原任务")
        self.assertEqual(result["status"], "completed")
        prompt = self.calls[-1][2]
        self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)
        for _, phase in STAGES[:-1]:
            self.assertIn("handoff-" + phase, prompt)
        self.assertIn("已截断", prompt)
        self.report(result)

    def test_tools_forwarded_without_expansion_and_inputs_not_mutated(self):
        allowed = []
        original = deepcopy(self.registry)
        def execute(*args):
            result = self.execute(*args)
            args[3]["model"] = "callback-modified"
            if args[4] is not None:
                args[4].append("callback-added")
            return result
        team = self.team(execute)
        self.registry["roles"]["controller"] = "model-8"
        result = team.run("原任务", allowed)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(allowed, [])
        self.assertEqual(team.registry, original)
        self.assertEqual(result["stages"][0]["model"], "fixture-controller")
        self.calls.clear()
        team.run("再次执行", None)
        self.assertTrue(all(call[4] is None for call in self.calls))

    def test_bad_callback_result_stops_and_prior_stage_survives(self):
        for invalid in (None, {"status": "completed", "usage": []},
                        {"status": "completed", "usage": {"input_tokens": -1}},
                        {"status": "completed", "usage": {"input_tokens": float("nan")}},
                        {"status": "completed", "text": 42},
                        {"status": "completed", "tool_calls": [object()]}):
            with self.subTest(invalid=invalid):
                self.calls.clear()
                def execute(*args):
                    return invalid if self.calls else self.execute(*args)
                result = self.team(execute).run("原任务")
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["stages"][0]["status"], "completed")
                self.assertEqual(len(result["stages"]), 2)
                self.report(result)

    def test_invalid_tasks_and_unwritable_report_do_not_execute(self):
        execute = Mock()
        for task in (None, "", "  ", "x" * 100001):
            with self.subTest(task_type=type(task)), self.assertRaises(ValueError):
                self.team(execute).run(task)
        with patch("multi_ai.atomic_json", side_effect=OSError("offline-read-only")):
            with self.assertRaises(OSError):
                self.team(execute).run("原任务")
        execute.assert_not_called()

    def test_observer_exception_stops_and_keeps_stage_results(self):
        def emit(event, data):
            if data["status"] == "completed":
                raise RuntimeError("observer offline-credential-1")
        result = self.team(emit=emit).run("原任务")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["stages"][0]["session_id"], "session-1")
        self.assertNotIn("offline-credential-1", json.dumps(self.report(result)))


if __name__ == "__main__":
    unittest.main()
