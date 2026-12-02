"""Real temporary Git repositories/processes; model and GitHub are explicit fixtures."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml
import upgrade_pipeline as up


class Client:
    def __init__(self, patches):
        self.patches = iter(patches)
        self.messages = self
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        return dict(stop_reason="end_turn", content=[dict(type="text", text=json.dumps(next(self.patches)))],
                    usage=dict(input_tokens=100, output_tokens=30))


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.command("init", "-b", "main")
        self.command("config", "user.name", "Fixture")
        self.command("config", "user.email", "fixture@localhost")
        self.command("config", "core.autocrlf", "false")
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a-b\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass Test(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(6, 7), 13)\n", encoding="utf-8")
        (self.repo / "项目说明.md").write_text("# Fixture\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        self.command("add", ".")
        self.command("commit", "-m", "baseline")
        self.cfg_path = self.root / "upgrade.yaml"
        self.raw = dict(repo="repo", base="main", source_files=["calc.py"], context_files=["test_calc.py"],
                        project_doc="项目说明.md", output="runs", github_repository="owner/project",
                        tests=[["{python}", "-B", "-m", "unittest", "test_calc", "-v"]], max_attempts=2, test_timeout=20)
        self.cfg_path.write_text(yaml.safe_dump(self.raw, allow_unicode=True), encoding="utf-8")
        self.cfg = up.load_config(self.cfg_path)
        self.good = dict(summary="修复加法误用减法；实际单测验证。", edits=[dict(path="calc.py", content="def add(a, b):\n    return a+b\n")])

    def command(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        proc = subprocess.run(["git", *args], cwd=self.repo, env=env, capture_output=True)
        if proc.returncode:
            raise RuntimeError(proc.stderr.decode(errors="replace"))
        return proc.stdout.decode().strip()

    def run_good(self):
        return up.run(self.cfg, "加法运算错误", client=Client([self.good]))

    def mock_network(self, report, calls):
        real_git = up.git
        def git(repo, *args, network=False, **kwargs):
            if not network:
                return real_git(repo, *args, **kwargs)
            calls.append(args)
            if args[0] == "ls-remote":
                if args[-1] == "refs/heads/main":
                    return report["base_sha"] + "\trefs/heads/main"
                return ""
            return ""
        def api(repository, suffix, body=None):
            calls.append(("api", suffix, body))
            if body is None:
                return []
            self.assertTrue(body["draft"])
            self.assertEqual(body["base"], "main")
            return {"html_url": "https://github.com/owner/project/pull/1", "head": {"sha": report["commit"]}, "base": {"ref": "main"}}
        return git, api

    def test_real_git_repair_and_tests_preserve_original(self):
        original = up.snapshot(self.repo)
        report, folder = self.run_good()
        self.assertEqual(report["status"], "ready_for_review", report)
        self.assertFalse(report["baseline_tests"][0]["passed"])
        self.assertTrue(report["attempts"][0]["passed"])
        self.assertEqual(up.snapshot(self.repo), original)
        self.assertEqual(self.command("branch", "--show-current"), "main")
        self.assertTrue(report["original_unchanged"])
        self.assertNotEqual(report["commit"], report["base_sha"])
        self.assertIn("待人工合并", (folder / "checkout/项目说明.md").read_text(encoding="utf-8"))

    def test_retry_uses_actual_failed_results(self):
        bad = copy.deepcopy(self.good)
        bad["edits"][0]["content"] = "def add(a,b):\n    return 0\n"
        client = Client([bad, self.good])
        report, _ = up.run(self.cfg, "加法错误", client=client)
        self.assertEqual(report["status"], "ready_for_review")
        self.assertEqual([a["passed"] for a in report["attempts"]], [False, True])
        self.assertEqual(client.calls, 2)

    def test_failed_tests_never_create_commit_or_publish(self):
        bad = copy.deepcopy(self.good)
        bad["edits"][0]["content"] = "def add(a,b):\n    return 0\n"
        report, _ = up.run(self.cfg, "加法错误", client=Client([bad, bad]))
        self.assertEqual(report["status"], "tests_failed")
        self.assertNotIn("commit", report)
        with self.assertRaises(up.Blocked):
            up.publish(self.cfg, report["run_id"])

    def test_draft_pr_uses_exact_tested_commit_only(self):
        report, folder = self.run_good()
        calls = []
        git, api = self.mock_network(report, calls)
        with patch.object(up, "git", git), patch.object(up, "github_api", api):
            published = up.publish(self.cfg, report["run_id"])
        self.assertEqual(published["status"], "awaiting_owner_review")
        pushes = [c for c in calls if c[0] == "push"]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0][2], report["commit"] + ":refs/heads/" + report["branch"])
        self.assertFalse(any("merge" in str(c) for c in calls))
        self.assertTrue((folder / "review.md").exists())

    def test_changed_candidate_blocks_publish_before_network(self):
        report, folder = self.run_good()
        (folder / "checkout/calc.py").write_text("bad mutation", encoding="utf-8")
        with patch.object(up, "github_api") as api, self.assertRaises(up.Blocked):
            up.publish(self.cfg, report["run_id"])
        api.assert_not_called()

    def test_changed_main_blocks_publish(self):
        report, _ = self.run_good()
        (self.repo / "calc.py").write_text("external user work", encoding="utf-8")
        with self.assertRaises(up.Blocked):
            up.publish(self.cfg, report["run_id"])

    def test_remote_baseline_mismatch_prevents_push(self):
        report, _ = self.run_good()
        real = up.git
        calls = []
        def git(repo, *args, network=False):
            if network:
                calls.append(args)
                return "0" * 40 + "\trefs/heads/main"
            return real(repo, *args)
        with patch.object(up, "git", git), self.assertRaises(up.Blocked):
            up.publish(self.cfg, report["run_id"])
        self.assertFalse(any(c[0] == "push" for c in calls))

    def test_publication_retests_and_rejects_fake_saved_pass(self):
        report, folder = self.run_good()
        with patch.object(up, "test_suite", return_value=[dict(passed=False)]), patch.object(up, "github_api") as api:
            with self.assertRaises(up.Blocked):
                up.publish(self.cfg, report["run_id"])
        self.assertEqual(json.loads((folder / "report.json").read_text(encoding="utf-8"))["status"], "tests_failed")
        api.assert_not_called()

    def test_model_cannot_write_tests_or_escape(self):
        for name in ["../calc.py", "test_calc.py", "TEST_calc.py", ".git/config", "config.yaml", "C:/escape", "upgrade_pipeline.py", "Upgrade_Pipeline.py"]:
            with self.subTest(name=name):
                candidate = copy.deepcopy(self.good)
                candidate["edits"][0]["path"] = name
                report, _ = up.run(self.cfg, "fixture", client=Client([candidate]))
                self.assertEqual(report["status"], "blocked")
                self.assertEqual((self.repo / "calc.py").read_text(), "def add(a, b):\n    return a-b\n")

    def test_dirty_repository_rejected_before_model_call(self):
        (self.repo / "calc.py").write_text("work", encoding="utf-8")
        client = Client([self.good])
        with self.assertRaises(up.Blocked):
            up.run(self.cfg, "fixture", client=client)
        self.assertEqual(client.calls, 0)

    def test_missing_git_is_explicit_blocker(self):
        self.cfg["repo"] = str(self.root)
        with self.assertRaisesRegex(up.Blocked, "Git"):
            up.preflight(self.cfg)

    def test_private_tracked_file_rejected(self):
        (self.repo / ".env").write_text("API_KEY=dummy")
        self.command("add", ".env")
        self.command("commit", "-m", "bad fixture")
        with self.assertRaises(up.Blocked):
            up.preflight(self.cfg)

    def test_secrets_not_sent_or_written(self):
        secret = "fixture-upgrade-credential-783915"
        candidate = copy.deepcopy(self.good)
        candidate["edits"][0]["content"] += "\nVALUE='" + secret + "'\n"
        with patch.dict(os.environ, GH_TOKEN=secret):
            report, folder = up.run(self.cfg, "fixture " + secret, client=Client([candidate]))
        self.assertEqual(report["status"], "blocked")
        self.assertNotIn(secret, (folder / "report.json").read_text(encoding="utf-8"))
        self.assertNotIn(secret, (folder / "checkout/calc.py").read_text(encoding="utf-8"))

    def test_invalid_config_and_empty_tests(self):
        for updates in [dict(tests=[]), dict(source_files=["test_calc.py"]), dict(max_attempts=0),
                        dict(tests=[["cmd", "/c", "echo pass"]]), dict(github_repository="https://evil.example/a/b")]:
            raw = {**self.raw, **updates}
            self.cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
            with self.assertRaises(up.Blocked):
                up.load_config(self.cfg_path)

    def test_test_process_has_no_credentials(self):
        self.cfg["tests"] = [["{python}", "-c", "import os; assert 'GH_TOKEN' not in os.environ; assert 'DEEPSEEK_API_KEY' not in os.environ"]]
        with patch.dict(os.environ, GH_TOKEN="not-in-test", DEEPSEEK_API_KEY="not-in-test"):
            results = up.test_suite(self.cfg, self.repo)
        self.assertTrue(results[0]["passed"])

    def test_tests_modifying_source_invalidates_evidence(self):
        self.cfg["tests"] = [["{python}", "-c", "from pathlib import Path; Path('calc.py').write_text('mutated')"]]
        report, _ = up.run(self.cfg, "fixture", client=Client([self.good]))
        self.assertEqual(report["status"], "blocked")

    def test_sdk_object_response_supported(self):
        response = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(self.good))],
                                   usage=SimpleNamespace(input_tokens=12, output_tokens=4))
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: response))
        report, _ = up.run(self.cfg, "fixture", client=client)
        self.assertEqual(report["status"], "ready_for_review")

    def test_forged_run_id_rejected(self):
        for value in ["../../outside", "", "main"]:
            with self.assertRaises(up.Blocked):
                up.publish(self.cfg, value)

    def test_no_source_change_cannot_be_claimed_as_repair(self):
        candidate = copy.deepcopy(self.good)
        candidate["edits"][0]["content"] = (self.repo / "calc.py").read_text()
        self.cfg["tests"] = [["{python}", "-c", "pass"]]
        report, _ = up.run(self.cfg, "fixture", client=Client([candidate]))
        self.assertEqual(report["status"], "blocked")

    def test_historical_deleted_secret_file_blocks_upload(self):
        (self.repo / ".env").write_text("fixture", encoding="utf-8")
        self.command("add", ".env")
        self.command("commit", "-m", "old unsafe file")
        self.command("rm", ".env")
        self.command("commit", "-m", "removed file")
        with self.assertRaises(up.Blocked):
            up.audit_history(self.repo, self.command("rev-parse", "HEAD"))

    def test_bootstrap_excludes_runtime_and_local_config(self):
        repo = self.root / "fresh"
        repo.mkdir()
        for name in ["agent.py", "requirements.txt", "项目说明.md", "upgrade.example.yaml"]:
            (repo / name).write_text("# fixture\n", encoding="utf-8")
        (repo / ".gitignore").write_text("/config.yaml\n/workspace/\n", encoding="utf-8")
        (repo / "config.yaml").write_text("local-only", encoding="utf-8")
        (repo / "workspace").mkdir()
        (repo / "workspace/customer.txt").write_text("private fixture", encoding="utf-8")
        cfg = {**self.cfg, "repo": str(repo)}
        result = up.bootstrap(cfg)
        self.assertFalse(result["uploaded"])
        tracked = up.git(repo, "ls-files")
        self.assertNotIn("config.yaml", tracked)
        self.assertNotIn("customer.txt", tracked)
        self.assertIn("upgrade.example.yaml", tracked)
        with self.assertRaises(up.Blocked):
            up.bootstrap(cfg)

    def test_source_scanner_rejects_real_key_shapes_but_allows_pattern_code(self):
        up.check_content('re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----")')
        up.check_content('"sk-invalid-secret-like-value"')
        for text in ["sk-" + "a" * 32, "ghp_" + "b" * 36,
                     "-----BEGIN PRIVATE KEY-----\n" + "A" * 64]:
            with self.assertRaises(up.Blocked):
                up.check_content(text)

    def test_git_credential_manager_reused_without_model_credentials(self):
        response = SimpleNamespace(returncode=0, stdout=b"protocol=https\nhost=github.com\npassword=fixture-credential-47\n")
        with patch.dict(os.environ, GH_TOKEN="", GITHUB_TOKEN="", DEEPSEEK_API_KEY="fixture-model-key"), \
             patch.object(up.subprocess, "run", return_value=response) as called:
            self.assertEqual(up.github_credential(), "fixture-credential-47")
            request = called.call_args
            self.assertEqual(request.kwargs["input"], b"protocol=https\nhost=github.com\n\n")
            self.assertNotIn("DEEPSEEK_API_KEY", request.kwargs["env"])
            self.assertEqual(request.kwargs["env"]["GCM_INTERACTIVE"], "Never")

    def test_environment_credential_precedes_git_login(self):
        with patch.dict(os.environ, GH_TOKEN="fixture-env-key"), patch.object(up.subprocess, "run") as called:
            self.assertEqual(up.github_credential(), "fixture-env-key")
            called.assert_not_called()

    def test_concurrent_remote_branch_never_overwritten(self):
        report, _ = self.run_good()
        calls = []
        original, api = self.mock_network(report, calls)
        def git(repo, *args, network=False, **kwargs):
            if network and args[0] == "ls-remote" and args[-1] != "refs/heads/main":
                return "1" * 40 + "\t" + args[-1]
            return original(repo, *args, network=network, **kwargs)
        with patch.object(up, "git", git), self.assertRaises(up.Blocked):
            up.publish(self.cfg, report["run_id"])
        self.assertFalse(any(c[0] == "push" for c in calls))


if __name__ == "__main__":
    unittest.main()
