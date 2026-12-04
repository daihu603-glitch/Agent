"""Offline checks for explicit device selection and all redaction exits."""
from __future__ import annotations

import copy
import json
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import config
import tools_serial as serial_tools
from execution_policy import authorization_scope
from runtime_support import redact_data, redact_secrets


def device(port="COM8", serial_number="test-board-A", **overrides):
    fields = dict(device=port, description="offline mock", vid=0x0483, pid=0x5740,
                  serial_number=serial_number, location="1-2", hwid="USB VID:PID=0483:5740")
    fields.update(overrides)
    return SimpleNamespace(**fields)


class PrivacyTests(unittest.TestCase):
    def test_arbitrary_configured_model_key_name_is_redacted(self):
        with patch.object(config, "AGENT_API_KEY_ENV", "CUSTOM_MODEL_CREDENTIAL"), patch.dict(os.environ, {"CUSTOM_MODEL_CREDENTIAL": "offline-private-value"}):
            self.assertEqual(redact_secrets("value=offline-private-value"), "value=***REDACTED***")

    def test_process_override_and_opcua_custom_env_names_are_redacted(self):
        with patch.dict(os.environ, {"AGENT_API_KEY_ENV": "CUSTOM_MODEL_VAR", "CUSTOM_MODEL_VAR": "offline-model-value", "CUSTOM_U": "user1", "CUSTOM_P": "pw1"}), patch.object(config, "opcua_cfg", {"username_env": "CUSTOM_U", "password_env": "CUSTOM_P"}):
            result = redact_secrets("offline-model-value user1 pw1")
        self.assertEqual(result, "***REDACTED*** ***REDACTED*** ***REDACTED***")

    def test_standard_environment_secret_suffixes_remain_supported(self):
        with patch.dict(os.environ, {"SERVICE_API_KEY": "offline-standard-value"}):
            self.assertNotIn("offline-standard-value", redact_secrets("request failed: offline-standard-value"))

    def test_short_configured_secret_does_not_destroy_words(self):
        with patch.object(config, "AGENT_API_KEY_ENV", "SHORT_VALUE_VAR"), patch.dict(os.environ, {"SHORT_VALUE_VAR": "a"}):
            result = redact_secrets("a calculator data")
        self.assertEqual(result, "***REDACTED*** calculator data")

    def test_unregistered_plaintext_secret_fields_are_masked(self):
        data = {"arguments": {"api_key": "plain-not-in-env", "client_secret": "another-plain-secret", "token": "token-value"}, "input_tokens": 3, "output_tokens": 5, "api_key_env": "MODEL_KEY_NAME"}
        original = copy.deepcopy(data)
        result = redact_data(data)
        self.assertEqual(result["arguments"]["api_key"], "***REDACTED***")
        self.assertEqual(result["arguments"]["client_secret"], "***REDACTED***")
        self.assertEqual(result["arguments"]["token"], "***REDACTED***")
        self.assertEqual(result["input_tokens"], 3)
        self.assertEqual(result["output_tokens"], 5)
        self.assertEqual(result["api_key_env"], "MODEL_KEY_NAME")
        self.assertEqual(data, original)

    def test_structured_redaction_with_quotes_slashes_and_newlines_preserves_json(self):
        secret = 'offline-"quote"\\path\nnext-line'
        payload = {"message": "prefix " + secret + " suffix", "nested": [secret, {"count": 7}], "usage": {"input_tokens": 10, "output_tokens": 20}}
        with patch.object(config, "AGENT_API_KEY_ENV", "CUSTOM_VAR"), patch.dict(os.environ, {"CUSTOM_VAR": secret}):
            sanitized = redact_data(payload)
            serialized = json.dumps(sanitized, ensure_ascii=False)
        self.assertEqual(json.loads(serialized), sanitized)
        self.assertEqual(sanitized["message"], "prefix ***REDACTED*** suffix")
        self.assertEqual(sanitized["nested"][0], "***REDACTED***")
        self.assertEqual(sanitized["usage"]["input_tokens"], 10)

    def test_repr_and_json_escaped_exception_values_are_sanitized(self):
        secret = 'offline-"quote"\\path\nnext-line'
        with patch.object(config, "AGENT_API_KEY_ENV", "CUSTOM_VAR"), patch.dict(os.environ, {"CUSTOM_VAR": secret}):
            for rendered in (secret, repr(secret), json.dumps(secret)):
                with self.subTest(rendering_type=type(rendered).__name__):
                    result = redact_secrets(rendered)
                    self.assertNotIn("offline-", result)
                    self.assertIn("***REDACTED***", result)


class SerialSelectionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "serial_cfg", {}))
        self.stack.enter_context(patch.dict(serial_tools._port_identities, {}, clear=True))
        self.ports = self.stack.enter_context(patch.object(serial_tools.serial.tools.list_ports, "comports", return_value=[device()]))

    def test_no_selection_does_not_auto_pick_single_device(self):
        with self.assertRaisesRegex(ValueError, "必须明确选择串口"):
            serial_tools._get_port()

    def test_no_selection_does_not_auto_pick_multiple_devices(self):
        self.ports.return_value = [device("COM8"), device("COM9")]
        with self.assertRaisesRegex(ValueError, "必须明确选择串口"):
            serial_tools._get_port()

    def test_no_device_does_not_fall_back_to_com3(self):
        self.ports.return_value = []
        with self.assertRaisesRegex(ValueError, "未连接"):
            serial_tools._get_port("COM3")

    def test_explicit_configuration_selects_only_present_device(self):
        config.serial_cfg["serial_port"] = "COM8"
        self.assertEqual(serial_tools._get_port(), "COM8")
        self.ports.return_value = []
        with self.assertRaises(ValueError):
            serial_tools._get_port()

    def test_explicit_parameter_supports_multiple_devices_without_guessing(self):
        self.ports.return_value = [device("COM8"), device("COM9", serial_number="test-board-B")]
        self.assertEqual(serial_tools._get_port("com9"), "COM9")

    def test_duplicated_enumeration_is_refused(self):
        self.ports.return_value = [device(), device()]
        with self.assertRaisesRegex(ValueError, "不唯一"):
            serial_tools._get_port("COM8")

    def test_configured_usb_identity_is_checked(self):
        config.serial_cfg.update(serial_port="COM8", serial_identity={"vid": "0x0483", "pid": 0x5740, "serial_number": "test-board-A"})
        self.assertEqual(serial_tools._get_port(), "COM8")
        config.serial_cfg["serial_identity"]["serial_number"] = "test-board-B"
        with self.assertRaisesRegex(ValueError, "身份不一致"):
            serial_tools._get_port()

    def test_same_port_reassigned_to_another_usb_device_is_refused(self):
        self.assertEqual(serial_tools._get_port("COM8"), "COM8")
        self.ports.return_value = [device(serial_number="test-board-replacement")]
        with self.assertRaisesRegex(ValueError, "身份已变化"):
            serial_tools._get_port("COM8")

    def test_port_error_does_not_attempt_opening_a_device(self):
        with authorization_scope(lambda operation: True), patch.object(serial_tools.serial, "Serial") as opened:
            result = serial_tools.serial_send("version", port="COM99")
        opened.assert_not_called()
        self.assertIn("未连接", result)

    def test_serial_send_and_error_outputs_are_redacted(self):
        fake = SimpleNamespace(write=lambda data: None, flush=lambda: None)
        context = self.stack.enter_context(patch.object(serial_tools.serial, "Serial"))
        context.return_value.__enter__.return_value = fake
        secret = "offline-command-secret"
        with patch.object(config, "AGENT_API_KEY_ENV", "CUSTOM_VAR"), patch.dict(os.environ, {"CUSTOM_VAR": secret}), authorization_scope(lambda operation: True):
            success = serial_tools.serial_send(secret, port="COM8")
            context.side_effect = serial_tools.serial.SerialException(secret)
            error = serial_tools.serial_send("version", port="COM8")
        self.assertNotIn(secret, success)
        self.assertNotIn(secret, error)
        self.assertIn("REDACTED", success)
        self.assertIn("REDACTED", error)

    def test_monitor_buffer_is_redacted_before_storage(self):
        secret = "offline-monitor-secret"
        class FakeSerial:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def readline(self):
                serial_tools._monitor_stop.set()
                return ("ERROR " + secret + "\n").encode()
        serial_tools._monitor_stop.clear()
        serial_tools._monitor_buf.clear()
        self.addCleanup(serial_tools._monitor_stop.clear)
        self.addCleanup(serial_tools._monitor_buf.clear)
        with patch.object(config, "AGENT_API_KEY_ENV", "CUSTOM_VAR"), patch.dict(os.environ, {"CUSTOM_VAR": secret}), patch.object(serial_tools.serial, "Serial", return_value=FakeSerial()):
            serial_tools._monitor_loop("COM8", 115200, ["ERROR"])
        buffer = list(serial_tools._monitor_buf)
        self.assertTrue(buffer)
        self.assertTrue(all(secret not in item for item in buffer))
        self.assertTrue(any("[ALERT]" in item for item in buffer))


if __name__ == "__main__":
    unittest.main(verbosity=2)
