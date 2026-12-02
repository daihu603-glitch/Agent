"""Trusted host-side authorization; model arguments cannot create an approval."""
from __future__ import annotations

import hashlib
import inspect
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable

from runtime_support import redact_data

_AUTHORIZER: ContextVar[Callable[[dict], bool] | None] = ContextVar("tool_authorizer", default=None)

# Host code owns this table. Tool schemas never contain an authorization token.
GUARDED_TOOLS = {
    "flash_firmware", "flash_esp32", "flash_rk3588", "device_upload", "device_driver_test",
    "adb_install_apk", "android_instrumented_test", "run_stress_test", "run_agent_eval",
    "package_delivery", "record_acceptance_result", "serial_send", "serial_read", "serial_send_read",
    "serial_monitor_start", "run_serial_test", "run_build_test", "compare_firmware_version",
    "stm32_fault_snapshot", "device_health", "device_run", "device_capture_logs",
    "build_project", "build_esp32", "build_android_app", "android_lint", "android_unit_test",
    "build_linux_driver", "build_linux_app", "build_rk3588", "esp32_size", "run_project_command",
}
SAFE_TOOLS = {
    "read_file", "write_file", "list_files", "calculator", "http_get", "project_read_file", "project_write_file",
    "project_list_files", "validate_agent_design", "agent_tool_audit", "check_ai_backend_security",
    "android_environment_check", "adb_devices", "adb_capture_logs", "verify_android_artifact",
    "generate_hal_init", "generate_i2c_driver", "generate_uart_cmd", "generate_makefile", "analyze_embedded_log",
    "create_requirement_spec", "validate_requirements", "update_traceability", "traceability_report",
    "check_delivery_gate", "record_build_environment", "verify_delivery_package", "discover_environment",
    "validate_esp32_partitions", "prepare_esp32_ota", "check_esp32_sdkconfig", "parse_ioc", "check_pin_conflict",
    "query_knowledge", "read_datasheet", "list_knowledge", "linux_environment_check", "check_devicetree",
    "linux_driver_static_check", "opcua_environment_check", "opcua_run_demo", "rk3588_environment_check",
    "verify_rk3588_images", "read_schematic_pdf", "read_schematic_image", "extract_netlist", "serial_list_ports",
    "serial_monitor_read", "serial_monitor_stop", "stm32_environment_check", "stm32_firmware_size",
    "symbolize_addresses", "save_test_report", "git_status", "git_diff",
    "rk3588_runtime_check", "search_skills", "load_skill", "read_skill_resource",
    "inspect_dev_project", "project_search", "search_memory", "propose_memory", "search_session_history",
}


def needs_authorization(name: str, arguments: dict) -> bool:
    if name in GUARDED_TOOLS:
        return True
    if name in {"opcua_browse", "opcua_read", "opcua_write", "opcua_subscribe"}:
        from urllib.parse import urlsplit
        import ipaddress
        try:
            loopback = ipaddress.ip_address(urlsplit(str(arguments.get("endpoint", ""))).hostname or "").is_loopback
        except ValueError:
            loopback = False
        return name == "opcua_write" or not loopback
    return name not in SAFE_TOOLS


@contextmanager
def authorization_scope(authorizer: Callable[[dict], bool] | None):
    if authorizer is not None and not callable(authorizer):
        raise TypeError("authorizer 必须是可信宿主回调")
    token = _AUTHORIZER.set(authorizer)
    try:
        yield
    finally:
        _AUTHORIZER.reset(token)


def authorize(name: str, function, args: tuple, kwargs: dict) -> dict | None:
    bound = inspect.signature(function).bind(*args, **kwargs)
    bound.apply_defaults()
    arguments = dict(bound.arguments)
    for key in ("path", "output_path", "output_dir", "spec_path", "project_dir", "local_path", "artifact_path", "filename"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            from tools import _check_runtime_path
            _check_runtime_path(Path(value).expanduser().resolve())
    if not needs_authorization(name, arguments):
        return arguments
    callback = _AUTHORIZER.get()
    if callback is None:
        return None
    if "port" in arguments and name in {"serial_send", "serial_read", "serial_send_read", "serial_monitor_start",
                                        "run_serial_test", "run_build_test", "run_stress_test", "compare_firmware_version"}:
        from tools_serial import _get_port, _get_baud
        arguments["port"] = _get_port(arguments["port"])
        if "baudrate" in arguments:
            arguments["baudrate"] = _get_baud(arguments["baudrate"])
    if name in {"device_health", "device_run", "device_capture_logs", "device_upload", "device_driver_test"}:
        from tools_remote import _device
        host, user, port, key = _device(arguments.get("platform_name", "linux"), arguments.get("host", ""),
                                       arguments.get("user", ""), arguments.get("port", 0), arguments.get("key_path", ""))
        for key_name, value in (("host", host), ("user", user), ("port", port), ("key_path", key)):
            if key_name in arguments:
                arguments[key_name] = value
    if name == "flash_firmware":
        import config
        arguments["method"] = arguments.get("method") or config.serial_cfg.get("flash_method", "stlink")
        arguments["chip"] = arguments.get("chip") or config.serial_cfg.get("chip", "STM32F103VE")
        arguments["probe_serial"] = arguments.get("probe_serial") or config.serial_cfg.get("probe_serial", "")
    if name == "flash_esp32":
        import config
        from tools_serial import _get_port
        arguments["port"] = _get_port(arguments["port"], device_config=config.esp32_cfg)
    if name in {"adb_install_apk", "android_instrumented_test"} and not arguments.get("serial"):
        raise ValueError("设备写入/测试必须明确 serial，不能使用 ADB 默认设备")
    def file_snapshot():
        hashes = {}
        candidates = {key: Path(arguments[key]) for key in ("firmware", "apk_path", "local_path", "artifact_path")
                      if isinstance(arguments.get(key), str) and Path(arguments[key]).is_file()}
        if name == "flash_esp32":
            build = Path(arguments["project_dir"]) / "build"
            candidates.update({str(p.resolve()): p for p in build.rglob("*.bin")})
            if not candidates:
                raise ValueError("ESP32 未找到已构建的固件，必须先构建并核验产物")
        for key, path in candidates.items():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            hashes[key] = {"path": str(path.resolve()), "sha256": digest.hexdigest()}
        return hashes
    # No authorization survives changes made while the confirmation UI is open.
    hashes = file_snapshot()
    operation = {"tool": name, "arguments": arguments, "artifact_sha256": hashes}
    # A callback must return the boolean True, not a truthy model-produced string.
    if callback(operation) is not True:
        return None
    if hashes != file_snapshot():
        raise ValueError("授权期间固件或产物已变化，请重新核验并确认")
    if "port" in arguments and name in {"serial_send", "serial_read", "serial_send_read", "serial_monitor_start",
                                        "run_serial_test", "run_build_test", "run_stress_test", "compare_firmware_version", "flash_esp32"}:
        from tools_serial import _get_port
        import config
        _get_port(arguments["port"], device_config=config.esp32_cfg if name == "flash_esp32" else None)
    return arguments


def confirm_operation(operation: dict) -> bool:
    print("\n需要授权具体工具操作：")
    print(json.dumps(redact_data(operation), ensure_ascii=False, indent=2))
    try:
        return input("允许本次操作？[y/N]: ").strip().lower() in {"y", "yes", "是"}
    except (EOFError, KeyboardInterrupt):
        return False
