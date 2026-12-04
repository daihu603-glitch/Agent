"""Offline tests: temporary skill trees only; no Qoder config or plugin execution."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import capability_hub
from capability_hub import SkillsCatalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-skills-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "skills"
        self.root.mkdir()

    def skill(self, relative="one", name="frontend", description="React Vue frontend", body="Selected instructions.", **metadata):
        directory = self.root / relative
        directory.mkdir(parents=True, exist_ok=True)
        header = {"name": name, "description": description, **metadata}
        (directory / "SKILL.md").write_text("---\n" + yaml.safe_dump(header, allow_unicode=True) + "---\n" + body,
                                           encoding="utf-8")
        return directory

    def catalog(self):
        return SkillsCatalog([self.root])

    def only_id(self, catalog):
        return catalog.search("")[0]["id"]

    def test_metadata_and_duplicate_names_have_stable_distinct_ids(self):
        self.skill("a", name="same", id="declared", source="local-library", version="1.2.0", license="MIT")
        self.skill("b", name="same", version="2.0.0")
        first = SkillsCatalog([self.root / "b", self.root, self.root / "a"]).search("")
        second = self.catalog().search("")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 2)
        self.assertEqual(len({item["id"] for item in first}), 2)
        selected = next(item for item in first if item["declared_id"] == "declared")
        self.assertEqual(selected["id"], SkillsCatalog([self.root / "a"]).search("")[0]["id"])
        self.assertEqual((selected["source"], selected["version"], selected["license"]), ("local-library", "1.2.0", "MIT"))
        for item in first:
            self.assertEqual(item["kind"], "instruction")
            self.assertIs(item["runtime_available"], False)
            self.assertNotIn("content", item)

    def test_plugin_cache_versions_are_distinguished(self):
        self.skill("vendor/plugin/1.0.0/skills/backend", name="backend", description="Python 后端")
        self.skill("vendor/plugin/2.0.0/skills/backend", name="backend", description="Python 后端")
        found = self.catalog().search("backend")
        self.assertEqual({item["version"] for item in found}, {"1.0.0", "2.0.0"})
        self.assertEqual(len({item["id"] for item in found}), 2)

    def test_default_roots_and_config_override_without_importing_config(self):
        self.skill()
        fake_config = SimpleNamespace(agent_cfg={"skill_roots": [str(self.root)]})
        with patch.dict(sys.modules, {"config": fake_config}):
            self.assertEqual(len(SkillsCatalog().search("React")), 1)
            self.assertEqual(SkillsCatalog([]).search(""), [])
        with patch.dict(sys.modules, {"config": SimpleNamespace(agent_cfg={})}), patch.object(Path, "home", return_value=self.base):
            catalog = SkillsCatalog()
        self.assertEqual(catalog.roots, (self.base / ".qoder/plugins/cache", self.base / ".qoder/skills"))
        self.assertEqual(catalog.search(""), [])

    def test_missing_root_and_unknown_skill(self):
        catalog = SkillsCatalog([self.base / "absent"])
        self.assertEqual(catalog.search("anything"), [])
        self.assertEqual(catalog.context_for("任务"), "[]")
        self.assertTrue(catalog.warnings)
        with self.assertRaises(KeyError):
            catalog.load("absent")

    def test_invalid_yaml_unsafe_tags_aliases_and_non_mapping_are_skipped(self):
        self.skill("valid")
        headers = ("name: [broken", "!!python/object/apply:os.system ['must-not-run']", "[one, two]", "name: &alias shared\ndescription: *alias")
        for index, header in enumerate(headers):
            directory = self.root / f"invalid-{index}"
            directory.mkdir()
            (directory / "SKILL.md").write_text("---\n" + header + "\n---\nbody", encoding="utf-8")
        with patch("os.system") as executed:
            catalog = self.catalog()
        executed.assert_not_called()
        self.assertEqual(len(catalog.search("")), 1)
        self.assertEqual(len(catalog.warnings), len(headers))

    def test_unclosed_and_oversized_header_and_invalid_utf8_are_skipped(self):
        variants = (b"---\nname: missing\n", b"---\nname: " + b"x" * 33000, b"---\nname: \xff\n---\n")
        for index, content in enumerate(variants):
            directory = self.root / str(index)
            directory.mkdir()
            (directory / "SKILL.md").write_bytes(content)
        self.assertEqual(self.catalog().search(""), [])

    def test_headerless_skill_uses_directory_name(self):
        directory = self.root / "fallback"
        directory.mkdir()
        (directory / "SKILL.md").write_text("# Instructions\nHello", encoding="utf-8")
        catalog = self.catalog()
        self.assertEqual(catalog.search("fallback")[0]["name"], "fallback")
        self.assertEqual(catalog.load(self.only_id(catalog))["content"], "# Instructions\nHello")

    def test_chinese_and_english_domain_queries(self):
        self.skill("front", name="frontend-agent", description="React Vue interface development")
        self.skill("python", name="python-backend", description="FastAPI Django API services")
        self.skill("go", name="golang-pro", description="Go Gin backend")
        self.skill("java", name="java-pro", description="Java Spring backend")
        self.skill("memory", name="episodic-memory", description="Durable agent memory journal")
        self.skill("context", name="context-compression", description="Long context compaction")
        self.skill("embedded", name="firmware", description="Embedded STM32 RTOS MCU")
        catalog = self.catalog()
        for query, expected in (("开发前端页面", "frontend-agent"), ("React", "frontend-agent"),
                                ("Vue", "frontend-agent"), ("Python后端", "python-backend"),
                                ("Go后端", "golang-pro"), ("Java", "java-pro"),
                                ("跨会话记忆", "episodic-memory"), ("长上下文", "context-compression"),
                                ("嵌入式开发", "firmware"), ("后端", "python-backend")):
            with self.subTest(query=query):
                self.assertIn(expected, [item["name"] for item in catalog.search(query)])
        self.assertEqual(catalog.search("unrelatedzzzz"), [])
        self.assertEqual(len(catalog.search("", limit=2)), 2)
        self.assertEqual(catalog.search("", limit=0), [])

    def test_go_word_boundary_does_not_match_django(self):
        self.skill(name="django", description="Web framework")
        self.assertEqual(self.catalog().search("Go"), [])

    def test_chinese_description_matches_task(self):
        self.skill(name="技能", description="支持中文搜索与历史记忆整理")
        self.assertEqual(self.catalog().search("整理历史记忆")[0]["name"], "技能")

    def test_discovery_does_not_read_bodies_resources_or_plugin_modules(self):
        directory = self.skill(body="BODY_ONLY_SENTINEL")
        (directory / "plugin.py").write_text("raise RuntimeError('must not import')", encoding="utf-8")
        (self.root / "settings.json").write_text("not a skill", encoding="utf-8")
        original = Path.open
        opened = []
        def checked_open(path, *args, **kwargs):
            opened.append(path.name)
            self.assertEqual(path.name, "SKILL.md")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", checked_open), patch.object(capability_hub, "_read_text", side_effect=AssertionError("body was read")):
            catalog = self.catalog()
            results = catalog.search("frontend")
            context = catalog.context_for("frontend")
        self.assertEqual(opened, ["SKILL.md"])
        self.assertNotIn("BODY_ONLY_SENTINEL", json.dumps(results) + context)
        self.assertEqual(catalog.search("BODY_ONLY_SENTINEL"), [])

    def test_context_has_at_most_three_metadata_items_and_a_strict_budget(self):
        for index in range(5):
            self.skill(str(index), name=f"react-{index}", body="HIDDEN_INSTRUCTION_BODY")
        catalog = self.catalog()
        text = catalog.context_for("React", max_chars=5000)
        self.assertEqual(len(json.loads(text)), 3)
        self.assertNotIn("HIDDEN_INSTRUCTION_BODY", text)
        self.assertTrue(all(item["next_step"] == "load_skill" for item in json.loads(text)))
        for budget in (0, 1, 2, 25, 500, 1200):
            text = catalog.context_for("React", max_chars=budget)
            self.assertLessEqual(len(text), budget)
            if text:
                self.assertIsInstance(json.loads(text), list)

    def test_dependencies_are_declarations_only(self):
        self.skill(**{"allowed-tools": ["mcp__host__execute", "shell"], "mcp_servers": {"server": {"api_key": "do-not-echo"}}})
        catalog = self.catalog()
        item = catalog.load(self.only_id(catalog))
        self.assertEqual(item["dependencies"]["allowed-tools"], ["mcp__host__execute", "shell"])
        self.assertEqual(item["dependencies"]["mcp_servers"], ["server"])
        self.assertIn("未自动移植", item["dependency_notice"])
        self.assertIs(item["runtime_available"], False)
        self.assertNotIn("do-not-echo", json.dumps(catalog.search("")))
        self.assertNotIn("do-not-echo", item["content"])

    def test_selected_load_only_and_relative_resources(self):
        selected = self.skill("selected", body="SELECTED_BODY")
        self.skill("other", body="UNSELECTED_BODY")
        (selected / "resources").mkdir()
        (selected / "resources/guide.md").write_text("text", encoding="utf-8")
        (selected / "resources/run.py").write_text("raise RuntimeError('not executed')", encoding="utf-8")
        catalog = self.catalog()
        item = next(item for item in catalog.search("") if item["source"] == str(selected))
        original = capability_hub._read_text
        with patch.object(capability_hub, "_read_text", wraps=original) as read:
            result = catalog.load(item["id"])
        self.assertEqual(read.call_count, 1)
        self.assertIn("SELECTED_BODY", result["content"])
        self.assertNotIn("UNSELECTED_BODY", result["content"])
        self.assertEqual(result["resources"], ["resources/guide.md", "resources/run.py"])
        self.assertEqual(catalog.read_resource(item["id"], "resources/guide.md")["content"], "text")
        self.assertIn("not executed", catalog.read_resource(item["id"], "resources/run.py")["content"])

    def test_resource_and_body_length_limits(self):
        directory = self.skill(body="中" * 13000)
        (directory / "note.txt").write_text("界" * 13000, encoding="utf-8")
        catalog = self.catalog()
        skill_id = self.only_id(catalog)
        for limit in (0, 1, 32, 12000):
            with self.subTest(limit=limit):
                loaded = catalog.load(skill_id, max_chars=limit)
                resource = catalog.read_resource(skill_id, "note.txt", max_chars=limit)
                self.assertEqual(len(loaded["content"]), limit)
                self.assertEqual(len(resource["content"]), limit)
                self.assertTrue(loaded["truncated"] and resource["truncated"])
        self.assertEqual(len(catalog.load(skill_id)["content"]), 12000)

    def test_listing_is_bounded_and_private_files_never_opened(self):
        directory = self.skill()
        for index in range(105):
            (directory / f"guide-{index:03}.md").write_text("ok", encoding="utf-8")
        for name in (".env", "credentials.json", "token.txt", "config.json", "settings.yaml", "private.key", "secret.pem"):
            (directory / name).write_text("MUST_NOT_READ", encoding="utf-8")
        catalog = self.catalog()
        skill_id = self.only_id(catalog)
        original = Path.open
        def checked_open(path, *args, **kwargs):
            self.assertEqual(path.name, "SKILL.md")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", checked_open):
            result = catalog.load(skill_id)
        self.assertEqual(len(result["resources"]), 100)
        self.assertTrue(result["resources_truncated"])
        self.assertTrue(all(path.startswith("guide-") for path in result["resources"]))

    def test_traversal_absolute_windows_paths_and_private_files_are_denied(self):
        directory = self.skill()
        (directory / "guide.md").write_text("ok", encoding="utf-8")
        (self.base / "outside.md").write_text("OUTSIDE", encoding="utf-8")
        catalog = self.catalog()
        skill_id = self.only_id(catalog)
        paths = ("../outside.md", "..\\outside.md", "resources/../../outside.md", str(self.base / "outside.md"),
                 "C:\\Users\\secret.md", "C:secret.md", "\\\\server\\share\\file.md", "/etc/passwd", "guide.md:stream", "guide.md.",
                 ".env", "credentials.json", "config.yaml", "nested/secrets.txt", "NUL.txt", "guide.md\x00", "SKILL.md")
        with patch.object(capability_hub, "_read_text", side_effect=AssertionError("must not read")):
            for path in paths:
                with self.subTest(path=path), self.assertRaises((PermissionError, ValueError)):
                    catalog.read_resource(skill_id, path)

    def test_resource_replaced_with_symlink_cannot_escape(self):
        directory = self.skill()
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE", encoding="utf-8")
        catalog = self.catalog()
        skill_id = self.only_id(catalog)
        try:
            (directory / "escape.md").symlink_to(outside)
            (directory / "escape-dir").symlink_to(self.base, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks unavailable: {type(error).__name__}")
        for path in ("escape.md", "escape-dir/outside.md"):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                catalog.read_resource(skill_id, path)
        self.assertEqual(catalog.load(skill_id)["resources"], [])

    def test_symlink_mode_is_denied_without_os_symlink_privilege(self):
        directory = self.skill()
        resource = directory / "guide.md"
        resource.write_text("ok", encoding="utf-8")
        catalog = self.catalog()
        original = Path.lstat
        def fake_lstat(path, *args, **kwargs):
            if path == resource:
                return SimpleNamespace(st_mode=0o120777, st_file_attributes=0)
            return original(path, *args, **kwargs)
        with patch.object(Path, "lstat", fake_lstat), self.assertRaises(PermissionError):
            catalog.read_resource(self.only_id(catalog), "guide.md")

    def test_reparse_points_are_denied_without_windows_symlink_privilege(self):
        directory = self.skill()
        resource = directory / "guide.md"
        resource.write_text("ok", encoding="utf-8")
        catalog = self.catalog()
        original = Path.lstat
        def fake_lstat(path, *args, **kwargs):
            if path == resource:
                return SimpleNamespace(st_mode=0o100644, st_file_attributes=0x400)
            return original(path, *args, **kwargs)
        with patch.object(Path, "lstat", fake_lstat), self.assertRaises(PermissionError):
            catalog.read_resource(self.only_id(catalog), "guide.md")

    def test_symlink_manifest_or_root_cannot_escape(self):
        directory = self.skill()
        linked_root = self.base / "linked"
        try:
            linked_root.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks unavailable: {type(error).__name__}")
        self.assertEqual(SkillsCatalog([linked_root]).search(""), [])
        outside = self.base / "manifest.md"
        outside.write_text("---\nname: escaped\n---\n", encoding="utf-8")
        (directory / "SKILL.md").unlink()
        (directory / "SKILL.md").symlink_to(outside)
        self.assertEqual(self.catalog().search(""), [])

    def test_hardlinked_resources_are_denied(self):
        directory = self.skill()
        outside = self.base / "outside.md"
        outside.write_text("OUTSIDE", encoding="utf-8")
        try:
            os.link(outside, directory / "escape.md")
        except OSError as error:
            self.skipTest(f"hardlinks unavailable: {type(error).__name__}")
        catalog = self.catalog()
        with self.assertRaises(PermissionError):
            catalog.read_resource(self.only_id(catalog), "escape.md")

    def test_secret_redaction_precedes_truncation(self):
        secret = "offline-env-credential-123456"
        literal = "offline-literal-password"
        directory = self.skill(description="React " + secret, body=f"api_key: {literal}\n{secret}\n-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
        (directory / "guide.md").write_text(f"{secret}\npassword: {literal}\nBearer bearer-value", encoding="utf-8")
        with patch.dict(os.environ, {"CAPABILITY_TEST_API_KEY": secret}):
            catalog = self.catalog()
            skill_id = self.only_id(catalog)
            for payload in (catalog.search("React"), catalog.load(skill_id), catalog.context_for("React"),
                            catalog.read_resource(skill_id, "guide.md")):
                rendered = json.dumps(payload)
                for forbidden in (secret, literal, "bearer-value", "BEGIN PRIVATE KEY"):
                    self.assertNotIn(forbidden, rendered)
            resource = catalog.read_resource(skill_id, "guide.md", max_chars=10)
        self.assertEqual(resource["content"], "***REDACTE")
        self.assertNotIn("offline-env", resource["content"])

    def test_plaintext_quoted_and_yaml_block_credentials_are_filtered(self):
        directory = self.skill(body=(
            'password: |\n  block-secret-first\n  block-secret-second\n'
            'api_key: >-\n  folded-secret\n'
            'token: "quoted-\\"secret\\"-value"\n'
            'private_key: unregistered-private-key\n'
            'password=two word password\n'
            'SAFE_CONTENT\n'
        ))
        catalog = self.catalog()
        result = catalog.load(self.only_id(catalog))["content"]
        for forbidden in ("block-secret", "folded-secret", "quoted-", "unregistered-private-key", "two word password"):
            self.assertNotIn(forbidden, result)
        self.assertIn("SAFE_CONTENT", result)
        self.assertIn("REDACTED", result)

    def test_binary_and_oversized_resources_and_bad_limits_are_rejected(self):
        directory = self.skill()
        (directory / "binary.txt").write_bytes(b"a\0b")
        (directory / "huge.txt").write_bytes(b"x" * (1024 * 1024 + 1))
        (directory / "image.png").write_bytes(b"png")
        catalog = self.catalog()
        skill_id = self.only_id(catalog)
        for name in ("binary.txt", "huge.txt", "image.png"):
            with self.subTest(name=name), self.assertRaises((ValueError, PermissionError)):
                catalog.read_resource(skill_id, name)
        for value in (-1, True, "3", 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                catalog.load(skill_id, max_chars=value)
        with self.assertRaises(ValueError):
            catalog.search(None)


class SearchRankingTests(unittest.TestCase):
    def catalog(self, entries):
        # Exercise only search over metadata; never write fixtures or load skill code.
        catalog = SkillsCatalog([])
        catalog._skills = {
            str(index): SimpleNamespace(metadata={
                "id": str(index), "name": name, "description": description,
                "source": "local-metadata", "version": "1.0",
                "kind": "instruction", "runtime_available": False,
            })
            for index, (name, description) in enumerate(entries)
        }
        return catalog

    def test_search_domain_names_outrank_long_description_noise(self):
        catalog = self.catalog([
            ("story-template", "记忆 长对话 长上下文 小说章节历史记忆管理 " * 40),
            ("agent-memory-journal", "Durable episodic notes for agents"),
            ("context-compression", "Summarize conversation history"),
            ("archive-memory", "Remember important facts"),
        ])
        names = [item["name"] for item in catalog.search("记忆 长对话", limit=3)]
        self.assertIn("agent-memory-journal", names)
        self.assertIn("context-compression", names)
        self.assertNotIn("story-template", names)

    def test_search_covers_each_domain_before_repeated_matches(self):
        catalog = self.catalog([
            ("a-memory", "记忆 长对话"),
            ("b-memory", "记忆 长对话"),
            ("c-memory", "记忆 长对话"),
            ("context-compression", "Summarize history"),
        ])
        for query in ("记忆 长对话", "memory context"):
            with self.subTest(query=query):
                names = [item["name"] for item in catalog.search(query, limit=2)]
                self.assertEqual(set(names), {"a-memory", "context-compression"})

    def test_search_chinese_development_sentences_ignore_context_templates(self):
        noise = "小说 短视频 广告模板 上下文 开发 页面 服务 管理 系统 " * 20
        catalog = self.catalog([
            ("story-template", noise), ("video-template", noise), ("ad-template", noise),
            ("frontend-specialist", "React Vue interface development"),
            ("backend-specialist", "API services"),
            ("python-backend-patterns", "FastAPI Django services"),
        ])
        queries = (("帮我开发前端页面并保留上下文", "frontend-specialist"),
                   ("请用React实现前端页面，管理上下文", "frontend-specialist"),
                   ("请用Vue实现前端页面，管理上下文", "frontend-specialist"),
                   ("请开发后端服务并保留上下文", "backend-specialist"),
                   ("请用Python开发后端API并整理上下文", "python-backend-patterns"))
        for query, expected in queries:
            with self.subTest(query=query):
                names = [item["name"] for item in catalog.search(query, limit=3)]
                self.assertEqual(names[0], expected)
                self.assertTrue(set(names).isdisjoint({"story-template", "video-template", "ad-template"}))
        self.assertEqual(catalog.search("Go"), [])

    def test_search_complete_name_is_first_even_with_other_domains(self):
        entries = [("archive-memory", "memory context compression journal " * 40),
                   ("context-compression", "Compress history"),
                   ("memory-context", ""), ("a-memory-context-helper", "memory context")]
        catalog = self.catalog(entries)
        for name, _ in entries:
            with self.subTest(name=name):
                self.assertEqual(catalog.search("  " + name.upper() + "  ")[0]["name"], name)

    def test_search_empty_query_keeps_deterministic_metadata_order(self):
        catalog = self.catalog([("z-memory", "记忆"), ("a-frontend", "React"),
                                ("a-frontend", "Vue"), ("context-compression", "context")])
        expected = catalog.search("")
        catalog._skills = dict(reversed(list(catalog._skills.items())))
        self.assertEqual(catalog.search(" \t\n"), expected)
        self.assertEqual([item["id"] for item in expected], ["1", "2", "3", "0"])
        self.assertEqual(catalog.search("", limit=2), expected[:2])
        self.assertEqual(catalog.search("", limit=0), [])


class SkillToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import only the normal Agent tool stack; never imports installed plugins.
        import tools_skills
        cls.tools_skills = tools_skills

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-skill-tools-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        directory = self.root / "sample"
        directory.mkdir()
        (directory / "SKILL.md").write_text("---\nname: sample\ndescription: React frontend\n---\nINSTRUCTIONS", encoding="utf-8")
        (directory / "guide.md").write_text("RESOURCE", encoding="utf-8")
        self.catalog = SkillsCatalog([self.root])
        self.skill_id = self.catalog.search("")[0]["id"]
        self.patcher = patch.object(self.tools_skills, "get_catalog", return_value=self.catalog)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_tools_are_registered_and_return_structured_results(self):
        from execution_policy import authorization_scope
        from tool_results import ToolResult
        from tools import execute_tool, schemas
        names = {schema["name"] for schema in schemas()}
        self.assertTrue({"search_skills", "load_skill", "read_skill_resource"}.issubset(names))
        with authorization_scope(lambda operation: True):
            found = execute_tool("search_skills", {"query": "前端"})
            loaded = execute_tool("load_skill", {"skill_id": self.skill_id})
            resource = execute_tool("read_skill_resource", {"skill_id": self.skill_id, "path": "guide.md"})
        for result in (found, loaded, resource):
            self.assertIsInstance(result, ToolResult)
            self.assertTrue(result.success, result.content)
            self.assertEqual(result.status, "completed")
            self.assertIs(json.loads(result.content)["runtime_available"], False)
        self.assertEqual(json.loads(loaded.content)["content"].splitlines()[-1], "INSTRUCTIONS")
        self.assertEqual(json.loads(resource.content)["content"], "RESOURCE")
        self.assertEqual(len(json.loads(found.content)["skills"]), 1)

    def test_authorization_denial_prevents_discovery(self):
        from execution_policy import authorization_scope
        from tools import execute_tool
        # Host policy may later mark these read-only tools safe; emulate unknown-tool policy here.
        with authorization_scope(lambda operation: False), patch("execution_policy.needs_authorization", return_value=True):
            result = execute_tool("search_skills", {"query": "React"})
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "AUTHORIZATION_REQUIRED")
        self.tools_skills.get_catalog.assert_not_called()

    def test_tool_failures_have_specific_error_codes(self):
        from execution_policy import authorization_scope
        from tools import execute_tool
        cases = (("load_skill", {"skill_id": "absent"}, "SKILL_NOT_FOUND"),
                 ("read_skill_resource", {"skill_id": self.skill_id, "path": "../escape.md"}, "SKILL_ACCESS_DENIED"),
                 ("read_skill_resource", {"skill_id": self.skill_id, "path": "missing.md"}, "SKILL_RESOURCE_NOT_FOUND"),
                 ("search_skills", {"query": "React", "limit": -1}, "SKILL_INVALID_INPUT"))
        with authorization_scope(lambda operation: True):
            for name, arguments, expected in cases:
                with self.subTest(tool=name, expected=expected):
                    result = execute_tool(name, arguments)
                    self.assertFalse(result.success)
                    self.assertEqual(result.error_code, expected)

    def test_json_remains_valid_after_credential_redaction(self):
        from execution_policy import authorization_scope
        from tools import execute_tool
        secret = 'offline-"quoted"\\credential\nsecond-line'
        (self.root / "sample/guide.md").write_text(secret + "\npassword: literal-password", encoding="utf-8")
        with patch.dict(os.environ, {"CAPABILITY_TEST_TOKEN": secret}), authorization_scope(lambda operation: True):
            result = execute_tool("read_skill_resource", {"skill_id": self.skill_id, "path": "guide.md"})
        self.assertTrue(result.success)
        self.assertIn("REDACTED", json.loads(result.content)["content"])
        self.assertNotIn("offline-", result.content)
        self.assertNotIn("literal-password", result.content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
