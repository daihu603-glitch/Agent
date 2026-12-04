"""Offline development-tool regressions, including real processes in temporary projects."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tools
import tools_development as dev
from execution_policy import SAFE_TOOLS, authorization_scope


class DevelopmentToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="development-", dir=tools.WORKSPACE)
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve()
        self.project = self.parent / "project"
        self.project.mkdir()
        roots = patch.dict(tools._PROJECT_ROOTS, {"dev-test": self.project}, clear=True)
        roots.start()
        self.addCleanup(roots.stop)
        self.root = "dev-test"
        self.calls = []
        scope = authorization_scope(lambda operation: self.calls.append(operation) or True)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)

    def write(self, path, content):
        target = self.project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def call(self, name, **arguments):
        return tools.execute_tool(name, {"root": self.root, **arguments})

    def command(self, *arguments, **kwargs):
        # Use the current interpreter for reproducible real-process tests, never PATH installs.
        original = dev._which
        with patch.object(dev, "_which", side_effect=lambda name, env: sys.executable if name == "python" else original(name, env)):
            return self.call("run_project_command", argv=["python", *arguments], **kwargs)

    def link(self, destination, target, directory=False):
        try:
            destination.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            self.skipTest(f"OS does not permit temporary symlinks: {error}")

    def test_registration_and_no_model_confirmation_field(self):
        schemas = {item["name"]: item for item in tools.schemas()}
        for name in ("inspect_dev_project", "project_search", "run_project_command"):
            with self.subTest(name=name):
                self.assertIn(name, schemas)
                self.assertNotIn("confirmed", schemas[name]["input_schema"]["properties"])
                if name == "run_project_command":
                    self.assertNotIn(name, SAFE_TOOLS)
                else:
                    self.assertIn(name, SAFE_TOOLS)

    def test_unapproved_execution_and_direct_call_are_denied(self):
        with authorization_scope(None), patch.object(dev.subprocess, "Popen") as process:
            result = self.call("run_project_command", argv=["python", "--version"])
            direct = dev.run_project_command(self.root, ["python", "--version"])
        self.assertEqual(result.error_code, "AUTHORIZATION_REQUIRED")
        self.assertEqual(direct.outcome.status, "denied")
        process.assert_not_called()

    def test_model_confirmed_cannot_bypass_host(self):
        with authorization_scope(None), patch.object(dev.subprocess, "Popen") as process:
            result = self.call("run_project_command", argv=["python", "--version"], confirmed=True)
        self.assertFalse(result.success)
        process.assert_not_called()

    def test_authorization_is_per_call_and_requires_boolean_true(self):
        reviewed = []
        def approve(operation):
            reviewed.append(operation)
            return len(reviewed) == 1
        with authorization_scope(approve):
            first = self.command("-c", "print('first')")
            second = self.command("-c", "print('second')")
        self.assertTrue(first.success, first.content)
        self.assertEqual(second.status, "denied")
        self.assertEqual(len(reviewed), 2)
        self.assertEqual(reviewed[0]["arguments"]["argv"], ["python", "-c", "print('first')"])
        with authorization_scope(lambda operation: "true"):
            self.assertEqual(self.command("--version").status, "denied")

    def test_allowlist_still_rejects_host_approved_command(self):
        with patch.object(dev.subprocess, "Popen") as process:
            result = tools.execute_tool("run_project_command", {"root": self.root, "argv": ["python", "--version"]}, allowed_tools={"calculator"})
        self.assertEqual(result.error_code, "ALLOWLIST_DENIED")
        process.assert_not_called()

    def test_real_python_unittest_pass(self):
        self.write("test_math.py", "import unittest\nclass MathTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(2 + 3, 5)\n")
        result = self.command("-B", "-m", "unittest", "discover", "-v")
        data = json.loads(result.content)
        self.assertTrue(result.success, result.content)
        self.assertEqual(data["exit_code"], 0)
        self.assertIn("Ran 1 test", data["output"])
        self.assertGreater(data["duration_seconds"], 0)
        self.assertEqual(data["command"][1:], ["-B", "-m", "unittest", "discover", "-v"])

    def test_real_python_compile_and_syntax_failure(self):
        self.write("good.py", "answer = 42\n")
        self.write("bad.py", "def invalid(\n")
        good = self.command("-m", "py_compile", "good.py")
        bad = self.command("-m", "py_compile", "bad.py")
        self.assertTrue(good.success, good.content)
        self.assertTrue((self.project / "__pycache__").is_dir())
        self.assertFalse(bad.success)
        self.assertNotEqual(json.loads(bad.content)["exit_code"], 0)
        self.assertIn("SyntaxError", json.loads(bad.content)["output"])

    def test_real_python_unittest_failure(self):
        self.write("test_failure.py", "import unittest\nclass Failure(unittest.TestCase):\n    def test_bad(self):\n        self.assertEqual(1, 2)\n")
        result = self.command("-B", "-m", "unittest", "test_failure")
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "COMMAND_FAILED")
        self.assertEqual(json.loads(result.content)["exit_code"], 1)
        self.assertIn("FAILED", json.loads(result.content)["output"])

    def test_real_exit_code_overrides_success_or_failure_words(self):
        failed = self.command("-c", "import sys; print('success'); sys.exit(7)")
        passed = self.command("-c", "print('ERROR FAILED is only fixture text')")
        self.assertFalse(failed.success)
        self.assertEqual(json.loads(failed.content)["exit_code"], 7)
        self.assertTrue(passed.success, passed.content)

    def test_real_subdirectory_cwd(self):
        (self.project / "nested").mkdir()
        result = self.command("-c", "import os; print(os.getcwd())", subdir="nested")
        self.assertTrue(result.success, result.content)
        self.assertEqual(json.loads(result.content)["cwd"], "nested")
        self.assertIn(str(self.project / "nested"), json.loads(result.content)["output"])

    def test_real_timeout_is_failed_and_bounded(self):
        result = self.command("-c", "import time; print('started', flush=True); time.sleep(30)", timeout=5)
        data = json.loads(result.content)
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "COMMAND_TIMEOUT")
        self.assertTrue(data["timed_out"])
        self.assertIsNotNone(data["exit_code"])
        self.assertIn("started", data["output"])
        self.assertLess(data["duration_seconds"], 12)

    def test_timeout_cleans_child_after_parent_exits(self):
        import threading
        stop = self.project / "stop"
        heartbeat = self.project / "heartbeat"
        self.write("child.py", "import time\nfrom pathlib import Path\nend=time.monotonic()+12\nwhile time.monotonic()<end and not Path('stop').exists():\n    Path('heartbeat').write_text(str(time.monotonic()), encoding='ascii')\n    time.sleep(.05)\n")
        self.write("parent.py", "import subprocess,sys,time\nfrom pathlib import Path\nsubprocess.Popen([sys.executable, '-B', 'child.py'])\nend=time.monotonic()+3\nwhile not Path('heartbeat').exists() and time.monotonic()<end:\n    time.sleep(.01)\nprint('child-started', flush=True)\n")
        try:
            result = self.command("-B", "parent.py", timeout=5)
            data = json.loads(result.content)
            self.assertEqual(result.error_code, "COMMAND_TIMEOUT")
            self.assertIn("child-started", data["output"])
            first = heartbeat.read_text(encoding="ascii")
            threading.Event().wait(.3)
            self.assertEqual(heartbeat.read_text(encoding="ascii"), first)
            self.assertFalse(any(t.name == "dev-command-output" for t in threading.enumerate()))
        finally:
            stop.write_text("stop", encoding="ascii")
            for thread in threading.enumerate():
                if thread.name == "dev-command-output":
                    thread.join(timeout=2)

    @unittest.skipUnless(os.name == "nt", "Windows native output encoding")
    def test_native_chinese_output_decodes_without_losing_paths(self):
        import ctypes
        # Exercise Chinese OEM output even on English Windows runners (CP437
        # cannot encode Chinese at all); retain the real subprocess/decoder.
        codepage = 936
        expected = str(self.project / "中文目录")
        with patch.object(ctypes.windll.kernel32, "GetOEMCP", return_value=codepage):
            result = self.command("-c", f"import os; os.write(1, {expected!r}.encode('cp{codepage}'))")
        self.assertTrue(result.success, result.content)
        self.assertEqual(json.loads(result.content)["output"], expected)

    def test_output_thread_start_failure_cleans_process_job_and_pipe(self):
        real_popen = dev.subprocess.Popen
        real_job = dev._WindowsJob
        processes, jobs = [], []
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def job_factory():
            job = real_job()
            jobs.append(job)
            return job
        for error in (RuntimeError("cannot start output thread"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                try:
                    with patch.object(dev.subprocess, "Popen", side_effect=spawn), \
                            patch.object(dev, "_WindowsJob", side_effect=job_factory), \
                            patch.object(dev.threading.Thread, "start", side_effect=error):
                        if isinstance(error, KeyboardInterrupt):
                            with self.assertRaises(KeyboardInterrupt):
                                self.command("-c", "import time; time.sleep(15)", timeout=5)
                        else:
                            self.assertFalse(self.command("-c", "import time; time.sleep(15)", timeout=5).success)
                    self.assertIsNotNone(processes[-1].poll())
                    self.assertTrue(processes[-1].stdout.closed)
                    if dev._WINDOWS:
                        self.assertIsNone(jobs[-1].handle)
                finally:
                    for process in processes:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)
                        process.stdout.close()
                    for job in jobs:
                        job.close()

    def test_explicit_command_output_encoding(self):
        expected = "构建完成：中文路径"
        result = self.command("-c", f"import os; os.write(1, {expected!r}.encode('gb18030'))", output_encoding="gb18030")
        self.assertTrue(result.success, result.content)
        data = json.loads(result.content)
        self.assertEqual(data["output"], expected)
        self.assertEqual(data["output_encoding"], "gb18030")

    def test_invalid_output_encodings_never_start(self):
        with patch.object(dev.subprocess, "Popen") as process:
            for encoding in ("", 936, "unknown-codec", "hex", "base64_codec"):
                with self.subTest(encoding=encoding):
                    result = self.call("run_project_command", argv=["python", "--version"], output_encoding=encoding)
                    self.assertEqual(result.error_code, "COMMAND_REJECTED")
        process.assert_not_called()

    def test_no_credential_or_runtime_hook_in_child_environment(self):
        names = ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPCUA_USERNAME", "OPCUA_PASSWORD",
                 "CUSTOM_MODEL_CREDENTIAL", "PYTHONPATH", "NODE_OPTIONS", "JAVA_TOOL_OPTIONS",
                 "NPM_TOKEN", "HTTP_PROXY", "HOME"]
        with patch.dict(os.environ, {name: "offline-fake-credential" for name in names}):
            script = "import os,json; print(json.dumps([name not in os.environ for name in " + repr(names) + "]))"
            result = self.command("-c", script)
        self.assertTrue(result.success, result.content)
        self.assertEqual(json.loads(json.loads(result.content)["output"]), [True] * len(names))
        self.assertNotIn("offline-fake-credential", result.content)

    def test_real_output_and_command_redact_known_secret(self):
        secret = 'offline-model-"key\\value-12345'
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": secret}):
            result = self.command("-c", "print(" + repr(secret) + ")")
        self.assertTrue(result.success, result.content)
        self.assertNotIn(secret, result.content)
        self.assertNotIn(secret, json.loads(result.content)["output"])
        self.assertIn("REDACTED", result.content)

    def test_real_output_limit_drops_partial_secret_line(self):
        result = self.command("-c", "print('safe'); print('password=' + 'x' * 50000)")
        data = json.loads(result.content)
        self.assertTrue(result.success, result.content)
        self.assertTrue(data["output_truncated"])
        self.assertLessEqual(len(data["output"]), dev.OUTPUT_BYTES)
        self.assertEqual(data["output"], "safe")
        self.assertNotIn("x" * 20, data["output"])

    def test_invalid_programs_and_arguments_never_start(self):
        invalid = [[], "python --version", ["cmd", "/c", "dir"], ["powershell", "-Command", "dir"],
                   ["sh", "-c", "pwd"], [sys.executable, "--version"], ["python.exe", "--version"],
                   ["./python", "--version"], ["python", 1], ["python", "bad\0argument"],
                   ["python", "bad\nargument"], ["python", "x" * 8193]]
        with patch.object(dev.subprocess, "Popen") as process:
            for argv in invalid:
                with self.subTest(argv=str(argv)[:60]):
                    self.assertFalse(self.call("run_project_command", argv=argv).success)
        process.assert_not_called()

    def test_invalid_timeouts_never_start(self):
        with patch.object(dev.subprocess, "Popen") as process:
            for timeout in (4, 301, True, 5.5, "120"):
                with self.subTest(timeout=timeout):
                    self.assertFalse(self.call("run_project_command", argv=["python", "--version"], timeout=timeout).success)
        process.assert_not_called()

    def test_unregistered_roots_and_path_escapes_never_start(self):
        with patch.object(dev.subprocess, "Popen") as process:
            for subdir in ("..", "../project-other", str(self.parent)):
                result = self.call("run_project_command", argv=["python", "--version"], subdir=subdir)
                self.assertFalse(result.success, subdir)
            result = tools.execute_tool("run_project_command", {"root": "not-registered", "argv": ["python", "--version"]})
            self.assertFalse(result.success)
        process.assert_not_called()

    def test_inspect_scripts_stacks_toolchains_and_missing_node_packages(self):
        self.write("package.json", json.dumps({"scripts": {"test": "node --test", "build": "vite build"}, "dependencies": {"missing-module": "1", "installed-module": "2"}}))
        (self.project / "node_modules/installed-module").mkdir(parents=True)
        self.write("pyproject.toml", '[project]\nname="demo"\ndependencies=["missing-python-package>=1"]\n[project.scripts]\ndemo="app:main"\n')
        self.write("requirements.txt", "requests>=2\n")
        self.write("go.mod", "module example.invalid/demo\ngo 1.22\n")
        self.write("pom.xml", "<project/>")
        self.write("build.gradle.kts", "plugins {}")
        self.write("Cargo.toml", '[package]\nname="demo"\n')
        with patch.object(dev, "_which", return_value=None), patch.object(dev.subprocess, "Popen") as process:
            result = self.call("inspect_dev_project")
        process.assert_not_called()
        self.assertTrue(result.success, result.content)
        data = json.loads(result.content)
        self.assertEqual(data["scripts"]["package.json"]["test"], "node --test")
        self.assertEqual(data["scripts"]["pyproject.toml"]["demo"], "app:main")
        self.assertEqual(set(data["stacks"]), {"Python", "Node.js", "Go", "Java/Maven", "Java/Gradle", "Rust"})
        self.assertIn({"kind": "node_package", "name": "missing-module"}, data["missing_dependencies"])
        self.assertNotIn({"kind": "node_package", "name": "installed-module"}, data["missing_dependencies"])
        self.assertIn("not verified", data["dependency_checks"]["python_packages"])
        self.assertEqual(set(data["toolchain"]), set(dev.PROGRAMS))

    def test_inspect_local_python_dependency_metadata_without_imports(self):
        self.write("requirements.txt", "present-package>=1\nmissing-package>=1\n")
        (self.project / ".venv/Lib/site-packages/present_package-1.0.dist-info").mkdir(parents=True)
        self.write(".venv/Lib/site-packages/present_package.py", "raise RuntimeError('must not import')\n")
        with patch.object(dev.subprocess, "Popen") as process:
            result = self.call("inspect_dev_project")
        process.assert_not_called()
        self.assertTrue(result.success, result.content)
        data = json.loads(result.content)
        self.assertIn({"kind": "python_package", "name": "missing-package"}, data["missing_dependencies"])
        self.assertNotIn({"kind": "python_package", "name": "present-package"}, data["missing_dependencies"])
        self.assertIn("unverified", data["dependency_checks"]["python_packages"])

    def test_inspect_redacts_manifest_secrets_and_scripts(self):
        self.write("package.json", json.dumps({"scripts": {"build": "node app.js --token=manifest-only-token"}, "password": "manifest-password", "url": "https://user:credential@example.invalid"}))
        self.write("pyproject.toml", '[project]\nname="demo"\n[tool.fixture]\napi_key="toml-only-key"\n')
        result = self.call("inspect_dev_project")
        self.assertTrue(result.success, result.content)
        for secret in ("manifest-only-token", "manifest-password", "credential", "toml-only-key"):
            self.assertNotIn(secret, result.content)
        json.loads(result.content)

    def test_inspect_oversized_and_malformed_manifests_are_reported(self):
        self.write("package.json", "x" * (dev.MANIFEST_MAX_BYTES + 1))
        self.write("pyproject.toml", "not valid toml")
        result = self.call("inspect_dev_project")
        self.assertTrue(result.success, result.content)
        data = json.loads(result.content)
        self.assertEqual(len(data["warnings"]), 2)
        self.assertLess(len(result.content), 12000)

    def test_inspect_script_count_and_preview_are_bounded(self):
        self.write("package.json", json.dumps({"scripts": {f"script{i}": "x" * 600 for i in range(70)}}))
        data = json.loads(self.call("inspect_dev_project").content)
        self.assertEqual(len(data["scripts"]["package.json"]), 40)
        self.assertTrue(data["manifests"][0]["scripts_truncated"])
        self.assertLessEqual(len(data["manifests"][0]["preview"]), 2000)

    def test_search_literal_query_with_line_numbers(self):
        query = "a.* & | % literal"
        self.write("src/app.py", "first\n" + query + "\nlast\n" + query + "\n")
        with patch.object(dev.subprocess, "Popen") as process:
            result = self.call("project_search", query=query)
        process.assert_not_called()
        self.assertTrue(result.success, result.content)
        data = json.loads(result.content)
        self.assertEqual([m["line"] for m in data["matches"]], [2, 4])
        self.assertEqual({m["path"] for m in data["matches"]}, {"src/app.py"})

    def test_search_filters_artifacts_credentials_binary_and_oversized(self):
        for directory in (".git", "node_modules", ".venv", "build", "dist", "target", ".ssh", ".aws", "secrets"):
            self.write(directory + "/hidden.txt", "needle")
        for name in (".env", ".env.local", ".npmrc", "id_rsa", "client.key", "secrets.json", "credentials.json", "config.yaml"):
            self.write(name, "needle")
        (self.project / "binary.bin").write_bytes(b"needle\0")
        self.write("large.txt", "needle" + "x" * dev.SEARCH_FILE_BYTES)
        self.write("src/readable.py", "needle\n")
        result = self.call("project_search", query="needle")
        self.assertTrue(result.success, result.content)
        self.assertEqual([m["path"] for m in json.loads(result.content)["matches"]], ["src/readable.py"])

    def test_search_redacts_sensitive_line_values(self):
        self.write("app.py", "password = 'file-only-password' # needle\n")
        result = self.call("project_search", query="needle")
        self.assertEqual(json.loads(result.content)["matches"][0]["line"], 1)
        self.assertNotIn("file-only-password", result.content)

    def test_search_result_limit(self):
        self.write("lines.txt", "needle\n" * 100)
        data = json.loads(self.call("project_search", query="needle", limit=3).content)
        self.assertEqual(len(data["matches"]), 3)
        self.assertTrue(data["truncated"])

    def test_search_size_and_entry_budgets(self):
        for number in range(8):
            self.write(f"file{number}.txt", "no match\n" * 10)
        with patch.object(dev, "SEARCH_TOTAL_BYTES", 160):
            data = json.loads(self.call("project_search", query="needle").content)
            self.assertLessEqual(data["bytes"], 160)
            self.assertTrue(data["truncated"])
        with patch.object(dev, "SEARCH_MAX_ENTRIES", 3):
            data = json.loads(self.call("project_search", query="needle").content)
            self.assertLessEqual(data["entries"], 3)
            self.assertTrue(data["truncated"])

    def test_search_invalid_query_limit_and_subdir(self):
        invalid = [{"query": ""}, {"query": "x\ny"}, {"query": "x" * 513}, {"query": 1},
                   {"query": "x", "limit": 0}, {"query": "x", "limit": 201},
                   {"query": "x", "limit": True}, {"query": "x", "subdir": ".."}]
        for arguments in invalid:
            with self.subTest(arguments=str(arguments)[:80]):
                self.assertFalse(self.call("project_search", **arguments).success)

    def test_symlink_search_and_inspect_escape(self):
        outside = self.parent / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("needle", encoding="utf-8")
        (outside / "package.json").write_text('{"password":"outside-secret"}', encoding="utf-8")
        self.link(self.project / "linked", outside, directory=True)
        self.link(self.project / "linked.txt", outside / "secret.txt")
        self.link(self.project / "package.json", outside / "package.json")
        search = self.call("project_search", query="needle")
        inspect = self.call("inspect_dev_project")
        self.assertTrue(search.success, search.content)
        self.assertEqual(json.loads(search.content)["matches"], [])
        self.assertNotIn("outside-secret", inspect.content)
        with patch.object(dev.subprocess, "Popen") as process:
            self.assertFalse(self.call("run_project_command", argv=["python", "--version"], subdir="linked").success)
        process.assert_not_called()

    def test_windows_batch_rejects_all_cmd_metacharacters(self):
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value="C:/Program Files/nodejs/npm.cmd"):
            for character in ('&', '|', '%', '^', '!', '>', '<', '"', '(', ')', '\x1a'):
                with self.subTest(character=repr(character)), patch.object(dev.subprocess, "Popen") as process:
                    result = self.call("run_project_command", argv=["npm", "run", "test", "--", "x" + character + "y"])
                    self.assertFalse(result.success)
                    process.assert_not_called()

    def test_windows_batch_accepts_spaces_without_shell(self):
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value="C:/Program Files/nodejs/npm.cmd"):
            command = dev._command(["npm", "run", "test", "--", "a b", "--name=demo"], self.project, self.project, {})
        self.assertEqual(command, ["C:/Program Files/nodejs/npm.cmd", "run", "test", "--", "a b", "--name=demo"])

    def test_windows_go_exe_keeps_metacharacters_literal(self):
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value="C:/Go/bin/go.exe"):
            command = dev._command(["go", "test", "./...", "-run", "A|B&100%"], self.project, self.project, {})
        self.assertEqual(command[-1], "A|B&100%")

    def test_windows_wrapper_path_metacharacters_rejected(self):
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value="C:/unsafe&path/npm.cmd"):
            with self.assertRaisesRegex(ValueError, "metacharacters"):
                dev._command(["npm", "test"], self.project, self.project, {})

    def test_windows_project_wrappers_are_local_and_offline(self):
        for name, filename, flag in (("mvn", "mvnw.cmd", "-o"), ("gradle", "gradlew.bat", "--offline")):
            self.write(filename, "@exit /b 0\n")
            with self.subTest(name=name), patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value=None):
                command = dev._command([name, "test"], self.project, self.project, {})
                self.assertEqual(command, [str(self.project / filename), flag, "test"])

    def test_project_wrapper_symlink_escape_rejected(self):
        outside = self.parent / "outside.cmd"
        outside.write_text("@exit /b 0", encoding="utf-8")
        self.link(self.project / "mvnw.cmd", outside)
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value=None):
            with self.assertRaises(ValueError):
                dev._command(["mvn", "test"], self.project, self.project, {})

    def test_which_ignores_current_directory_and_batch_python(self):
        executable = self.parent / "bin/python.exe"
        executable.parent.mkdir()
        executable.write_bytes(b"fixture")
        env = {"PATH": os.pathsep.join(("", ".", str(executable.parent)))}
        visited = []
        def which(candidate):
            visited.append(candidate)
            return candidate if Path(candidate) == executable else None
        with patch.object(dev, "_WINDOWS", True), patch.object(dev.shutil, "which", side_effect=which):
            found = dev._which("python", env)
        self.assertEqual(found, str(executable))
        self.assertEqual(visited, [str(executable)])

    def test_private_start_directory_cannot_bypass_search_filter(self):
        for directory in ("node_modules", ".venv", ".aws", "secrets", "build"):
            self.write(directory + "/file.txt", "needle")
            for name, arguments in (("project_search", {"query": "needle"}), ("inspect_dev_project", {})):
                with self.subTest(directory=directory, name=name):
                    self.assertFalse(self.call(name, subdir=directory, **arguments).success)

    def test_command_redacts_separate_credential_arguments(self):
        result = self.command("-c", "print('ok')", "--token", "fixture-only-token")
        self.assertTrue(result.success, result.content)
        self.assertNotIn("fixture-only-token", result.content)
        self.assertEqual(json.loads(result.content)["command"][-1], "***REDACTED***")

    def test_mocked_link_and_reparse_points_are_skipped(self):
        self.write("package.json", '{"scripts":{"test":"node --test"}}')
        self.write("source.py", "needle")
        with patch.object(dev, "_linked", return_value=True):
            self.assertEqual(json.loads(self.call("project_search", query="needle").content)["matches"], [])
            self.assertEqual(json.loads(self.call("inspect_dev_project").content)["manifests"], [])
        with patch.object(Path, "lstat", return_value=type("Info", (), {"st_mode": 0o100644, "st_file_attributes": 0x400})()):
            self.assertTrue(dev._linked(self.project / "source.py"))

    def test_mocked_wrapper_resolution_escape_is_rejected(self):
        wrapper = self.write("mvnw.cmd", "@exit /b 0")
        original = Path.resolve
        def resolve(path, *args, **kwargs):
            return self.parent / "outside.cmd" if path == wrapper else original(path, *args, **kwargs)
        with patch.object(dev, "_WINDOWS", True), patch.object(dev, "_which", return_value=None), patch.object(dev, "_linked", return_value=False), patch.object(Path, "resolve", resolve):
            with self.assertRaisesRegex(ValueError, "escapes"):
                dev._command(["mvn", "test"], self.project, self.project, {})

    def test_missing_executable_has_structured_failed_result(self):
        with patch.object(dev, "_which", return_value=None):
            result = self.call("run_project_command", argv=["node", "--version"])
        self.assertFalse(result.success)
        self.assertIsNone(json.loads(result.content)["exit_code"])
        self.assertEqual(json.loads(result.content)["command"], ["node", "--version"])

    def test_real_node_local_test_without_packages(self):
        if not dev._which("node", dev._tool_environment()):
            self.skipTest("Node is not installed")
        self.write("test_example.cjs", "const test = require('node:test'); const assert = require('node:assert/strict'); test('sum', () => assert.equal(2 + 3, 5));\n")
        result = self.call("run_project_command", argv=["node", "--test", "test_example.cjs"])
        self.assertTrue(result.success, result.content)
        self.assertEqual(json.loads(result.content)["exit_code"], 0)

    def test_real_npm_local_script_with_space_argument(self):
        if not dev._which("npm", dev._tool_environment()):
            self.skipTest("npm is not installed")
        self.write("package.json", json.dumps({"scripts": {"test": "node check.cjs"}}))
        self.write("check.cjs", "require('node:assert/strict').equal(process.argv[2], 'a b'); console.log('local-script-ok');\n")
        result = self.call("run_project_command", argv=["npm", "run", "test", "--", "a b"])
        self.assertTrue(result.success, result.content)
        self.assertIn("local-script-ok", json.loads(result.content)["output"])

    @unittest.skipUnless(os.name == "nt", "Windows batch execution")
    def test_real_windows_project_wrapper_with_spaces(self):
        (self.project / "space directory").mkdir()
        self.write("space directory/mvnw.cmd", "@echo off\r\n@echo local-wrapper-ok %*\r\n@exit /b 0\r\n")
        with patch.object(dev, "_which", return_value=None):
            result = self.call("run_project_command", argv=["mvn", "test", "a b"], subdir="space directory")
        self.assertTrue(result.success, result.content)
        self.assertIn('local-wrapper-ok -o test "a b"', json.loads(result.content)["output"])

    def test_real_popen_receives_list_shell_false_and_clean_env(self):
        original = dev.subprocess.Popen
        with patch.object(dev.subprocess, "Popen", wraps=original) as process:
            result = self.command("-c", "print('safe')")
        self.assertTrue(result.success, result.content)
        self.assertIsInstance(process.call_args.args[0], list)
        self.assertIs(process.call_args.kwargs["shell"], False)
        self.assertEqual(process.call_args.kwargs["cwd"], str(self.project))
        self.assertNotIn("DEEPSEEK_API_KEY", process.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
