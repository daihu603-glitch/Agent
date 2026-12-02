"""Actual Tk windows with an offline bridge; never contact a model provider.

python -B integrations/desktop/test_multi_ai_ui.py
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from workbench import Workbench, set_text
from models_ui import ROLES, RUN_MODES


def registry():
    return {
        "schema_version": 2, "active_model": "model-1",
        "models": [{"id": f"model-{i}", "name": f"模型 {i}", "provider": "deepseek",
                    "model": "offline-fixture" if i == 1 else "", "base_url": "",
                    "api_key_env": "DEEPSEEK_API_KEY" if i == 1 else f"MODEL_{i}_API_KEY"}
                   for i in range(1, 9)],
        "roles": {role: "model-1" for role, _ in ROLES},
    }


class OfflineBridge:
    def __init__(self, events):
        self.events = events
        self.document = registry()
        self.requests = []
        self.deferred = set()
        self.legacy = False
        self.team_reply = None

    def send(self, method, params=None):
        params = deepcopy(params or {})
        request_id = str(len(self.requests) + 1)
        self.requests.append((request_id, method, params))
        if method in self.deferred or method in {"run", "team_run"}:
            return request_id
        if method == "models_get":
            if self.legacy:
                self.reply(request_id, error="未知方法：models_get")
                return request_id
            result = self.document
        elif method == "models_set":
            self.document = deepcopy(params)
            result = {**self.document, "new_session_required": True}
        elif method == "model_get":
            result = {key: self.document["models"][0][key] for key in ("provider", "model", "base_url", "api_key_env")}
        elif method == "model_set":
            self.document["models"][0].update(params)
            result = params
        elif method == "status":
            result = {"provider": "deepseek", "model": "offline-fixture", "key_configured": False,
                      "key_env": "DEEPSEEK_API_KEY", "tools_count": 1, "skills_count": 0}
        elif method == "sessions":
            result = {"sessions": []}
        elif method == "memory":
            result = {"memories": []}
        elif method == "cancel":
            result = {"status": "cancelling"}
        else:
            result = {}
        self.reply(request_id, result)
        return request_id

    def reply(self, request_id, result=None, error=None):
        message = {"id": request_id}
        if error is not None:
            message["error"] = {"message": error}
        else:
            message["result"] = deepcopy(result)
        self.events.put((self, "message", message))

    def stage(self, request_id, **values):
        self.events.put((self, "message", {"event": "team_stage", "request_id": request_id, "data": values}))


class MultiAITkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="agent-multi-ai-ui-")
        self.addCleanup(self.temporary.cleanup)
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.app = Workbench(self.root, data_dir=Path(self.temporary.name))
        self.app._cancel_timers()
        self.bridge = OfflineBridge(self.app.events)
        self.app.bridge = self.bridge
        self.app.connected = True
        self.errors = []
        error_dialog = patch("workbench.messagebox.showerror", side_effect=lambda title, text, **kwargs: self.errors.append(text))
        error_dialog.start()
        self.addCleanup(error_dialog.stop)
        self.app._set_busy(False)
        self.app.refresh_status()
        self.pump()

    def pump(self):
        self.app._drain()
        self.app._cancel_timers()
        self.root.update()

    def select_model(self, index):
        self.app.notebook.select(self.app.tabs["环境"])
        self.root.update()
        self.app.model_combo.current(index)
        self.app.model_combo.event_generate("<<ComboboxSelected>>")
        self.root.update()

    def requests(self, method):
        return [row for row in self.bridge.requests if row[1] == method]

    def team_task(self):
        self.app.run_mode_combo.current(1)
        self.app.run_mode_combo.event_generate("<<ComboboxSelected>>")
        self.app.tools = [{"name": "calculator"}, {"name": "project_read_file"}]
        self.app.allowed_tools.insert(0, "calculator，project_read_file")
        set_text(self.app.task, "离线串行任务", editable=True)
        self.app.run_button.invoke()
        return self.requests("team_run")[-1][0]

    def test_eight_slots_and_theme_are_visible_in_real_window(self):
        labels = [self.app.notebook.tab(tab, "text") for tab in self.app.notebook.tabs()]
        self.assertEqual(labels[:2], ["聊天", "AI团队"])
        self.assertEqual(len(self.app.model_combo["values"]), 8)
        self.assertEqual(self.app.model_fields["model"].get(), "offline-fixture")
        for role in self.app.role_fields:
            self.assertEqual(self.app.role_fields[role].get(), "model-1 | 模型 1")
            self.assertEqual(len(self.app.role_combos[role]["values"]), 8)
        self.select_model(7)
        self.assertEqual(self.app.model_fields["model"].get(), "")
        self.assertEqual(self.app.selected_model_id, "model-8")
        for theme in self.app.themes:
            self.app.theme.set(theme)
            self.app.apply_theme(save=False)
            self.assertEqual(self.app.team_progress["background"], self.app.themes[theme][0])
        self.assertEqual(self.errors, [])

    def test_switching_keeps_drafts_and_saving_retains_whole_registry(self):
        original = deepcopy(self.bridge.document)
        self.select_model(7)
        self.app.model_name.set("审查专用")
        self.app.model_fields["model"].set("review-fixture")
        self.select_model(0)
        self.select_model(7)
        self.assertEqual(self.app.model_name.get(), "审查专用")
        self.assertEqual(self.app.model_fields["model"].get(), "review-fixture")
        self.app.save_model_button.invoke()
        submitted = self.requests("models_set")[-1][2]
        self.assertEqual(submitted["models"][:7], original["models"][:7])
        self.assertEqual(submitted["models"][7]["model"], "review-fixture")
        self.assertEqual(submitted["active_model"], "model-1")
        self.assertEqual(submitted["roles"], original["roles"])
        self.pump()
        self.assertEqual(self.app.model_drafts, {})
        self.assertEqual(self.errors, [])

    def test_add_ninth_and_more_then_activate_without_losing_models_or_roles(self):
        for _ in range(3):
            self.app.add_model_button.invoke()
        self.assertEqual(self.app.selected_model_id, "model-11")
        self.assertEqual(len(self.app.model_combo["values"]), 11)
        self.app.model_fields["model"].set("eleventh-fixture")
        self.app.activate_model_button.invoke()
        submitted = self.requests("models_set")[-1][2]
        self.assertEqual(len(submitted["models"]), 11)
        self.assertEqual(submitted["active_model"], "model-11")
        self.assertEqual(submitted["models"][:8], registry()["models"])
        self.assertEqual(submitted["roles"], registry()["roles"])
        self.pump()
        self.assertEqual(self.bridge.document["active_model"], "model-11")
        self.assertIn("model-11", self.app.active_model_label["text"])
        self.assertEqual(self.errors, [])

    def test_role_binding_uses_ids_and_does_not_save_model_drafts(self):
        # ID prefixes keep choices unambiguous even when a core returns equal labels.
        self.bridge.document["models"][1]["name"] = "模型 1"
        self.app.refresh_status()
        self.pump()
        self.app.model_name.set("未保存模型名")
        for index, (role, _) in enumerate(ROLES, start=1):
            self.app.role_combos[role].current(index)
        self.app.notebook.select(self.app.tabs["AI团队"])
        self.app.save_roles_button.invoke()
        submitted = self.requests("models_set")[-1][2]
        self.assertEqual(submitted["roles"], {role: f"model-{index + 1}" for index, (role, _) in enumerate(ROLES, start=1)})
        self.assertEqual(submitted["models"], self.bridge.document["models"])
        self.pump()
        self.assertEqual(self.app.model_name.get(), "未保存模型名")
        self.assertEqual(self.app.role_fields["controller"].get(), "model-2 | 模型 1")
        self.assertEqual(self.errors, [])

    def test_refresh_does_not_overwrite_unsaved_fields_roles_or_added_slots(self):
        self.app.model_fields["model"].set("unsaved-fixture")
        self.app.role_combos["reviewer"].current(7)
        self.app.add_model_button.invoke()
        self.app.model_name.set("新增未保存")
        self.app.refresh_status()
        self.pump()
        self.assertEqual(self.app.model_name.get(), "新增未保存")
        self.assertEqual(self.app.selected_model_id, "model-9")
        self.assertEqual(self.app.role_fields["reviewer"].get(), "model-8 | 模型 8")
        self.select_model(0)
        self.assertEqual(self.app.model_fields["model"].get(), "unsaved-fixture")
        self.assertEqual(len(self.app.model_combo["values"]), 9)
        self.assertEqual(self.errors, [])

    def test_config_save_freezes_controls_and_ignores_stale_refresh(self):
        self.bridge.deferred.add("models_get")
        self.app.refresh_status()
        stale_request = self.requests("models_get")[-1][0]
        self.bridge.deferred.add("models_set")
        self.app.model_fields["model"].set("new-fixture")
        self.app.save_model_button.invoke()
        save_request = self.requests("models_set")[-1]
        self.assertTrue(self.app.config_saving)
        self.assertEqual(str(self.app.model_combo["state"]), "disabled")
        self.assertEqual(str(self.app.run_button["state"]), "disabled")
        set_text(self.app.task, "不得在保存中执行", editable=True)
        self.app.run_task()
        self.assertEqual(self.requests("run"), [])
        self.bridge.reply(stale_request, registry())
        self.pump()
        self.assertEqual(self.app.model_fields["model"].get(), "new-fixture")
        self.bridge.document = deepcopy(save_request[2])
        self.bridge.reply(save_request[0], {**save_request[2], "new_session_required": True})
        self.bridge.deferred.clear()
        self.pump()
        self.assertFalse(self.app.config_saving)
        self.assertEqual(self.app.model_fields["model"].get(), "new-fixture")
        self.assertEqual(str(self.app.model_combo["state"]), "readonly")
        self.assertEqual(self.errors, [])

    def test_save_failure_keeps_draft_and_unlocks_controls(self):
        self.bridge.deferred.add("models_set")
        self.app.model_fields["model"].set("retry-fixture")
        self.app.save_model_button.invoke()
        self.bridge.reply(self.requests("models_set")[-1][0], error="写入失败")
        self.pump()
        self.assertFalse(self.app.config_saving)
        self.assertEqual(self.app.model_fields["model"].get(), "retry-fixture")
        self.assertEqual(str(self.app.save_model_button["state"]), "normal")
        self.assertIn("写入失败", self.errors)

    def test_team_request_events_and_result_use_tk_drain_and_separate_sessions(self):
        self.app.session_id = "ordinary-session"
        request_id = self.team_task()
        self.assertEqual(self.requests("team_run")[-1][2],
                         {"task": "离线串行任务", "allowed_tools": ["calculator", "project_read_file"]})
        self.assertIsNone(self.app.pending[request_id][4], "team runs must not time out at 60 seconds")
        self.assertIsNone(self.app.session_id)
        main_thread = threading.get_ident()
        handled = []
        original = self.app._record_team_stage
        def record(data):
            handled.append(threading.get_ident())
            original(data)
        self.app._record_team_stage = record
        def produce():
            self.bridge.stage(request_id, role="developer", role_name="开发", phase="implementation",
                              status="running", model_id="model-1", model="offline-fixture")
            self.bridge.stage(request_id, role="developer", role_name="开发", phase="implementation",
                              status="completed", model_id="model-1", model="offline-fixture", text="交接：实现完成，待测试")
        worker = threading.Thread(target=produce)
        worker.start()
        worker.join()
        self.assertNotIn("实现完成", self.app.chat.get("1.0", "end-1c"))
        self.pump()
        self.assertEqual(handled, [main_thread, main_thread])
        self.assertIn("开始", self.app.chat.get("1.0", "end-1c"))
        self.assertIn("交接：实现完成", self.app.team_progress.get("1.0", "end-1c"))
        self.bridge.reply(request_id, {"run_id": "team-offline-1", "status": "completed", "text": "汇总交接结果",
                                      "usage": {}, "tool_calls": [], "stages": [],
                                      "session_id": "never-resume-stage", "report_path": "C:/offline/team/report.json"})
        self.pump()
        self.assertFalse(self.app.active)
        self.assertIsNone(self.app.session_id)
        for fragment in ("team-offline-1", "汇总交接结果", "C:/offline/team/report.json"):
            self.assertIn(fragment, self.app.chat.get("1.0", "end-1c"))
            self.assertIn(fragment, self.app.team_progress.get("1.0", "end-1c"))
        self.app.run_mode_combo.current(0)
        self.app.run_mode_combo.event_generate("<<ComboboxSelected>>")
        self.app.run_button.invoke()
        self.assertNotIn("session_id", self.requests("run")[-1][2])
        self.assertEqual(self.errors, [])

    def test_missing_configuration_shows_blocked_result_report_and_stage(self):
        self.app.role_combos["tester"].current(7)
        self.app.save_roles_button.invoke()
        self.pump()
        request_id = self.team_task()
        self.bridge.reply(request_id, {"run_id": "blocked-team", "status": "blocked", "text": "测试绑定 model-8 未配置 model；未调用模型 API",
                                      "usage": {}, "tool_calls": [], "report_path": "C:/offline/blocked.json",
                                      "stages": [{"role": "tester", "phase": "test", "status": "blocked", "model_id": "model-8",
                                                  "model": "", "text": "缺少配置"}]})
        self.pump()
        self.assertEqual(self.app.run_label["text"], "blocked")
        self.assertIn("阻塞", self.app.chat.get("1.0", "end-1c"))
        self.assertIn("缺少配置", self.app.team_progress.get("1.0", "end-1c"))
        self.assertIn("C:/offline/blocked.json", self.app.chat.get("1.0", "end-1c"))
        self.assertEqual(self.errors, [])

    def test_running_disables_all_config_controls_and_direct_mutation_actions(self):
        self.app.project = Path(self.temporary.name)
        request_id = self.team_task()
        before = deepcopy(self.app.models_registry)
        for widget, _ in self.app.config_widgets:
            self.assertEqual(str(widget["state"]), "disabled")
        for widget in (self.app.save_roles_button, self.app.save_model_button, self.app.add_model_button,
                       self.app.activate_model_button, self.app.run_mode_combo):
            self.assertEqual(str(widget["state"]), "disabled")
        with patch.object(self.app, "_error") as error:
            self.app.add_model()
            self.app.save_model()
            self.app.save_roles()
            self.app.activate_model()
            self.app.reconnect()
            self.assertEqual(error.call_count, 5)
        self.assertEqual(self.app.models_registry, before)
        self.assertEqual(self.requests("models_set"), [])
        self.app.stop_button.invoke()
        self.assertEqual(self.requests("cancel")[-1][2], {})
        self.assertTrue(self.app.active, "cancel acknowledgement must not unlock a still-running team")
        self.bridge.reply(request_id, {"run_id": "cancelled-team", "status": "cancelled", "text": "已停止", "stages": []})
        self.pump()
        self.assertEqual(str(self.app.role_combos["tester"]["state"]), "readonly")
        self.assertEqual(str(self.app.run_mode_combo["state"]), "readonly")

    def test_six_stage_handoffs_are_deduplicated_and_cannot_restore_as_single_chat(self):
        request_id = self.team_task()
        stages = []
        for index, (role, phase) in enumerate((("controller", "plan"), ("requirements", "requirements"),
                                                ("developer", "development"), ("tester", "testing"),
                                                ("reviewer", "review"), ("controller", "summary"))):
            stage = {"role": role, "role_name": dict(ROLES)[role], "phase": phase, "status": "running",
                     "model_id": "model-1", "model": "offline-fixture", "text": ""}
            self.bridge.stage(request_id, **stage)
            stage = {**stage, "status": "completed", "text": f"handoff-{index}", "session_id": f"stage-{index}"}
            self.bridge.stage(request_id, **stage)
            stages.append(stage)
        self.bridge.reply(request_id, {"run_id": "six-stages", "status": "completed", "text": "团队结束",
                                      "stages": stages, "report_path": "C:/offline/serial.json"})
        self.pump()
        transcript = self.app.chat.get("1.0", "end-1c")
        for index in range(6):
            self.assertEqual(transcript.count(f"handoff-{index}"), 1)
        self.assertEqual(transcript.count("· 开始 ·"), 6)
        self.assertEqual(transcript.count("· 完成 ·"), 6)
        self.app.session_items["stage-row"] = {"session_id": "stage-2"}
        self.app.session_tree.insert("", "end", iid="stage-row", values=("stage-2", ""))
        self.app.session_tree.selection_set("stage-row")
        self.app.restore_session()
        self.assertEqual(self.requests("history"), [])
        self.assertIsNone(self.app.session_id)
        self.assertIn("独立阶段会话", self.errors[-1])

    def test_unsaved_configuration_and_secret_value_are_not_sent_to_backend(self):
        self.app.model_fields["api_key_env"].set("sk-this-is-a-real-key-shaped-value")
        self.app.save_model_button.invoke()
        self.assertEqual(self.requests("models_set"), [])
        self.assertIn("环境变量名", self.errors[-1])
        set_text(self.app.task, "不能静默使用旧配置", editable=True)
        self.app.run_task()
        self.assertEqual(self.requests("run"), [])
        self.assertIn("尚未保存", self.errors[-1])

    def test_foreign_bridge_and_stale_team_events_are_ignored(self):
        request_id = self.team_task()
        self.bridge.stage("stale-id", role="reviewer", status="completed", text="stale-stage")
        other = OfflineBridge(self.app.events)
        other.stage(request_id, role="reviewer", status="completed", text="foreign-stage")
        self.pump()
        self.assertNotIn("stale-stage", self.app.chat.get("1.0", "end-1c"))
        self.assertNotIn("foreign-stage", self.app.chat.get("1.0", "end-1c"))
        self.bridge.reply(request_id, {"run_id": "finished", "status": "completed", "text": "done", "stages": []})
        self.pump()
        self.bridge.stage(request_id, role="reviewer", status="completed", text="late-stage")
        self.pump()
        self.assertNotIn("late-stage", self.app.chat.get("1.0", "end-1c"))
        self.assertEqual(self.errors, [])

    def test_legacy_model_get_and_set_are_compatible(self):
        self.bridge.legacy = True
        self.app.models_supported = None
        self.app.refresh_status()
        self.pump()
        self.assertFalse(self.app.models_supported)
        self.app.model_fields["model"].set("legacy-fixture")
        self.app.save_model_button.invoke()
        self.assertEqual(self.requests("model_set")[-1][2],
                         {"provider": "deepseek", "model": "legacy-fixture", "base_url": "", "api_key_env": "DEEPSEEK_API_KEY"})
        self.pump()
        self.assertEqual(self.errors, [])


class RealBridgeTkTests(unittest.TestCase):
    def test_real_bridge_registry_and_missing_configuration_block_without_model_calls(self):
        with tempfile.TemporaryDirectory(prefix="agent-team-bridge-") as directory:
            base = Path(directory)
            project = base / "project"
            project.mkdir()
            missing_env = "AGENT_DESKTOP_TEAM_MISSING_KEY"
            with patch.dict(os.environ, {"AGENT_API_KEY_ENV": missing_env}):
                os.environ.pop(missing_env, None)
                root = tk.Tk()
                app = Workbench(root, project, data_dir=base / "data")
                errors = []
                try:
                    def pump_until(condition):
                        deadline = time.monotonic() + 45
                        while not condition() and time.monotonic() < deadline:
                            root.update()
                        self.assertTrue(condition(), app.log.get("1.0", "end-1c"))
                    with patch("workbench.messagebox.showerror", side_effect=lambda title, text, **kwargs: errors.append(text)):
                        pump_until(lambda: app.connected and app.models_supported is True and bool(app.status))
                        self.assertFalse(app.status["key_configured"])
                        app.notebook.select(app.tabs["环境"])
                        app.add_model_button.invoke()
                        app.model_name.set("实际桥接第九槽")
                        app.model_fields["api_key_env"].set(missing_env)
                        app.save_model_button.invoke()
                        pump_until(lambda: not app.config_saving and len(app.models_registry["models"]) == 9)
                        self.assertEqual(app.models_registry["models"][-1]["model"], "")
                        app.role_combos["tester"].current(8)
                        app.save_roles_button.invoke()
                        pump_until(lambda: not app.config_saving and app.models_registry["roles"]["tester"] == "model-9")
                        app.notebook.select(app.tabs["聊天"])
                        app.run_mode_combo.current(1)
                        app.run_mode_combo.event_generate("<<ComboboxSelected>>")
                        set_text(app.task, "缺少配置时不得调用真实模型", editable=True)
                        app.run_button.invoke()
                        pump_until(lambda: not app.active and app.run_label["text"] == "blocked")
                        transcript = app.chat.get("1.0", "end-1c")
                        self.assertIn("未配置 model", transcript)
                        self.assertIn(missing_env, transcript)
                        reports = list((base / "data" / "workspace").glob("*/team_runs/*.json"))
                        self.assertEqual(len(reports), 1)
                        report = json.loads(reports[0].read_text(encoding="utf-8"))
                        self.assertEqual(report["status"], "blocked")
                        self.assertEqual(report["stages"], [])
                        self.assertIn(str(reports[0]), transcript)
                        self.assertIsNone(app.session_id)
                        self.assertEqual(errors, [])
                finally:
                    for client in app.clients:
                        client.close()
                    root.destroy()
                    for client in app.clients:
                        if client.process:
                            client.process.wait(timeout=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
