"""Approved local MCP stdio connectors with bounded protocol messages."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from tool_results import ToolResult


class StdioPlugin:
    def __init__(self, spec, project, approval):
        self.spec, self.project, self.approval = spec, project, approval
        self.process = None
        self.messages = queue.Queue(maxsize=128)
        self.reader = None
        self.closed = threading.Event()
        self.counter = 0
        self.lock = threading.Lock()
        self.job = None

    def _read(self):
        try:
            while True:
                line = self.process.stdout.readline(1024 * 1024 + 1)
                if not line:
                    raise OSError("插件输出已关闭")
                if len(line) > 1024 * 1024:
                    raise ValueError("插件协议行超过 1 MiB")
                message = json.loads(line.decode("utf-8"))
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError("插件响应必须为 JSON-RPC 对象")
                self.messages.put(message, timeout=1)
        except Exception as error:
            try:
                self.messages.put(error, timeout=1)
            except queue.Full:
                pass

    def _request(self, method, params):
        self.counter += 1
        request_id = self.counter
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n").encode())
        self.process.stdin.flush()
        deadline = time.monotonic() + 30
        for _ in range(100):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.closed.is_set():
                raise TimeoutError("插件调用超时或已关闭")
            message = self.messages.get(timeout=remaining)
            if isinstance(message, Exception):
                raise message
            if message.get("id") == request_id:
                if "error" in message:
                    raise ValueError("MCP 插件返回错误")
                return message["result"]
            if "id" in message and "method" in message:
                self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}}) + "\n").encode())
                self.process.stdin.flush()
        raise ValueError("插件通知过多")

    def connect(self):
        command = self.spec.get("command")
        args = self.spec.get("args", [])
        if not isinstance(command, str) or not Path(command).is_absolute() or not Path(command).is_file():
            raise ValueError("MCP command 需指向已安装的绝对可执行文件路径")
        if Path(command).suffix.lower() in {".bat", ".cmd"}:
            raise ValueError("请使用实际 exe，不能通过批处理启动插件")
        if not isinstance(args, list) or any(not isinstance(value, str) or "\0" in value for value in args):
            raise ValueError("MCP args 必须为字符串数组")
        operation = {"tool": "connect_mcp_plugin", "arguments": {"command": command, "args": args, "project": str(self.project)}, "artifact_sha256": {}}
        if not self.approval(operation):
            raise PermissionError("插件启动未授权")
        env = {key: value for key, value in os.environ.items() if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA"}}
        requested = self.spec.get("env_names", [])
        if not isinstance(requested, list) or any(not isinstance(name, str) or not name.isidentifier() for name in requested):
            raise ValueError("env_names 只能声明环境变量名称")
        if requested and not self.approval({"tool": "share_plugin_environment", "arguments": {"environment_names": requested, "command": command}, "artifact_sha256": {}}):
            raise PermissionError("插件环境传递未授权")
        from runtime_support import _HOST_SECRET_ENVS
        _HOST_SECRET_ENVS.update(requested)
        env.update({name: os.environ[name] for name in requested if name in os.environ})
        from tools_development import _WindowsJob
        self.job = _WindowsJob() if os.name == "nt" else None
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 4} if self.job else {"start_new_session": True}
        try:
            self.process = subprocess.Popen([command, *args], cwd=self.project, env=env, shell=False,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **options)
            if self.job:
                self.job.start(self.process)
            self.reader = threading.Thread(target=self._read, daemon=True)
            self.reader.start()
            self._request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "agent-workbench", "version": "0.2.0"}})
            self.process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            self.process.stdin.flush()
            return self._request("tools/list", {}).get("tools", [])[:100]
        except BaseException:
            self.close()
            raise

    def call(self, name, arguments):
        with self.lock:
            if not self.approval({"tool": "mcp_plugin_call", "arguments": {"command": self.spec["command"], "name": name, "arguments": arguments}, "artifact_sha256": {}}):
                return ToolResult(False, "插件工具未授权", "denied", "AUTHORIZATION_REQUIRED")
            try:
                result = self._request("tools/call", {"name": name, "arguments": arguments})
                failed = result.get("isError", False)
                from runtime_support import redact_data
                return ToolResult(not failed, json.dumps(redact_data(result), ensure_ascii=False), "failed" if failed else "completed")
            except Exception as error:
                self.close()
                from runtime_support import redact_secrets
                return ToolResult(False, redact_secrets(str(error)), "failed", "PLUGIN_ERROR")

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        if self.process is not None:
            from tools_development import _kill_tree
            _kill_tree(self.process, self.job)
            self.process.wait(timeout=5)
            for stream in (self.process.stdin, self.process.stdout):
                stream.close()
        if self.job:
            self.job.close()
        if self.reader is not None and self.reader.ident is not None:
            self.reader.join(timeout=2)
