"""Real HostCore subprocess checks for MCP framing, calls, and authorization.

All runtime state belongs to temporary directories. No API keys, network calls,
hardware, installs, or client settings are needed or modified.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

from integrations.mcp import stdio_server

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "integrations" / "mcp" / "stdio_server.py"


def request(request_id, method: str, params: dict | None = None) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def initialization(version: str = "2025-11-25") -> list[dict]:
    return [request(1, "initialize", {
        "protocolVersion": version, "capabilities": {},
        "clientInfo": {"name": "offline-test", "version": "1"},
    }), {"jsonrpc": "2.0", "method": "notifications/initialized"}]


class MCPStdioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="mcp-stdio-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.data = self.base / "data"
        self.config = self.base / "config.yaml"
        self.config.write_text(json.dumps({"agent": {"workspace": str(self.base / "workspace"),
                                                     "skill_roots": []}}), encoding="utf-8")
        self.environment = {key: value for key, value in os.environ.items()
                            if not any(part in key.upper() for part in ("API_KEY", "APIKEY", "TOKEN", "PASSWORD", "SECRET"))}
        self.environment.update({"AGENT_CONFIG": str(self.config), "AGENT_PROJECT_ROOTS": "",
                                 "AGENT_WORKSPACE": str(self.base / "workspace"),
                                 "AGENT_PROVIDER": "anthropic", "AGENT_MODEL": "offline-unused-model",
                                 "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"})

    def command(self) -> list[str]:
        return [sys.executable, "-B", str(SCRIPT), "--project", str(self.project),
                "--data-dir", str(self.data)]

    def exchange(self, messages: list[dict | bytes], *, initialize: bool = True,
                 version: str = "2025-11-25", command: list[str] | None = None) -> tuple[list[dict], bytes]:
        wire = initialization(version) + messages if initialize else messages
        payload = b"".join(item if isinstance(item, bytes) else
                           json.dumps(item, ensure_ascii=False).encode("utf-8") + b"\n" for item in wire)
        completed = subprocess.run(command or self.command(), input=payload, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, cwd=str(self.base), env=self.environment,
                                   timeout=45, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", errors="replace"))
        # Every physical stdout line must be exactly one UTF-8 JSON-RPC response.
        self.assertTrue(not completed.stdout or completed.stdout.endswith(b"\n"))
        lines = completed.stdout.decode("utf-8").splitlines()
        responses = [json.loads(line) for line in lines]
        for response in responses:
            self.assertEqual(response["jsonrpc"], "2.0")
            self.assertIn("id", response)
            self.assertEqual(int("result" in response) + int("error" in response), 1)
        if initialize:
            self.assertEqual(responses.pop(0)["result"]["protocolVersion"],
                             version if version in stdio_server.SUPPORTED_VERSIONS else "2025-11-25")
        return responses, completed.stderr

    def call(self, name: str, arguments: dict) -> dict:
        responses, _ = self.exchange([request(2, "tools/call", {"name": name, "arguments": arguments})])
        return responses[0]["result"]

    def test_initialize_lists_all_native_tools_and_calculates(self) -> None:
        responses, _ = self.exchange([
            request(2, "tools/list"),
            request("calc", "tools/call", {"name": "calculator", "arguments": {"expression": "6*7"}}),
            request(4, "tools/call", {"name": "workbench_status"}),
        ])
        descriptors = responses[0]["result"]["tools"]
        names = {tool["name"] for tool in descriptors}
        status = responses[2]["result"]["structuredContent"]
        self.assertGreaterEqual(status["tools_count"], 100)
        self.assertEqual(len(descriptors), status["tools_count"] + 2)
        self.assertEqual(len(names), len(descriptors))
        self.assertTrue({"calculator", "project_read_file", "run_project_command", "search_memory",
                         "propose_memory", "search_skills", "workbench_status"}.issubset(names))
        self.assertFalse(any("approve" in name for name in names))
        for descriptor in descriptors:
            self.assertIsInstance(descriptor["inputSchema"], dict)
            self.assertNotIn("input_schema", descriptor)
        calculator = responses[1]
        self.assertEqual(calculator["id"], "calc")
        self.assertFalse(calculator["result"]["isError"])
        self.assertEqual(calculator["result"]["content"], [{"type": "text", "text": "42"}])
        self.assertEqual(calculator["result"]["structuredContent"]["status"], "completed")
        self.assertEqual(Path(status["project_root"]), self.project)
        self.assertFalse(status["key_configured"])

    def test_read_task_reports_and_reject_invalid_limits(self):
        result = self.call("workbench_reports", {"limit": 5})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["reports"], [])
        responses, _ = self.exchange([request(i + 2, "tools/call", {
            "name": "workbench_reports", "arguments": arguments})
            for i, arguments in enumerate(({"limit": True}, {"limit": 0}, {"limit": 101}, {"extra": 1}))])
        self.assertTrue(all(row["error"]["code"] == -32602 for row in responses))

    def test_every_supported_version_and_unknown_version_negotiation(self) -> None:
        for version in (*stdio_server.SUPPORTED_VERSIONS, "2099-01-01"):
            with self.subTest(version=version):
                responses, _ = self.exchange([
                    request(2, "tools/list"),
                    request(3, "tools/call", {"name": "calculator", "arguments": {"expression": "6*7"}}),
                ], version=version)
                negotiated = version if version in stdio_server.SUPPORTED_VERSIONS else "2025-11-25"
                descriptor = responses[0]["result"]["tools"][0]
                self.assertEqual("annotations" in descriptor, negotiated >= "2025-03-26")
                self.assertEqual("structuredContent" in responses[1]["result"], negotiated >= "2025-06-18")
                self.assertEqual(responses[1]["result"]["content"][0]["text"], "42")

    def test_annotations_do_not_treat_safe_writers_as_read_only(self) -> None:
        responses, _ = self.exchange([request(2, "tools/list")])
        descriptors = {tool["name"]: tool for tool in responses[0]["result"]["tools"]}
        for name in ("calculator", "project_read_file", "search_memory", "workbench_status"):
            self.assertEqual(descriptors[name]["annotations"], {"readOnlyHint": True, "destructiveHint": False})
        for name in ("write_file", "project_write_file", "propose_memory", "run_project_command", "flash_firmware"):
            self.assertEqual(descriptors[name]["annotations"], {"readOnlyHint": False, "destructiveHint": True})

    def test_project_utf8_read_and_root_escape_denied(self) -> None:
        (self.project / "hello.txt").write_text("中文协议\n第二行", encoding="utf-8")
        (self.base / "outside.txt").write_text("outside-project-marker", encoding="utf-8")
        responses, _ = self.exchange([
            request(2, "tools/call", {"name": "project_read_file", "arguments": {"root": "source", "path": "hello.txt"}}),
            request(3, "tools/call", {"name": "project_read_file", "arguments": {"root": "source", "path": "../outside.txt"}}),
            request(4, "tools/call", {"name": "project_read_file", "arguments": {"root": "unbound", "path": "hello.txt"}}),
            request(5, "tools/call", {"name": "project_write_file", "arguments": {"root": "source", "path": "../escaped.txt", "content": "blocked"}}),
        ])
        self.assertEqual(responses[0]["result"]["content"][0]["text"], "中文协议\n第二行")
        for response in responses[1:]:
            self.assertTrue(response["result"]["isError"])
            self.assertFalse(response["result"]["structuredContent"]["success"])
            self.assertNotIn("outside-project-marker", json.dumps(response))
        self.assertFalse((self.base / "escaped.txt").exists())

    def test_guarded_calls_default_deny_and_model_cannot_confirm(self) -> None:
        marker = self.project / "must-not-run.txt"
        arguments = {"root": "source", "argv": [sys.executable, "-c",
                     "from pathlib import Path; Path('must-not-run.txt').write_text('bad')"]}
        responses, _ = self.exchange([
            request(2, "tools/call", {"name": "run_project_command", "arguments": arguments}),
            request(3, "tools/call", {"name": "run_project_command", "arguments": {**arguments, "confirmed": True}}),
            request(4, "tools/call", {"name": "run_project_command", "arguments": arguments,
                                      "_meta": {"approval": True, "approval_mode": "dialog", "bypass": True}}),
            request(5, "tools/call", {"name": "run_project_command", "arguments": arguments, "approval": True}),
        ])
        for response in responses[:3]:
            self.assertTrue(response["result"]["isError"])
        self.assertEqual(responses[0]["result"]["structuredContent"]["error_code"], "AUTHORIZATION_REQUIRED")
        self.assertEqual(responses[2]["result"]["structuredContent"]["status"], "denied")
        self.assertEqual(responses[3]["error"]["code"], -32602)
        self.assertFalse(marker.exists())

    def test_client_identity_is_uninterpreted_and_cannot_authorize(self) -> None:
        hello = initialization()
        hello[0]["params"]["clientInfo"] = {"name": {"uninterpreted": True}, "approved": True,
                                             "approval_mode": "dialog", "project": str(self.base)}
        responses, _ = self.exchange(hello + [request(2, "tools/call", {
            "name": "run_project_command", "arguments": {"root": "source", "argv": ["unused-program"]},
        })], initialize=False)
        self.assertIn("result", responses[0])
        self.assertEqual(responses[1]["result"]["structuredContent"]["status"], "denied")

    def test_unknown_tool_and_tool_failure_are_call_results(self) -> None:
        for name, arguments in (("does_not_exist", {}), ("calculator", {"expression": "1/0"}),
                                ("calculator", {}), ("calculator", {"expression": "1", "bypass": True})):
            with self.subTest(name=name, arguments=arguments):
                result = self.call(name, arguments)
                self.assertTrue(result["isError"])
                self.assertFalse(result["structuredContent"]["success"])
                self.assertTrue(result["structuredContent"]["error_code"])

    def test_bad_json_invalid_utf8_and_nonfinite_numbers_recover(self) -> None:
        responses, _ = self.exchange([b"{bad json\n", b"\xff\n", b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n',
                                      request(8, "ping")])
        self.assertEqual([item["error"]["code"] for item in responses[:-1]], [-32700] * 3)
        self.assertTrue(all(item["id"] is None for item in responses[:-1]))
        self.assertEqual(responses[-1], {"jsonrpc": "2.0", "id": 8, "result": {}})

    def test_invalid_request_shapes_and_ids(self) -> None:
        malformed = [b"[]\n", b"null\n", b"42\n", b'"text"\n',
                     {"jsonrpc": "1.0", "id": 9, "method": "ping"},
                     {"jsonrpc": "2.0", "id": 10},
                     {"jsonrpc": "2.0", "id": 11, "method": 3},
                     {"jsonrpc": "2.0", "id": 12, "method": "ping", "result": {}},
                     *[request(value, "ping") for value in (None, True, 1.5, [], {})]]
        responses, _ = self.exchange(malformed)
        self.assertEqual(len(responses), len(malformed))
        self.assertTrue(all(item["error"]["code"] == -32600 for item in responses))
        self.assertTrue(all(item["id"] is None for item in responses[-5:]))

    def test_invalid_params_unknown_methods_and_hidden_host_routes(self) -> None:
        messages = [request(2, "ping", []), request(3, "tools/call", {"name": "calculator", "arguments": []}),
                    request(4, "tools/call", {"name": 4}), request(5, "tools/call", {"name": "calculator", "arguments": None}),
                    request(6, "tools/list", {"cursor": "unknown"}),
                    request(7, "tools/call", {"name": "workbench_status", "arguments": {"api_key": "fake"}})]
        messages.extend(request(index, method, {"action": "approve"}) for index, method in
                        enumerate(("unknown", "memory", "run", "call", "sessions", "skills"), 20))
        responses, _ = self.exchange(messages)
        self.assertEqual([item["error"]["code"] for item in responses], [-32602] * 6 + [-32601] * 6)

    def test_initialization_lifecycle_and_notifications_are_silent(self) -> None:
        responses, _ = self.exchange([
            request(0, "ping"), request(2, "tools/list"),
            initialization()[0], request(3, "tools/list"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 999}},
            {"jsonrpc": "2.0", "method": "unknown/notification"},
            {"jsonrpc": "2.0", "method": "ping", "params": []},
            request(4, "ping"), request(5, "initialize", initialization()[0]["params"]),
        ], initialize=False)
        self.assertEqual(len(responses), 6)
        self.assertEqual(responses[0]["result"], {})
        self.assertEqual(responses[1]["error"]["code"], -32002)
        self.assertIn("result", responses[2])
        self.assertEqual(responses[3]["error"]["code"], -32002)
        self.assertEqual(responses[4]["result"], {})
        self.assertEqual(responses[5]["error"]["code"], -32600)

    def test_initialize_requires_version_capabilities_and_client_info(self) -> None:
        valid = initialization()[0]["params"]
        messages = [request(index, "initialize", {key: value for key, value in valid.items() if key != missing})
                    for index, missing in enumerate(valid, 10)]
        responses, _ = self.exchange(messages + initialization(), initialize=False)
        self.assertEqual([item["error"]["code"] for item in responses[:-1]], [-32602] * 3)
        self.assertEqual(responses[-1]["result"]["protocolVersion"], "2025-11-25")

    def test_eight_mebibyte_limit_drains_and_recovers(self) -> None:
        responses, _ = self.exchange([b" " * (stdio_server.MAX_MESSAGE_BYTES + 100) + b"\n", request(9, "ping")])
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertIn("8 MiB", responses[0]["error"]["message"])
        self.assertEqual(responses[1]["result"], {})
        # Exact-limit CRLF lines are accepted, including a string request id of 0 length.
        encoded = json.dumps(request("", "ping")).encode("utf-8")
        responses, _ = self.exchange([encoded + b" " * (stdio_server.MAX_MESSAGE_BYTES - len(encoded)) + b"\r\n"])
        self.assertEqual(responses[0], {"jsonrpc": "2.0", "id": "", "result": {}})

    def test_tool_memory_can_propose_and_search_but_not_approve(self) -> None:
        content = "offline-mcp-memory-candidate"
        responses, _ = self.exchange([
            request(2, "tools/call", {"name": "propose_memory", "arguments": {"content": content}}),
            request(3, "tools/call", {"name": "search_memory", "arguments": {"query": content}}),
            request(4, "memory", {"action": "approve", "id": "anything"}),
        ])
        proposal = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertFalse(proposal["approved"])
        self.assertFalse(responses[1]["result"]["isError"])
        self.assertNotIn(content, responses[1]["result"]["content"][0]["text"])
        self.assertEqual(responses[2]["error"]["code"], -32601)

    def test_environment_key_values_are_not_returned(self) -> None:
        secret = "offline-mcp-redaction-test-value"
        self.environment["ANTHROPIC_API_KEY"] = secret
        (self.project / "key.txt").write_text(secret, encoding="utf-8")
        responses, stderr = self.exchange([
            request(2, "tools/call", {"name": "workbench_status"}),
            request(3, "tools/call", {"name": "project_read_file", "arguments": {"root": "source", "path": "key.txt"}}),
        ])
        self.assertNotIn(secret, json.dumps(responses, ensure_ascii=False))
        self.assertNotIn(secret.encode(), stderr)
        self.assertTrue(responses[0]["result"]["structuredContent"]["key_configured"])
        self.assertEqual(responses[0]["result"]["structuredContent"]["key_env"], "ANTHROPIC_API_KEY")
        self.assertIn("REDACTED", responses[1]["result"]["content"][0]["text"])

    def test_imported_prints_go_to_stderr_and_tool_exceptions_are_results(self) -> None:
        # Instrument the real HostCore, retaining its constructor and tool registry.
        bootstrap = "\n".join([
            "import sys, runpy", f"sys.path.insert(0, {str(ROOT)!r})", "import ide_service",
            "original = ide_service.HostCore", "class NoisyCore(original):",
            "    def __init__(self, *args, **kwargs):", "        print('imported-print-marker')",
            "        super().__init__(*args, **kwargs)",
            "    def dispatch(self, method, params=None):",
            "        if method == 'call': raise RuntimeError('private exception text')",
            "        return super().dispatch(method, params)",
            "ide_service.HostCore = NoisyCore", f"sys.argv = {self.command()[2:]!r}",
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')",
        ])
        responses, stderr = self.exchange([request(2, "tools/call", {"name": "calculator", "arguments": {"expression": "6*7"}})],
                                          command=[sys.executable, "-B", "-c", bootstrap])
        self.assertIn(b"imported-print-marker", stderr)
        self.assertNotIn(b"private exception text", stderr)
        self.assertTrue(responses[0]["result"]["isError"])
        self.assertEqual(responses[0]["result"]["structuredContent"]["error_code"], "MCP_TOOL_EXCEPTION")

    def test_dialog_mode_uses_only_the_native_callback(self) -> None:
        bootstrap = "\n".join([
            "import sys, runpy", f"sys.path.insert(0, {str(ROOT)!r})", "import ide_service",
            "def native(operation):", "    print('native-approval-marker', file=sys.stderr)",
            "    return False", "ide_service.native_approval = native",
            f"sys.argv = {(self.command()[2:] + ['--approval-mode', 'dialog'])!r}",
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')",
        ])
        responses, stderr = self.exchange([request(2, "tools/call", {
            "name": "run_project_command", "arguments": {"root": "source", "argv": ["unused-program"]},
        })], command=[sys.executable, "-B", "-c", bootstrap])
        self.assertIn(b"native-approval-marker", stderr)
        self.assertTrue(responses[0]["result"]["isError"])
        self.assertEqual(responses[0]["result"]["structuredContent"]["status"], "denied")

    def test_responses_flush_before_input_is_closed(self) -> None:
        process = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, cwd=str(self.base), env=self.environment)
        received: queue.Queue = queue.Queue()
        reader = threading.Thread(target=lambda: received.put(process.stdout.readline()), daemon=True)
        reader.start()
        try:
            process.stdin.write(json.dumps(initialization()[0]).encode() + b"\n")
            process.stdin.flush()
            response = json.loads(received.get(timeout=30).decode("utf-8"))
            self.assertEqual(response["id"], 1)
            self.assertIn("result", response)
            self.assertIsNone(process.poll())
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)
            reader.join(timeout=1)

    def test_project_is_required_and_cli_diagnostics_use_stderr(self) -> None:
        for arguments in ([], ["--project", str(self.base / "missing")],
                          ["--project", str(self.project), "--approval-mode", "bypass"]):
            completed = subprocess.run([sys.executable, "-B", str(SCRIPT), *arguments], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, cwd=str(self.base), env=self.environment,
                                       timeout=10, check=False)
            self.assertEqual(completed.returncode, 2)
            self.assertEqual(completed.stdout, b"")
            self.assertIn(b"error", completed.stderr)

    def test_templates_are_parseable_and_keep_project_placeholder(self) -> None:
        qoder = json.loads((SCRIPT.parent / "qoder.example.json").read_text(encoding="utf-8"))["mcpServers"]["embedded_agent"]
        codex = tomllib.loads((SCRIPT.parent / "codex.example.toml").read_text(encoding="utf-8"))["mcp_servers"]["embedded_agent"]
        for template in (qoder, codex):
            self.assertEqual(template["command"], "/path/to/python")
            self.assertEqual(template["args"], ["/path/to/core/integrations/mcp/stdio_server.py", "--project", "/path/project"])
            self.assertNotIn("env", template)


if __name__ == "__main__":
    unittest.main()
