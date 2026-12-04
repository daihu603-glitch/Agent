"""Offline tests; only temporary directories are used, and no model is called.

Run: python -B -m unittest discover -s D:/Agent -p test_sessions.py -v
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import session_runtime as runtime
from session_runtime import SessionStore, build_context


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def exchange(number=0, result="中文工具输出", arguments=None):
    call_id = f"call_{number}"
    return [
        {"role": "assistant", "content": [
            {"type": "text", "text": "开始执行"},
            {"type": "tool_use", "id": call_id, "name": "read_file",
             "input": {"path": "src/设备.py"} if arguments is None else arguments}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": result, "is_error": False}]},
    ]


def context_length(view, summary):
    return len(json.dumps(view, ensure_ascii=False)) + len(summary)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="agent-sessions-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = SessionStore(self.root)
        self.sid = self.store.create("main")

    def raw_write(self, payload):
        with closing(sqlite3.connect(self.store.db_path)) as connection, connection:
            connection.execute("UPDATE sessions SET state=? WHERE session_id=?", (payload, self.sid))

    def test_database_location_and_timeout(self):
        project_hash = hashlib.sha256(b"default").hexdigest()[:16]
        self.assertEqual(self.store.db_path, self.root / ".agent_state" / project_hash / "runtime.sqlite3")
        configured = SessionStore(self.root, timeout=2.5)
        with configured._connection() as connection:
            self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 2500)

    def test_create_generated_ids_and_duplicate_rejection(self):
        generated = self.store.create()
        self.assertRegex(generated, r"^[a-zA-Z0-9_-]{1,64}$")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.store.create(self.sid)
        self.assertEqual(self.store.load(self.sid), {"messages": []})

    def test_id_boundary_and_traversal_rejection(self):
        self.store.create("A_-9" * 16)
        for invalid in ("", ".", "../a", "a/b", "a\\b", "a:b", "中文", "a" * 65, "a\n", 3, False):
            with self.subTest(invalid=invalid):
                for operation in (self.store.create, self.store.load,
                                  lambda value: self.store.save(value, {})):
                    with self.assertRaises(ValueError):
                        operation(invalid)

    def test_missing_session_and_save_never_creates(self):
        with self.assertRaises(KeyError):
            self.store.load("missing")
        with self.assertRaises(KeyError):
            self.store.save("missing", {"messages": []})
        self.assertEqual(len(self.store.list_sessions()), 1)

    def test_chinese_recovery_and_deep_copy(self):
        state = {"messages": [user("检查中文设备\nD:\\项目\\设备.py"), *exchange(), assistant("已完成")],
                 "usage": {"input_tokens": 12}, "last_status": "completed", "last_error": ""}
        original = copy.deepcopy(state)
        self.store.save(self.sid, state)
        reopened = SessionStore(self.root)
        loaded = reopened.load(self.sid)
        self.assertEqual(loaded, original)
        loaded["messages"].clear()
        self.assertEqual(reopened.load(self.sid), original)
        self.assertEqual(state, original)

    def test_project_isolation_for_all_read_and_write_apis(self):
        other = SessionStore(self.root, "项目二")
        self.store.save(self.sid, {"messages": [user("第一项目专属") ]})
        memory = self.store.remember("第一项目记忆", approved=True)
        pending = self.store.remember("未批准第一项目记忆")
        self.assertEqual(other.list_sessions(), [])
        self.assertEqual(other.memories(), [])
        self.assertEqual(other.pending_memories(), [])
        for operation in (lambda: other.load(self.sid), lambda: other.search_history(self.sid, "专属"),
                          lambda: other.save(self.sid, {}), lambda: other.approve(memory)):
            with self.assertRaises(KeyError):
                operation()
        self.assertFalse(other.forget(memory))
        self.assertFalse(other.forget(pending))
        other.create(self.sid)
        self.assertEqual(other.load(self.sid), {"messages": []})
        self.assertNotEqual(other.db_path, self.store.db_path)

    def test_project_name_is_hashed_never_used_as_path(self):
        other = SessionStore(self.root, "../../other/project")
        self.assertEqual(other.db_path.parent.parent, self.root / ".agent_state")
        self.assertEqual(len(other.db_path.parent.name), 16)

    def test_foreign_project_database_copy_is_refused(self):
        other = SessionStore(self.root, "other")
        shutil.copyfile(self.store.db_path, other.db_path)
        with self.assertRaisesRegex(ValueError, "project identity"):
            other.list_sessions()

    def test_concurrent_save_uses_atomic_complete_checkpoints(self):
        barrier = threading.Barrier(10)

        def save(number):
            local = SessionStore(self.root)
            barrier.wait(timeout=20)
            for revision in range(4):
                payload = f"{number}:{revision}:" + "完整中文状态" * 600
                local.save(self.sid, {"messages": [user(payload)], "revision": [number, revision]})
                loaded = local.load(self.sid)
                n, r = loaded["revision"]
                self.assertEqual(loaded["messages"][0]["content"], f"{n}:{r}:" + "完整中文状态" * 600)

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(save, range(10)))
        with closing(sqlite3.connect(self.store.db_path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_concurrent_first_initialization_and_create(self):
        barrier = threading.Barrier(8)

        def create(number):
            barrier.wait(timeout=20)
            local = SessionStore(self.root, "concurrent-new")
            local.create(f"session_{number}")
            return local.db_path

        with ThreadPoolExecutor(max_workers=8) as pool:
            paths = list(pool.map(create, range(8)))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(len(SessionStore(self.root, "concurrent-new").list_sessions()), 8)
        self.assertEqual(list(paths[0].parent.glob(".runtime-*")), [])

    def test_concurrent_duplicate_create_only_one_wins(self):
        def create(_):
            try:
                self.store.create("race")
                return True
            except ValueError as error:
                self.assertIn("already exists", str(error))
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(create, range(8))), 1)

    def test_list_metadata_limits(self):
        self.store.create("second")
        metadata = self.store.list_sessions(1)
        self.assertEqual(len(metadata), 1)
        self.assertEqual(set(metadata[0]), {"session_id", "created_at", "updated_at", "size_bytes"})
        self.assertGreater(metadata[0]["size_bytes"], 0)
        self.assertEqual(self.store.list_sessions(0), [])
        for invalid in (-1, 101, True, "5"):
            with self.assertRaises(ValueError):
                self.store.list_sessions(invalid)

    def test_redacts_structured_fields_and_plaintext_patterns(self):
        values = ["hidden-structured", "hidden-key-value", "hidden-password", "hidden-json-value",
                  "sk-live-secretABC123", "PEMPRIVATEBODY", "literal-bearer-value", "env-secret-value"]
        text = ("API_KEY=hidden-key-value password='hidden-password' "
                '"client_secret": "hidden-json-value" sk-live-secretABC123 '
                "Bearer literal-bearer-value\n-----BEGIN PRIVATE KEY-----\nPEMPRIVATEBODY\n-----END PRIVATE KEY----- "
                "env-secret-value")
        state = {"messages": [user(text)], "nested": {"password": values[0]}, "key": "extra-private"}
        original = copy.deepcopy(state)
        with patch.dict(os.environ, {"SERVICE_API_KEY": values[-1]}):
            self.store.save(self.sid, state)
        result = json.dumps(self.store.load(self.sid), ensure_ascii=False)
        for secret in values + ["extra-private"]:
            self.assertNotIn(secret, result)
            self.assertNotIn(secret.encode(), self.store.db_path.read_bytes())
        self.assertIn("REDACTED", result)
        self.assertEqual(state, original)

    def test_redacts_nested_tool_result_and_keeps_metadata(self):
        state = {"messages": [user("任务"), *exchange(result='token=inline-private')],
                 "usage": {"input_tokens": 9, "output_tokens": 3}, "api_key_env": "KEY_VARIABLE",
                 "private_key_path": "D:/certs/client.pem"}
        self.store.save(self.sid, state)
        loaded = self.store.load(self.sid)
        self.assertNotIn("inline-private", json.dumps(loaded))
        self.assertEqual(loaded["usage"], state["usage"])
        self.assertEqual(loaded["api_key_env"], "KEY_VARIABLE")
        self.assertEqual(loaded["private_key_path"], "D:/certs/client.pem")

    def test_redacts_unterminated_pem_and_quoted_multiline_assignment(self):
        text = 'password="first\nsecond" after -----BEGIN RSA PRIVATE KEY-----\nNEVER-CLOSED'
        self.store.save(self.sid, {"messages": [user(text)]})
        loaded = self.store.load(self.sid)["messages"][0]["content"]
        self.assertNotIn("first", loaded)
        self.assertNotIn("second", loaded)
        self.assertNotIn("NEVER-CLOSED", loaded)

    def test_save_invalid_types_and_messages_roll_back(self):
        self.store.save(self.sid, {"messages": [user("原状态")]})
        bad = [[], {"messages": {}}, {"messages": [user(123)]}, {"messages": [{"role": "system", "content": "bad"}]},
               {"messages": [{"role": "assistant", "content": [{"type": "text", "text": 3}]}]},
               {"x": {1: "key"}}, {"x": (1, 2)}, {"x": float("nan")}, {"x": float("inf")}, {"x": b"bytes"}]
        for state in bad:
            with self.subTest(state_type=type(state).__name__):
                with self.assertRaises(ValueError):
                    self.store.save(self.sid, state)
        self.assertEqual(self.store.load(self.sid), {"messages": [user("原状态")]})

    def test_save_depth_and_cycles_are_rejected(self):
        cyclic = {}
        cyclic["x"] = cyclic
        with self.assertRaises(ValueError):
            self.store.save(self.sid, cyclic)
        deep = {}
        for _ in range(70):
            deep = {"x": deep}
        with self.assertRaises(ValueError):
            self.store.save(self.sid, deep)

    def test_exact_8_mib_boundary_in_utf8_bytes(self):
        prefix = {"messages": [user("")]}
        overhead = len(runtime._encode_state(prefix).encode("utf-8"))
        prefix["messages"][0]["content"] = "a" * (runtime.MAX_STATE_BYTES - overhead)
        self.store.save(self.sid, prefix)
        self.assertEqual(len(self.store.load(self.sid)["messages"][0]["content"]), runtime.MAX_STATE_BYTES - overhead)
        prefix["messages"][0]["content"] += "中"
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            self.store.save(self.sid, prefix)

    def test_load_schema_version_and_types(self):
        valid = json.loads(runtime._encode_state({"messages": []}))
        bad_payloads = ["not JSON", "[]", "null", b"bytes", '{"state": {}}',
                        json.dumps(dict(valid, schema="other")), json.dumps(dict(valid, version=2)),
                        json.dumps(dict(valid, version=True)), json.dumps(dict(valid, state=[])),
                        json.dumps(dict(valid, state={"messages": [user(4)]})),
                        json.dumps(dict(valid, state={"x": float("nan")})),
                        '{"schema":"agent-session","version":1,"state":{},"state":{}}']
        for payload in bad_payloads:
            with self.subTest(payload_type=type(payload).__name__):
                self.raw_write(payload)
                with self.assertRaises(ValueError):
                    self.store.load(self.sid)

    def test_load_oversized_and_deep_json_is_rejected(self):
        self.raw_write(" " * (runtime.MAX_STATE_BYTES + 1))
        with self.assertRaises(ValueError):
            self.store.load(self.sid)
        self.raw_write('{"schema":"agent-session","version":1,"state":{"deep":' + "[" * 1000 + "0" + "]" * 1000 + "}}")
        with self.assertRaises(ValueError):
            self.store.load(self.sid)

    def test_restore_incomplete_tool_checkpoint_without_model_view(self):
        messages = [user("当前任务"), exchange()[0]]
        self.store.save(self.sid, {"messages": messages})
        self.assertEqual(self.store.load(self.sid)["messages"], messages)
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            build_context(messages)

    def test_existing_foreign_files_never_overwritten(self):
        for number, payload in enumerate((b"", b"user file do not overwrite")):
            project = f"foreign-{number}"
            database = self.root / ".agent_state" / hashlib.sha256(project.encode()).hexdigest()[:16] / "runtime.sqlite3"
            database.parent.mkdir()
            database.write_bytes(payload)
            with self.assertRaises(ValueError):
                SessionStore(self.root, project)
            self.assertEqual(database.read_bytes(), payload)

    def test_existing_foreign_sqlite_never_overwritten(self):
        project = "foreign-sqlite"
        database = self.root / ".agent_state" / hashlib.sha256(project.encode()).hexdigest()[:16] / "runtime.sqlite3"
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE user_data(value TEXT)")
            connection.execute("INSERT INTO user_data VALUES ('用户数据')")
        before = database.read_bytes()
        with self.assertRaisesRegex(ValueError, "Foreign SQLite"):
            SessionStore(self.root, project)
        self.assertEqual(database.read_bytes(), before)

    def test_tampered_sql_schema_or_version_is_rejected(self):
        with closing(sqlite3.connect(self.store.db_path)) as connection, connection:
            connection.execute("CREATE TRIGGER hostile AFTER INSERT ON sessions BEGIN DELETE FROM memories; END")
        with self.assertRaisesRegex(ValueError, "table schema"):
            self.store.create("blocked")
        with closing(sqlite3.connect(self.store.db_path)) as connection, connection:
            connection.execute("DROP TRIGGER hostile")
            connection.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "schema/version"):
            self.store.load(self.sid)

    def test_root_traversal_and_bad_configuration_rejected(self):
        with self.assertRaisesRegex(ValueError, "traversal"):
            SessionStore(self.root / ".." / self.root.name)
        for timeout in (0, -1, float("inf"), float("nan"), True, "10"):
            with self.assertRaises(ValueError):
                SessionStore(self.root, timeout=timeout)
        for project in ("", None, 4):
            with self.assertRaises(ValueError):
                SessionStore(self.root, project)

    def test_simulated_windows_reparse_database_rejected(self):
        original = Path.lstat
        database = self.store.db_path

        def fake(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == database:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
            return info
        with patch.object(Path, "lstat", fake):
            with self.assertRaisesRegex(ValueError, "reparse"):
                self.store.load(self.sid)

    def test_real_directory_link_is_rejected_on_windows_and_posix(self):
        target = self.root / "link-target"
        target.mkdir()
        link = self.root / "linked-root"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
            self.addCleanup(lambda: link.rmdir() if link.exists() else None)
        else:
            link.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink/reparse"):
            SessionStore(link)
        self.assertEqual(list(target.iterdir()), [])

    def test_symlink_database_and_sqlite_sidecars_rejected(self):
        target = self.root / "target-file"
        target.write_text("unchanged", encoding="utf-8")
        original = Path.lstat
        database = self.store.db_path
        for suffix in ("", "-journal", "-wal", "-shm"):
            rejected = Path(str(database) + suffix)

            def fake(path, *args, **kwargs):
                if path == rejected:
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0)
                return original(path, *args, **kwargs)
            with self.subTest(suffix=suffix), patch.object(Path, "lstat", fake):
                with self.assertRaisesRegex(ValueError, "Symlink/reparse"):
                    self.store.save(self.sid, {})
        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    def test_missing_database_not_silently_recreated(self):
        self.store.db_path.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.store.load(self.sid)
        self.assertFalse(self.store.db_path.exists())

    def test_timeout_error_is_explicit_and_preserves_state(self):
        local = SessionStore(self.root, timeout=0.01)
        with closing(sqlite3.connect(self.store.db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "SQLite runtime storage error.*locked"):
                local.save(self.sid, {"messages": [user("blocked")]})
        self.assertEqual(local.load(self.sid), {"messages": []})


class MemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-memories-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = SessionStore(self.root)

    def test_pending_approval_and_forget_lifecycle(self):
        memory_id = self.store.remember("记住中文项目决策", source="CLI")
        self.assertEqual(self.store.memories(), [])
        self.assertEqual(self.store.memories("中文"), [])
        self.assertEqual(self.store.pending_memories()[0]["memory_id"], memory_id)
        self.assertFalse(self.store.pending_memories()[0]["approved"])
        self.store.approve(memory_id)
        self.store.approve(memory_id)
        self.assertEqual(self.store.pending_memories(), [])
        self.assertTrue(self.store.memories("中文")[0]["approved"])
        self.assertTrue(self.store.forget(memory_id))
        self.assertFalse(self.store.forget(memory_id))
        self.assertEqual(self.store.memories(), [])
        with self.assertRaises(KeyError):
            self.store.approve(memory_id)

    def test_fingerprint_stable_normalized_and_source_independent(self):
        first = self.store.remember("café 中文", source="one")
        second = SessionStore(self.root).remember("cafe\u0301  中文\n", source="two")
        self.assertEqual(first, second)
        self.assertNotEqual(first, self.store.remember("café 中文", kind="decision"))
        self.assertEqual(len(self.store.pending_memories()), 2)

    def test_duplicate_cannot_escalate_approval_or_change_reviewed_text(self):
        memory = self.store.remember("原始  内容", source="first")
        self.assertEqual(self.store.remember("原始 内容", source="second", approved=True), memory)
        self.assertEqual(self.store.memories(), [])
        self.assertEqual(self.store.pending_memories()[0]["content"], "原始  内容")
        self.store.approve(memory)
        self.store.remember("原始 内容", approved=False)
        self.assertEqual(self.store.memories()[0]["source"], "first")

    def test_host_can_create_preapproved_memory(self):
        memory = self.store.remember("宿主确认", kind="decision", approved=True)
        self.assertEqual(self.store.memories()[0]["memory_id"], memory)
        self.assertEqual(self.store.pending_memories(), [])

    def test_forget_pending_and_recreation_is_pending_with_same_id(self):
        memory = self.store.remember("待审条目")
        self.assertTrue(self.store.forget(memory))
        self.assertEqual(self.store.pending_memories(), [])
        self.assertEqual(self.store.remember("待审条目"), memory)
        self.assertEqual(self.store.memories(), [])

    def test_memory_redaction_and_query_limits(self):
        memory = self.store.remember("token=private-memory 中文", source="sk-sourceSecret123", approved=True)
        result = self.store.memories("中文")[0]
        self.assertEqual(result["memory_id"], memory)
        self.assertNotIn("private-memory", result["content"])
        self.assertNotIn("sourceSecret123", result["source"])
        self.assertEqual(self.store.memories("%"), [])
        self.assertEqual(self.store.memories(limit=0), [])
        for kwargs in ({"limit": -1}, {"limit": True}, {"query": None}):
            with self.assertRaises(ValueError):
                self.store.memories(**kwargs)

    def test_concurrent_memory_deduplication(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(lambda _: self.store.remember("并发记忆"), range(20)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.store.pending_memories()), 1)

    def test_memory_invalid_types_and_ids(self):
        for content in ("", "  ", None, 123, "a" * 65537):
            with self.assertRaises(ValueError):
                self.store.remember(content)
        for kwargs in ({"approved": 1}, {"kind": ""}, {"source": None}):
            with self.assertRaises(ValueError):
                self.store.remember("内容", **kwargs)
        for operation in (self.store.approve, self.store.forget):
            with self.assertRaises(ValueError):
                operation("../other")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-history-test-")
        self.addCleanup(temporary.cleanup)
        self.store = SessionStore(Path(temporary.name))
        self.sid = self.store.create()

    def test_literal_chinese_tool_result_search_and_length_bound(self):
        text = "前" * 900 + "中文错误%_[]\\n实际\n下一行" + "后" * 900
        messages = [user("任务"), *exchange(result=text)]
        self.store.save(self.sid, {"messages": messages})
        matches = self.store.search_history(self.sid, "中文错误%_[]\\n实际\n下一行")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["index"], 2)
        self.assertEqual(matches[0]["role"], "user")
        self.assertIn("中文错误", matches[0]["snippet"])
        self.assertLessEqual(len(matches[0]["snippet"]), 480)
        self.assertEqual(self.store.search_history(self.sid, ".*"), [])

    def test_case_sensitive_search_and_limits(self):
        self.store.save(self.sid, {"messages": [user("ABC 中文"), assistant("ABC 中文")]})
        self.assertEqual(len(self.store.search_history(self.sid, "ABC", 1)), 1)
        self.assertEqual(self.store.search_history(self.sid, "abc"), [])
        self.assertEqual(self.store.search_history(self.sid, "ABC", 0), [])
        for query in ("", None, "x" * 4097):
            with self.assertRaises(ValueError):
                self.store.search_history(self.sid, query)
        with self.assertRaises(ValueError):
            self.store.search_history(self.sid, "ABC", -1)

    def test_nested_result_text_is_searchable(self):
        result = [{"type": "text", "text": "嵌套结果 命中"}]
        self.store.save(self.sid, {"messages": [user("任务"), *exchange(result=result)]})
        self.assertEqual(self.store.search_history(self.sid, "嵌套结果")[0]["index"], 2)

    def test_compressed_history_stays_retrievable_and_unchanged(self):
        messages = []
        for number in range(12):
            messages += [user(f"旧任务{number}"), *exchange(number, result=f"原始证据-{number}-" + "x" * 3000), assistant("完成")]
        messages.append(user("当前任务必须完整"))
        original = copy.deepcopy(messages)
        self.store.save(self.sid, {"messages": messages})
        view, summary = build_context(messages, 2200, 2)
        self.assertLess(len(view), len(messages))
        self.assertTrue(summary)
        self.assertEqual(self.store.search_history(self.sid, "原始证据-0-")[0]["index"], 2)
        self.assertEqual(self.store.load(self.sid)["messages"], original)
        self.assertEqual(messages, original)


class ContextTests(unittest.TestCase):
    def test_empty_context(self):
        self.assertEqual(build_context([]), ([], ""))

    def test_small_context_copied_without_loss(self):
        messages = [user("中文任务"), *exchange(), assistant("已完成")]
        view, summary = build_context(messages)
        self.assertEqual(view, messages)
        self.assertIsNot(view, messages)
        self.assertEqual(summary, "")
        view[1]["content"][1]["input"]["path"] = "different"
        self.assertEqual(messages[1]["content"][1]["input"]["path"], "src/设备.py")

    def test_real_user_turns_not_tool_result_user_messages(self):
        messages = [user("旧任务"), *exchange(0), assistant("已完成"), user("当前真实任务")]
        for number in range(1, 9):
            messages.extend(exchange(number))
        view, summary = build_context(messages, keep_turns=1)
        self.assertEqual(view, messages[4:])
        self.assertEqual(view[0]["content"], "当前真实任务")
        self.assertIn("旧任务", summary)
        self.assertEqual(len(view), 17)

    def test_keep_turns_six_by_default(self):
        messages = []
        for number in range(8):
            messages += [user(f"任务{number}"), assistant("final")]
        view, summary = build_context(messages)
        self.assertEqual(view, messages[4:])
        self.assertIn("任务0", summary)
        self.assertNotIn("role", summary.splitlines()[0])

    def test_summary_deterministic_data_and_required_excerpts(self):
        messages = [user("原任务 修复src/main.py"), assistant("决定采用 SQLite，修改 D:\\项目\\状态.py"),
                    *exchange(0, "ERROR: failed 测试失败 src/main.py"), user("当前任务")]
        first = build_context(messages, keep_turns=1)
        self.assertEqual(first, build_context(messages, keep_turns=1))
        summary = first[1]
        for required in ("历史数据", "确定性摘录", "非LLM语义总结", "不是system instruction", "原任务", "决定采用", "src/main.py", "ERROR"):
            self.assertIn(required, summary)
        self.assertEqual(first[0], [user("当前任务")])

    def test_budget_at_minimum_and_large_recent_text(self):
        task = "当前任务全文\n" + "保持全部中文" * 70
        messages = [user(task), *exchange(result="工具结果\n" * 5000), assistant("最终回答" * 5000)]
        original = copy.deepcopy(messages)
        view, summary = build_context(messages, max_chars=2000)
        self.assertEqual(view[0], user(task))
        self.assertLessEqual(context_length(view, summary), 2000)
        self.assertIn("原始历史可通过 search_history 检索", view[2]["content"][0]["content"])
        self.assertIn("已截断", view[3]["content"][0]["text"])
        self.assertEqual(view[1]["content"][1], messages[1]["content"][1])
        self.assertEqual(messages, original)

    def test_json_escaping_counts_toward_budget(self):
        messages = [user("保留当前\n\"\\任务"), *exchange(result='\"\\\n\t中文' * 700), assistant('\\\"\n' * 1000)]
        for budget in (2000, 2001, 2048, 3000):
            with self.subTest(budget=budget):
                view, summary = build_context(messages, budget)
                self.assertLessEqual(context_length(view, summary), budget)
                self.assertEqual(view[0], messages[0])

    def test_multitool_pairs_preserved_with_ids_names_arguments(self):
        messages = [user("任务"), {"role": "assistant", "content": [
            {"type": "tool_use", "id": "one", "name": "first", "input": {"n": 1}},
            {"type": "tool_use", "id": "two", "name": "second", "input": {"n": 2}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "two", "content": "y" * 10000},
                {"type": "tool_result", "tool_use_id": "one", "content": "z" * 10000, "is_error": True}]}]
        view, summary = build_context(messages, 2000)
        self.assertEqual(view[1], messages[1])
        self.assertEqual([block["tool_use_id"] for block in view[2]["content"]], ["two", "one"])
        self.assertTrue(view[2]["content"][1]["is_error"])
        self.assertLessEqual(context_length(view, summary), 2000)

    def test_nested_tool_result_content_truncation(self):
        result = [{"type": "text", "text": "嵌套输出" * 10000}, {"type": "text", "text": "错误" * 10000}]
        messages = [user("任务"), *exchange(result=result)]
        original = copy.deepcopy(messages)
        view, summary = build_context(messages, 2000)
        self.assertLessEqual(context_length(view, summary), 2000)
        self.assertIn("已截断", view[2]["content"][0]["content"][0]["text"])
        self.assertEqual(messages, original)

    def test_current_user_block_task_verbatim_and_assistant_string_truncated(self):
        task = {"role": "user", "content": [{"type": "text", "text": "第一段任务"}, {"type": "text", "text": "第二段全文" * 60}]}
        messages = [task, {"role": "assistant", "content": "回答" * 10000}]
        view, summary = build_context(messages, 2000)
        self.assertEqual(view[0], task)
        self.assertIn("已截断", view[1]["content"])
        self.assertLessEqual(context_length(view, summary), 2000)

    def test_oversized_tool_arguments_error_and_input_unchanged(self):
        arguments = {"script": "large-argument" * 5000, "nested": {"id": 4}}
        messages = [user("当前任务"), *exchange(arguments=arguments)]
        original = copy.deepcopy(messages)
        with self.assertRaisesRegex(ValueError, "tool_use arguments"):
            build_context(messages, 2000)
        self.assertEqual(messages, original)

    def test_oversized_current_task_errors_without_model_call(self):
        model = unittest.mock.Mock()
        messages = [user("当前任务不能裁掉" * 1000)]
        with self.assertRaises(ValueError):
            view, summary = build_context(messages, 2000)
            model.messages.create(messages=view)
        model.messages.create.assert_not_called()
        self.assertEqual(messages[0]["content"], "当前任务不能裁掉" * 1000)

    def test_drops_only_complete_old_turn_when_its_arguments_too_large(self):
        messages = [user("旧任务"), *exchange(arguments={"huge": "x" * 10000}), assistant("旧结果"), user("当前任务")]
        original = copy.deepcopy(messages)
        view, summary = build_context(messages, 2000, keep_turns=6)
        self.assertEqual(view, [user("当前任务")])
        self.assertTrue(summary)
        self.assertLessEqual(context_length(view, summary), 2000)
        self.assertEqual(messages, original)

    def test_no_orphan_tool_pairs_in_dropped_and_retained_turns(self):
        messages = []
        for number in range(9):
            messages += [user(f"任务{number}"), *exchange(number, result="结果" * 1000), assistant("完成" * 100)]
        view, summary = build_context(messages, 2400, keep_turns=3)
        runtime._validate_messages(view, pairs=True)
        self.assertEqual(view[-4], user("任务8"))
        self.assertLessEqual(context_length(view, summary), 2400)

    def test_incomplete_or_mismatched_pairs_rejected_even_in_old_history(self):
        bad = [
            [user("task"), exchange()[0]],
            [user("task"), exchange()[1]],
            [user("task"), exchange()[0], user("next")],
            [user("task"), exchange()[0], {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "wrong", "content": "x"}]}],
        ]
        for messages in bad:
            messages += [user("new task")]
            with self.subTest(length=len(messages)):
                with self.assertRaises(ValueError):
                    build_context(messages, keep_turns=1)

    def test_duplicate_tool_ids_or_missing_parallel_results_rejected(self):
        pair = exchange()
        duplicate = copy.deepcopy(pair[0]["content"][1])
        pair[0]["content"].append(duplicate)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            build_context([user("task"), *pair])
        pair = exchange()
        pair[0]["content"].append(dict(duplicate, id="other"))
        with self.assertRaisesRegex(ValueError, "paired"):
            build_context([user("task"), *pair])

    def test_opaque_image_block_is_preserved_or_budget_rejected(self):
        messages = [user("图片任务"), {"role": "assistant", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 5000}}]}]
        with self.assertRaises(ValueError):
            build_context(messages, 2000)
        self.assertEqual(build_context(messages, 7000)[0], messages)

    def test_invalid_budget_keep_turns_and_message_types(self):
        for budget in (0, 1999, True, 2000.0):
            with self.assertRaises(ValueError):
                build_context([], budget)
        for keep in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                build_context([], keep_turns=keep)
        for messages in ({}, [user(3)], [{"role": "system", "content": "policy"}],
                         [{"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "tool", "input": []}]}]):
            with self.assertRaises(ValueError):
                build_context(messages)

    def test_summary_and_view_bounded_for_many_old_turns(self):
        messages = []
        for number in range(120):
            messages += [user(f"任务{number}" + "中文" * 80), assistant("决定采用 src/file.py。ERROR: 失败" * 8)]
        messages.append(user("最后任务"))
        view, summary = build_context(messages, 2000, 2)
        self.assertLessEqual(len(summary), 500)
        self.assertLessEqual(context_length(view, summary), 2000)
        self.assertEqual(view[-1], user("最后任务"))

    def test_tool_arguments_are_never_sanitized_or_rewritten_in_request_view(self):
        arguments = {"token": "literal-required-argument", "script": 'key=value\n"\\'}
        messages = [user("当前任务"), *exchange(arguments=arguments)]
        view, _ = build_context(messages)
        self.assertEqual(view[1]["content"][1]["input"], arguments)

    def test_mixed_tool_results_and_new_user_task_are_kept_together(self):
        task_text = "新的用户任务必须全文保留" * 30
        messages = [user("原任务"), *exchange(result="工具日志" * 5000)]
        messages[-1]["content"].append({"type": "text", "text": task_text})
        original = copy.deepcopy(messages)
        view, summary = build_context(messages, 2000, 1)
        self.assertEqual(view[-1]["content"][-1]["text"], task_text)
        self.assertEqual(view[1]["content"][1], messages[1]["content"][1])
        self.assertLessEqual(context_length(view, summary), 2000)
        self.assertEqual(messages, original)

    def test_module_import_does_not_load_plugins_or_model_clients(self):
        # A fresh interpreter also avoids relying on other test modules' imports.
        import subprocess
        import sys
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import session_runtime; "
                "assert not any(x == 'agent' or x == 'tools' or x.startswith('tools_') "
                "or x == 'model_client' or x == 'config' for x in sys.modules)")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(Path(__file__).parent)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
