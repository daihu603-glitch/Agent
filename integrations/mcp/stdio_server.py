"""MCP stdio bridge for the project-bound HostCore (standard library only).

Messages are UTF-8 JSON objects, one per line, with an 8 MiB input limit.
Calls execute synchronously. Cancellation notifications are accepted but cannot
interrupt an executing call; no asynchronous cancellation capability is claimed.
Only the CLI-selected native approval callback can authorize guarded operations.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO

ROOT = Path(__file__).resolve().parents[2]
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LOGGER = logging.getLogger("embedded_agent.mcp")

# SAFE_TOOLS includes writers. This deliberately smaller table describes reads,
# not authorization: unknown tools receive conservative, destructive annotations.
READ_ONLY_TOOLS = frozenset({
    "calculator", "read_file", "list_files", "project_read_file",
    "project_list_files", "inspect_dev_project", "project_search",
    "search_memory", "search_session_history", "search_skills", "load_skill",
    "read_skill_resource", "query_knowledge", "list_knowledge", "git_status",
    "git_diff", "workbench_status", "workbench_reports",
})
STATUS_TOOL = {
    "name": "workbench_status",
    "description": "Report the bound project, available tools and model configuration status; never calls a model or returns API key values.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
REPORTS_TOOL = {
    "name": "workbench_reports",
    "description": "Read recent local Agent task progress, outcomes and Crosswalk delivery state. Does not run a task or approve actions.",
    "input_schema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, "additionalProperties": False},
}


class ProtocolError(Exception):
    """A JSON-RPC error whose message is safe to return to the client."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def error_response(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def reject_constant(value: str) -> None:
    raise ValueError("Non-finite numbers are not JSON")


class StdioServer:
    """Translate the MCP surface into the shared host's tools/call/status API."""

    def __init__(self, core: Any):
        self.core = core
        self.version = SUPPORTED_VERSIONS[-1]
        self.state = "new"

    def handle(self, message: Any) -> dict | None:
        request_id = None
        notification = False
        try:
            if not isinstance(message, dict):
                raise ProtocolError(-32600, "Invalid Request: expected one JSON object")
            if "id" in message:
                if type(message["id"]) not in (str, int):
                    raise ProtocolError(-32600, "Invalid Request: id must be a string or integer")
                request_id = message["id"]
            method = message.get("method")
            if (message.get("jsonrpc") != "2.0" or not isinstance(method, str)
                    or not method or "result" in message or "error" in message):
                raise ProtocolError(-32600, "Invalid Request: expected a JSON-RPC 2.0 method")
            notification = "id" not in message
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise ProtocolError(-32602, "Invalid params: expected an object")
            if notification:
                if method == "notifications/initialized" and self.state == "initializing":
                    self.state = "ready"
                # Includes notifications/cancelled: synchronous calls finish first.
                return None
            result = self._request(method, params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ProtocolError as error:
            return None if notification else error_response(request_id, error.code, error.message)
        except Exception as error:
            # Do not log client params or exception text: either may contain keys.
            LOGGER.error("Host request failed (%s)", type(error).__name__)
            return None if notification else error_response(request_id, -32603, "Internal error")

    def _request(self, method: str, params: dict) -> dict:
        if method == "initialize":
            if self.state != "new":
                raise ProtocolError(-32600, "Already initialized")
            version = params.get("protocolVersion")
            if (not isinstance(version, str) or not version
                    or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(params.get("clientInfo"), dict)):
                raise ProtocolError(-32602, "initialize requires protocolVersion, capabilities and clientInfo")
            # Client identity is uninterpreted metadata, never an authorization input.
            self.version = version if version in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[-1]
            self.state = "initializing"
            return {
                "protocolVersion": self.version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "embedded_agent", "version": "1.0.0"},
                "instructions": "Tools use the CLI-bound project. Guarded actions require local native approval. Calls are synchronous; cancellation cannot interrupt a running tool.",
            }
        if method == "ping":
            return {}
        if method not in {"tools/list", "tools/call"}:
            raise ProtocolError(-32601, "Method not found")
        if self.state != "ready":
            raise ProtocolError(-32002, "Server not initialized")
        if method == "tools/list":
            if params.get("cursor") is not None:
                raise ProtocolError(-32602, "Invalid params: this server does not paginate tools")
            return {"tools": self._list_tools()}
        if set(params) - {"name", "arguments", "_meta"}:
            raise ProtocolError(-32602, "Invalid params: expected name and arguments")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ProtocolError(-32602, "Invalid params: name must be a string and arguments an object")
        if name == STATUS_TOOL["name"] and arguments:
            raise ProtocolError(-32602, "workbench_status takes no arguments")
        if name == REPORTS_TOOL["name"] and (set(arguments) - {"limit"} or
                type(arguments.get("limit", 20)) is not int or not 1 <= arguments.get("limit", 20) <= 100):
            raise ProtocolError(-32602, "workbench_reports limit must be an integer from 1 to 100")
        return self._call_tool(name, arguments)

    def _list_tools(self) -> list[dict]:
        tools = self.core.dispatch("tools", {})["tools"]
        descriptors = list(tools)
        if not any(item["name"] == STATUS_TOOL["name"] for item in descriptors):
            descriptors.append(STATUS_TOOL)
        descriptors.append(REPORTS_TOOL)
        result = []
        for item in descriptors:
            schema = item.get("input_schema", {"type": "object", "properties": {}})
            if not isinstance(schema, dict):
                raise TypeError("Host tool input_schema must be an object")
            tool = {"name": item["name"], "description": item.get("description", ""),
                    "inputSchema": schema}
            if self.version >= "2025-03-26":
                read_only = item["name"] in READ_ONLY_TOOLS
                tool["annotations"] = {"readOnlyHint": read_only, "destructiveHint": not read_only}
            result.append(tool)
        return result

    def _call_tool(self, name: str, arguments: dict) -> dict:
        try:
            if name in {STATUS_TOOL["name"], REPORTS_TOOL["name"]}:
                data = self.core.dispatch("status" if name == STATUS_TOOL["name"] else "reports", arguments)
                text = json.dumps(data, ensure_ascii=False, allow_nan=False)
                failed = False
            else:
                # No params, _meta or client information can install an authorizer.
                data = self.core.dispatch("call", {"name": name, "arguments": arguments})
                if not isinstance(data, dict) or type(data.get("success")) is not bool:
                    raise TypeError("Host call must return a ToolResult object")
                text = data.get("content", "")
                if not isinstance(text, str):
                    text = json.dumps(text, ensure_ascii=False, allow_nan=False)
                failed = not data["success"]
            if not isinstance(data, dict):
                raise TypeError("Host result must be an object")
            # Check serializability here so tool exceptions remain CallToolResults.
            json.dumps(data, allow_nan=False)
        except Exception as error:
            LOGGER.error("Tool call failed (%s)", type(error).__name__)
            data = {"success": False, "content": "Tool execution failed; consult local stderr diagnostics.",
                    "status": "failed", "error_code": "MCP_TOOL_EXCEPTION", "artifacts": []}
            text, failed = data["content"], True
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
        if self.version >= "2025-06-18":
            result["structuredContent"] = data
        return result


