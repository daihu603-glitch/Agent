"""Authorization and structured status regressions. No real device or API calls."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import agent
import tools
import tools_build
import tools_flash
import tools_remote
import tools_serial
import config
import workflow
from execution_policy import authorization_scope
from tool_results import ToolResult


class ExecutionHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="execution-", dir=tools.WORKSPACE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.firmware = self.root / "firmware.bin"
        self.firmware.write_bytes(b"mock firmware")
        setting = patch.object(config, "serial_cfg", {**config.serial_cfg, "probe_serial": "MOCKPROBE"})
        setting.start()
        self.addCleanup(setting.stop)

    def test_default_denies_flash_before_side_effect(self):
        with authorization_scope(None), patch.object(tools_flash, "_flash_stlink") as flash:
            result = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware)})
            self.assertEqual(result.error_code, "AUTHORIZATION_REQUIRED")
            self.assertFalse(result.success)
            flash.assert_not_called()

    def test_direct_function_is_guarded_too(self):
        with authorization_scope(None), patch.object(tools_flash, "_flash_stlink") as flash:
            output = tools_flash.flash_firmware(str(self.firmware))
            self.assertEqual(output.outcome.status, "denied")
            flash.assert_not_called()

    def test_model_cannot_grant_itself_confirmation(self):
        with authorization_scope(None), patch.object(tools_flash, "_flash_stlink") as flash:
            result = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware), "confirmed": True})
            self.assertFalse(result.success)
            flash.assert_not_called()

    def test_approval_is_exact_and_not_cached_between_calls(self):
        reviewed = []
        def approve(operation):
            reviewed.append(operation)
            return len(reviewed) == 1
        with authorization_scope(approve), patch.object(tools_flash, "_flash_stlink", return_value="烧录成功: mock") as flash:
            first = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware), "chip": "STM32F103VE"})
            second = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware), "chip": "STM32F407VG"})
        self.assertTrue(first.success)
        self.assertFalse(second.success)
        self.assertEqual(flash.call_count, 1)
        self.assertEqual(reviewed[0]["arguments"]["chip"], "STM32F103VE")
        self.assertIn("firmware", reviewed[0]["artifact_sha256"])

    def test_truthy_string_is_not_host_approval(self):
        with authorization_scope(lambda operation: "yes"), patch.object(tools_flash, "_flash_stlink") as flash:
            output = tools_flash.flash_firmware(str(self.firmware))
            self.assertFalse(output.outcome.success)
            flash.assert_not_called()

    def test_allowlist_cannot_be_overridden_by_approval(self):
        with authorization_scope(lambda operation: True), patch.object(tools_flash, "_flash_stlink") as flash:
            result = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware)}, allowed_tools={"calculator"})
            self.assertEqual(result.error_code, "ALLOWLIST_DENIED")
            flash.assert_not_called()

    def test_failed_build_has_structured_failure(self):
        (self.root / "Makefile").write_text("# mock", encoding="utf-8")
        with authorization_scope(lambda operation: True), patch.object(tools_build.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="error: mock", stderr="")):
            result = tools.execute_tool("build_project", {"project_dir": str(self.root), "method": "make"})
        self.assertFalse(result.success)
        self.assertEqual(result.status, "failed")

    def test_workflow_does_not_trust_failed_or_missing_success(self):
        path = self.root / "flow.yaml"
        path.write_text(yaml.safe_dump({"steps": [{"id": "build", "task": "work", "required_tools": ["build_project"]}]}), encoding="utf-8")
        for call in ({"name": "build_project", "result": "编译失败"},
                     {"name": "build_project", "result": "编译失败", "success": False, "status": "failed"}):
            fake = lambda **kwargs: SimpleNamespace(last_status="completed", tool_calls=[call], usage={}, run=lambda task: "done\nSTEP_STATUS: COMPLETED")
            with self.subTest(call=call), patch.object(workflow, "WORKSPACE", self.root), redirect_stdout(io.StringIO()):
                result = workflow.run_workflow(str(path), {}, agent_factory=fake, return_result=True)
            self.assertEqual(result["status"], "failed")

    def test_agent_logs_and_history_redact_tool_output_before_truncation(self):
        secret = 'test-key-"\\\n-123456'
        replies = iter([
            {"content": [{"type": "tool_use", "id": "c1", "name": "calculator", "input": {"expression": "1+1"}}], "stop_reason": "tool_use"},
            {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"}])
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: next(replies)))
        out = io.StringIO()
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": secret}), patch.object(tools, "execute_tool", return_value=ToolResult(True, secret)), redirect_stdout(out):
            runner = agent.Agent(client=client, verbose=True)
            runner.run("test")
            serialized = json.dumps(runner.messages)
        self.assertNotIn(secret, out.getvalue())
        self.assertNotIn(json.dumps(secret)[1:-1], serialized)
        self.assertIn("REDACTED", out.getvalue())

    def test_model_text_and_assistant_history_are_redacted(self):
        secret = "offline-known-model-secret"
        client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: {"content": [{"type": "text", "text": secret}], "stop_reason": "end_turn"}))
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": secret}):
            runner = agent.Agent(client=client, verbose=False)
            text = runner.run("test")
        self.assertNotIn(secret, text)
        self.assertNotIn(secret, json.dumps(runner.messages))

    def test_last_failed_rebuild_invalidates_required_tool(self):
        path = self.root / "flow.yaml"
        path.write_text(yaml.safe_dump({"steps": [{"id": "build", "task": "work", "required_tools": ["build_project"]}]}), encoding="utf-8")
        calls = [{"name": "build_project", "success": True, "status": "completed"}, {"name": "build_project", "success": False, "status": "failed"}]
        fake = lambda **kwargs: SimpleNamespace(last_status="completed", tool_calls=calls, usage={}, run=lambda task: "done\nSTEP_STATUS: COMPLETED")
        with patch.object(workflow, "WORKSPACE", self.root), redirect_stdout(io.StringIO()):
            result = workflow.run_workflow(str(path), {}, agent_factory=fake, return_result=True)
        self.assertEqual(result["status"], "failed")

    def test_artifact_change_during_approval_denies_execution(self):
        def mutate(operation):
            self.firmware.write_bytes(b"different firmware")
            return True
        with authorization_scope(mutate), patch.object(tools_flash, "_flash_stlink") as flash:
            result = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware)})
        self.assertFalse(result.success)
        self.assertIn("已变化", result.content)
        flash.assert_not_called()

    def test_all_failed_health_checks_are_not_success(self):
        from procutil import CommandError
        with authorization_scope(lambda operation: True), patch.object(tools_remote, "run_command", side_effect=CommandError("offline")):
            result = tools.execute_tool("device_health", {"host": "mock.invalid"})
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "DEVICE_OFFLINE")

    def test_checklist_does_not_require_remote_host(self):
        with authorization_scope(None):
            result = tools.execute_tool("rk3588_runtime_check", {})
        self.assertTrue(result.success)

    def test_probe_selection_is_passed_to_vendor_command(self):
        with authorization_scope(lambda operation: True), patch.object(config, "PROGRAMMER_CLI", "STM32_Programmer_CLI.exe"), patch.object(tools_flash.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="done", stderr="")) as process:
            result = tools.execute_tool("flash_firmware", {"firmware": str(self.firmware), "probe_serial": "MOCKPROBE123"})
        self.assertTrue(result.success)
        self.assertIn("sn=MOCKPROBE123", process.call_args.args[0])

    def test_serial_identity_replacement_during_confirmation_is_denied(self):
        (self.root / "build").mkdir()
        (self.root / "build/app.bin").write_bytes(b"mock application")
        port_a = SimpleNamespace(device="COM88", vid=1, pid=2, serial_number="A", location="mock", hwid="USB")
        port_b = SimpleNamespace(device="COM88", vid=1, pid=2, serial_number="B", location="mock", hwid="USB")
        def swap(operation):
            ports.return_value = [port_b]
            return True
        with patch.object(tools_serial, "_port_identities", {}), patch.object(config, "esp32_cfg", {"serial_port": "COM88"}), patch.object(tools_serial.serial.tools.list_ports, "comports", return_value=[port_a]) as ports, authorization_scope(swap), patch.object(tools_flash.subprocess, "run") as process:
            result = tools.execute_tool("flash_esp32", {"project_dir": str(self.root)})
        self.assertFalse(result.success)
        self.assertIn("身份已变化", result.content)
        process.assert_not_called()

    def test_serial_confirmation_shows_and_uses_resolved_target(self):
        mock_port = SimpleNamespace(device="COM88", vid=1, pid=2, serial_number="A", location="mock", hwid="USB")
        reviewed = []
        def approve(operation):
            reviewed.append(operation)
            return True
        serial_mock = SimpleNamespace(__enter__=lambda self: self, __exit__=lambda *args: None)
        from unittest.mock import MagicMock
        with patch.object(tools_serial, "_port_identities", {}), patch.object(config, "serial_cfg", {"serial_port": "COM88", "baudrate": 57600}), patch.object(tools_serial.serial.tools.list_ports, "comports", return_value=[mock_port]), authorization_scope(approve), patch.object(tools_serial.serial, "Serial", return_value=MagicMock()) as port:
            result = tools.execute_tool("serial_send", {"command": "mock"})
        self.assertTrue(result.success)
        self.assertEqual(reviewed[0]["arguments"]["port"], "COM88")
        self.assertEqual(port.call_args.args[:2], ("COM88", 57600))


if __name__ == "__main__":
    unittest.main(verbosity=2)
