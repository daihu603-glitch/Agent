"""Focused desktop checks; no model calls, installations or full core regression.

python -B integrations/desktop/test_desktop.py
AGENT_DESKTOP_REAL_SMOKE=1 enables the real bridge + Tk golden path.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from desktop_support import BridgeClient, Document, FileConflictError, confined_path, decode_frame, encode_request
from workbench import Workbench


class FileSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="agent-desktop-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.project = self.base / "project"
        self.project.mkdir()
        self.file = self.project / "代码.py"
        self.file.write_bytes(b"\xef\xbb\xbf" + "print('中文')\r\n".encode("utf-8"))

    def test_atomic_utf8_bom_and_line_endings(self) -> None:
        document = Document(self.project, self.file)
        with patch("desktop_support.os.replace", wraps=os.replace) as replace:
            document.save("print('已保存')\n")
        replace.assert_called_once()
        self.assertEqual(self.file.read_bytes(), b"\xef\xbb\xbf" + "print('已保存')\r\n".encode("utf-8"))
        self.assertEqual(list(self.project.glob(".workbench-*")), [])
        document.save("print('再次保存')\n")
        self.assertEqual(Document(self.project, self.file).text, "print('再次保存')\n")

    def test_same_size_external_edit_is_not_overwritten(self) -> None:
        self.file.write_text("abcd", encoding="utf-8")
        document = Document(self.project, self.file)
        original = self.file.stat()
        self.file.write_text("wxyz", encoding="utf-8")
        os.utime(self.file, ns=(original.st_atime_ns, original.st_mtime_ns))
        with self.assertRaises(FileConflictError):
            document.save("mine")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "wxyz")

    def test_external_edit_during_save_is_not_overwritten(self) -> None:
        document = Document(self.project, self.file)
        real_fsync = os.fsync

        def modify(fd: int) -> None:
            real_fsync(fd)
            self.file.write_text("external", encoding="utf-8")
        with patch("desktop_support.os.fsync", side_effect=modify):
            with self.assertRaises(FileConflictError):
                document.save("mine")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "external")
        self.assertEqual(list(self.project.glob(".workbench-*")), [])

    def test_deleted_file_does_not_get_recreated(self) -> None:
        document = Document(self.project, self.file)
        self.file.unlink()
        with self.assertRaises(FileConflictError):
            document.save("mine")
        self.assertFalse(self.file.exists())

    def test_outside_and_parent_traversal_denied(self) -> None:
        outside = self.base / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        for path in (outside, Path("../outside.json")):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                Document(self.project, path)

    def test_links_and_hardlinks_denied(self) -> None:
        hardlink = self.project / "hard.py"
        os.link(self.file, hardlink)
        with self.assertRaises(PermissionError):
            Document(self.project, hardlink)
        hardlink.unlink()
        link = self.project / "link.py"
        try:
            link.symlink_to(self.file)
        except OSError:
            return  # Windows without symbolic-link privilege; hardlink was tested.
        with self.assertRaises(PermissionError):
            confined_path(self.project, link)

    def test_binary_and_invalid_utf8_denied(self) -> None:
        for payload in (b"hello\x00world", b"\xff\xfe"):
            self.file.write_bytes(payload)
            with self.assertRaises((ValueError, UnicodeError)):
                Document(self.project, self.file)

    def test_failed_replace_keeps_original_and_cleans_temporary(self) -> None:
        document = Document(self.project, self.file)
        original = self.file.read_bytes()
        with patch("desktop_support.os.replace", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                document.save("mine")
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(list(self.project.glob(".workbench-*")), [])


class ProtocolTests(unittest.TestCase):
    def test_single_utf8_ndjson_frame_with_newlines_in_task(self) -> None:
        task = '中文\n"quoted"\r\nsecond line'
        frame = encode_request("a", "run", {"task": task})
        self.assertEqual(frame.count("\n"), 1)
        self.assertTrue(frame.endswith("\n"))
        self.assertEqual(json.loads(frame)["params"]["task"], task)
        self.assertIn("中文", frame)
        with self.assertRaises(ValueError):
            encode_request("b", "call", {"x": float("nan")})

    def test_replies_errors_and_events(self) -> None:
        for frame in ('{"id":"x","result":{}}', '{"id":"x","error":{"message":"失效"}}',
                      '{"event":"log","request_id":"x","data":{"text":"一行\\n二行"}}'):
            self.assertIsInstance(decode_frame(frame), dict)
        for frame in ("[]", "{}", '{"id":1}', '{"id":1,"result":{},"error":{}}', "not json"):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                decode_frame(frame)

    def test_close_denies_approvals_before_cancel_and_eof(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            client = BridgeClient(base / "core", base / "project", base / "data", queue.Queue())
            client.approvals.add("operation-1")
            client.stopped.set()
            client.close()
            frames = []
            while not client.outgoing.empty():
                frames.append(client.outgoing.get_nowait())
            self.assertIsNone(frames[-1])
            denial = json.loads(frames[0])
            self.assertEqual(denial["method"], "approval")
            self.assertIs(denial["params"]["allowed"], False)
            self.assertEqual(json.loads(frames[1])["method"], "cancel")
            with self.assertRaises(RuntimeError):
                client.send("status")

    def test_source_runtime_directories_denied(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for data in (base / "core" / "data", base / "project" / "data"):
                with self.assertRaises(ValueError):
                    BridgeClient(base / "core", base / "project", data, queue.Queue())

    def test_missing_bridge_reports_error_without_worker_tk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            events = queue.Queue()
            client = BridgeClient(base / "core", base / "project", base / "data", events)
            client.start()
            self.assertTrue(client.stopped.wait(3))
            messages = []
            while not events.empty():
                messages.append(events.get_nowait())
            self.assertTrue(any(kind == "log" and "ide_bridge.py" in text for _, kind, text in messages))


class TkSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = Workbench(self.root)
        self.temporary = tempfile.TemporaryDirectory(prefix="agent-desktop-ui-")
        self.project = Path(self.temporary.name)
        self.app.project = self.project
        self.file = self.project / "code.c"
        self.file.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        self.other = self.project / "data.json"
        self.other.write_text("{}\n", encoding="utf-8")
        self.assertTrue(self.app.open_document(self.file))
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self._destroy_window)

    def _destroy_window(self) -> None:
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except tk.TclError:
            pass

    def test_themes_persistence_and_mcp_templates(self) -> None:
        import tomllib
        self.app.data_dir = self.project / "preferences"
        for theme in self.app.themes:
            self.app.theme.set(theme)
            self.app.apply_theme()
            self.assertEqual(self.app.editor.cget("background"), self.app.themes[theme][0])
            self.assertEqual(json.loads((self.app.data_dir / "preferences.json").read_text(encoding="utf-8"))["theme"], theme)
        for host in ("Codex", "Qoder", "通用MCP"):
            content = self.app.mcp_template(host, self.app.core, self.project, self.app.data_dir, sys.executable)
            parsed = tomllib.loads(content) if host == "Codex" else json.loads(content)
            server = parsed["mcp_servers" if host == "Codex" else "mcpServers"]["embedded_agent"]
            self.assertEqual(server["args"][-2:], ["--approval-mode", "deny"])
            self.assertIn(str(self.project), server["args"])

    def test_model_form_uses_bridge_and_capability_pages_exist(self) -> None:
        values = {"provider": "openai-compatible", "model": "local-fixture", "base_url": "http://127.0.0.1:11434/v1", "api_key_env": "LOCAL_MODEL_KEY"}
        for name, value in values.items():
            self.app.model_fields[name].set(value)
        with patch.object(self.app, "_request") as request:
            self.app.save_model()
        self.assertEqual(request.call_args.args[0:2], ("model_set", values))
        labels = [self.app.notebook.tab(tab, "text") for tab in self.app.notebook.tabs()]
        self.assertIn("插件", labels)
        self.assertIn("项目经验", labels)
        self.assertIsNotNone(self.app.icon)

    def test_destroy_cancels_registered_callbacks(self) -> None:
        self.assertTrue(self.app.after_ids)
        self.root.update_idletasks()
        self.root.destroy()
        self.assertEqual(self.app.after_ids, set())
        self.assertTrue(self.app.closing)

    def test_dirty_cancel_and_discard_are_explicit(self) -> None:
        self.app.editor.insert("end-1c", "// changed\n")
        with patch("workbench.messagebox.askyesnocancel", return_value=None) as prompt:
            self.assertFalse(self.app.open_document(self.other))
        prompt.assert_called_once()
        self.assertEqual(self.app.document.path, self.file)
        with patch("workbench.messagebox.askyesnocancel", return_value=False):
            self.assertTrue(self.app.open_document(self.other))
        self.assertNotIn("changed", self.file.read_text(encoding="utf-8"))

    def test_ui_conflict_keeps_editor_content(self) -> None:
        self.app.editor.insert("end-1c", "// mine\n")
        self.file.write_text("// external\n", encoding="utf-8")
        with patch("workbench.messagebox.showerror") as error:
            self.assertFalse(self.app.save_document())
        error.assert_called_once()
        self.assertIn("// mine", self.app.editor.get("1.0", "end-1c"))
        self.assertEqual(self.file.read_text(encoding="utf-8"), "// external\n")

    def test_approval_is_main_thread_native_dialog_and_defaults_deny(self) -> None:
        client = BridgeClient(self.project / "core", self.project / "project", self.project / "data", queue.Queue())
        self.app.bridge = client
        operation = {"tool": "project_write_file", "arguments": {"path": "代码.c", "content": "修改"}}
        self.app.approval_queue.append((client, {"approval_id": "approval-1", "operation": operation}))
        main_thread = threading.get_ident()

        def answer(title: str, text: str, **kwargs) -> bool:
            self.assertEqual(threading.get_ident(), main_thread)
            self.assertIn("代码.c", text)
            self.assertIn("project_write_file", text)
            self.assertEqual(kwargs["default"], "no")
            return False
        with patch("workbench.messagebox.askyesno", side_effect=answer):
            self.app._show_approval()
        response = json.loads(client.outgoing.get_nowait())
        self.assertEqual(response["method"], "approval")
        self.assertIs(response["params"]["allowed"], False)

    def test_background_job_only_changes_ui_after_queue_pump(self) -> None:
        main_thread = threading.get_ident()
        threads = []
        ready = threading.Event()

        def action() -> int:
            threads.append(threading.get_ident())
            ready.set()
            return 42

        def success(result, error) -> None:
            self.assertIsNone(error)
            self.assertEqual(threading.get_ident(), main_thread)
            self.app.run_label.configure(text=str(result))
        self.app._job(action, success)
        self.assertTrue(ready.wait(2))
        deadline = time.monotonic() + 2
        while self.app.run_label.cget("text") != "42" and time.monotonic() < deadline:
            self.root.update()
        self.assertNotEqual(threads, [main_thread])
        self.assertEqual(self.app.run_label.cget("text"), "42")


@unittest.skipUnless(os.environ.get("AGENT_DESKTOP_REAL_SMOKE") == "1", "set AGENT_DESKTOP_REAL_SMOKE=1 for real core/Tk smoke")
class RealGoldenPathTests(unittest.TestCase):
    def test_real_window_tree_edit_save_core_status_tools_skills_and_blocked_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-desktop-golden-") as directory:
            base = Path(directory)
            project = base / "project"
            project.mkdir()
            source = project / "真实代码.py"
            source.write_text("print('你好')\n", encoding="utf-8")
            key_environment = {"AGENT_API_KEY_ENV": "AGENT_DESKTOP_SMOKE_MISSING_KEY"}
            with patch.dict(os.environ, key_environment):
                os.environ.pop("AGENT_DESKTOP_SMOKE_MISSING_KEY", None)
                root = tk.Tk()
                app = Workbench(root, project, data_dir=base / "data")
                errors = []
                try:
                    def pump_until(condition, seconds=60) -> None:
                        deadline = time.monotonic() + seconds
                        while not condition() and time.monotonic() < deadline:
                            root.update()
                            time.sleep(0.01)
                        self.assertTrue(condition(), app.log.get("1.0", "end-1c"))
                    with patch("workbench.messagebox.showerror", side_effect=lambda title, text, **kwargs: errors.append(text)):
                        pump_until(lambda: bool(app.status) and len(app.tools) >= 100 and bool(app.skill_tree.get_children()))
                        self.assertFalse(app.status["key_configured"])
                        self.assertGreaterEqual(app.status["tools_count"], 100)
                        self.assertGreater(app.status["skills_count"], 0)
                        pump_until(lambda: any(path == source for path in app.tree_paths.values()))
                        self.assertTrue(app.open_document(source))
                        app.editor.insert("end-1c", "# 桌面保存\n")
                        self.assertTrue(app.save_document())
                        self.assertIn("# 桌面保存", source.read_text(encoding="utf-8"))
                        app.skill_tree.selection_set(app.skill_tree.get_children()[0])
                        app.load_skill()
                        pump_until(lambda: not app.active)
                        self.assertTrue(app.skill_body.get("1.0", "end-1c").strip())
                        app.task.insert("1.0", "检查此项目")
                        app.run_task()
                        pump_until(lambda: not app.active)
                        self.assertEqual(app.run_label.cget("text"), "blocked")
                        self.assertIn("未设置环境变量", app.chat.get("1.0", "end-1c"))
                        self.assertEqual(errors, [])
                        # Use actual core persistence, confined to the temporary data directory.
                        core = Path(__file__).resolve().parents[2]
                        sys.path.insert(0, str(core))
                        try:
                            from session_runtime import SessionStore
                            project_id = "project-" + hashlib.sha256(os.fsencode(str(project.resolve()))).hexdigest()[:20]
                            store = SessionStore(base / "data" / "workspace" / project_id, project_id)
                            session_id = store.create()
                            store.save(session_id, {"messages": [{"role": "user", "content": "恢复内容"}]})
                            memory_id = store.remember("测试用户偏好", kind="preference")
                        finally:
                            sys.path.remove(str(core))
                        app.refresh_sessions()
                        pump_until(lambda: any(item.get("session_id") == session_id for item in app.session_items.values()))
                        session_item = next(key for key, item in app.session_items.items() if item.get("session_id") == session_id)
                        app.session_tree.selection_set(session_item)
                        app.restore_session()
                        pump_until(lambda: not app.active)
                        self.assertEqual(app.session_id, session_id)
                        self.assertIn("恢复内容", app.chat.get("1.0", "end-1c"))
                        app.refresh_memory()
                        pump_until(lambda: any(item.get("memory_id") == memory_id for item in app.memory_items.values()))
                        app.memory_tree.selection_set(next(key for key, item in app.memory_items.items() if item["memory_id"] == memory_id))
                        with patch("workbench.messagebox.askyesno", return_value=True):
                            app.change_memory("approve")
                        pump_until(lambda: not app.active)
                        self.assertEqual(store.memories()[0]["memory_id"], memory_id)
                        app.memory_mode.set("list")
                        app.refresh_memory()
                        pump_until(lambda: any(item.get("memory_id") == memory_id for item in app.memory_items.values()))
                        app.memory_tree.selection_set(next(key for key, item in app.memory_items.items() if item["memory_id"] == memory_id))
                        with patch("workbench.messagebox.askyesno", return_value=True):
                            app.change_memory("forget")
                        pump_until(lambda: not app.active)
                        self.assertEqual(store.memories(), [])
                        # Exercise the actual authorization event -> main thread -> bridge reply.
                        write_index = next(index for index, item in enumerate(app.tools) if item["name"] == "run_project_command")
                        app.tool_tree.selection_set(str(write_index))
                        root.update()
                        operation_args = {"root": "source", "argv": ["python", "-B", "-c",
                                          "from pathlib import Path; Path('approved.txt').write_text('approved', encoding='utf-8')"]}
                        app.tool_arguments.delete("1.0", "end")
                        app.tool_arguments.insert("1.0", json.dumps(operation_args, ensure_ascii=False))
                        with patch("workbench.messagebox.askyesno", return_value=True) as approval:
                            app.call_tool()
                            pump_until(lambda: not app.active)
                        approval.assert_called_once()
                        self.assertTrue(json.loads(app.tool_output.get("1.0", "end-1c"))["success"], app.tool_output.get("1.0", "end-1c"))
                        self.assertEqual((project / "approved.txt").read_text(encoding="utf-8"), "approved")
                        # Close while the next authorization is queued; it must be denied.
                        app.tool_tree.selection_set(str(write_index))
                        root.update()
                        app.tool_arguments.delete("1.0", "end")
                        denied_args = {"root": "source", "argv": ["python", "-B", "-c",
                                       "from pathlib import Path; Path('denied.txt').write_text('denied', encoding='utf-8')"]}
                        app.tool_arguments.insert("1.0", json.dumps(denied_args, ensure_ascii=False))
                        with patch.object(app, "_show_approval"):
                            app.call_tool()
                            pump_until(lambda: bool(app.approval_queue))
                            process = app.bridge.process
                            app.close()
                        deadline = time.monotonic() + 7
                        while time.monotonic() < deadline:
                            try:
                                root.update()
                                if not root.winfo_exists():
                                    break
                            except tk.TclError:
                                break
                            time.sleep(0.01)
                        self.assertIsNotNone(process.poll(), "bridge process survived UI close")
                        self.assertFalse((project / "denied.txt").exists())
                        self.assertEqual(errors, [])
                        print("REAL GOLDEN:", app.status["tools_count"], "tools;", app.status["skills_count"],
                              "skills; UTF-8 save; load_skill; blocked run; history; memory approve/forget; approval; close-deny OK")
                finally:
                    for client in app.clients:
                        client.close()
                    try:
                        root.destroy()
                    except tk.TclError:
                        pass
                    for client in app.clients:
                        if client.process:
                            client.process.wait(timeout=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