def serve(core: Any, source: BinaryIO, destination: BinaryIO) -> None:
    """Read bounded lines, drain oversized messages in bounded chunks, and flush."""
    server = StdioServer(core)
    while True:
        line = source.readline(MAX_MESSAGE_BYTES + 2)
        if not line:
            return
        payload = line[:-1] if line.endswith(b"\n") else line
        if payload.endswith(b"\r"):
            payload = payload[:-1]
        if len(payload) > MAX_MESSAGE_BYTES:
            while not line.endswith(b"\n"):
                line = source.readline(65536)
                if not line:
                    break
            response = error_response(None, -32700, "Message exceeds the 8 MiB limit")
        else:
            try:
                message = json.loads(payload.decode("utf-8"), parse_constant=reject_constant)
            except (UnicodeDecodeError, ValueError, RecursionError):
                response = error_response(None, -32700, "Parse error: expected UTF-8 JSON")
            else:
                response = server.handle(message)
        if response is not None:
            encoded = json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                "utf-8", errors="backslashreplace")
            destination.write(encoded + b"\n")
            destination.flush()


def emit_host_event(event: str, data: dict) -> None:
    # Never serialize event data to stdout or logs (it can include tool arguments).
    LOGGER.debug("Host event received")


def main(argv: list[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace", newline="\n", write_through=True)
    source, destination = sys.stdin.buffer, sys.stdout.buffer
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(source.fileno(), os.O_BINARY)
        msvcrt.setmode(destination.fileno(), os.O_BINARY)
    # Capture the real protocol stream before imports. Even imported print() calls
    # and CLI diagnostics must go to stderr for the lifetime of this process.
    with redirect_stdout(sys.stderr):
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(name)s: %(levelname)s: %(message)s")
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--project", required=True, type=Path, help="Existing project directory bound to this server")
        parser.add_argument("--data-dir", type=Path, help="Runtime data directory (default: local application data)")
        parser.add_argument("--approval-mode", choices=("deny", "dialog"), default="deny",
                            help="Guarded tools are denied unless a trusted local native dialog approves each operation")
        options = parser.parse_args(argv)
        project = options.project.expanduser().resolve()
        if not project.is_dir():
            parser.error("--project must identify an existing directory")
        sys.path.insert(0, str(ROOT))
        try:
            from ide_service import HostCore, default_data_dir
            approval = None
            if options.approval_mode == "dialog":
                from ide_service import native_approval
                approval = native_approval
            data_dir = options.data_dir.expanduser().resolve() if options.data_dir else default_data_dir()
            core = HostCore(project=project, data_dir=data_dir, emit=emit_host_event, approval=approval)
            try:
                serve(core, source, destination)
            finally:
                core.close()
        except BrokenPipeError:
            return 0
        except KeyboardInterrupt:
            return 130
        except Exception as error:
            LOGGER.error("MCP server stopped (%s)", type(error).__name__)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
