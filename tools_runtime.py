"""Project-scoped memory tools; only the CLI host may approve a memory."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from session_runtime import sanitize
from tool_results import ToolResult
from tools import tool

_CURRENT = ContextVar("agent_session", default=(None, None))


@contextmanager
def runtime_scope(store, session_id):
    token = _CURRENT.set((store, session_id))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _store():
    store, session_id = _CURRENT.get()
    if store is None:
        raise ValueError("当前任务未开启持久会话；请使用 agent.py --session 或 --resume-session")
    return store, session_id


def _result(data):
    return ToolResult(True, json.dumps(sanitize(data), ensure_ascii=False))


@tool("search_memory", "检索当前项目已人工批准的记忆；未批准候选不会返回。",
      {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 0, "maximum": 20}}, [])
def search_memory(query: str = "", limit: int = 6) -> ToolResult:
    store, _ = _store()
    if type(limit) is not int or not 0 <= limit <= 20:
        raise ValueError("limit 必须为 0..20")
    return _result(store.memories(query, limit))


@tool("propose_memory", "提交当前项目的记忆候选，去重、脱敏后等待人工审核；不能自动批准或更改系统规则。",
      {"content": {"type": "string"}, "kind": {"type": "string"}}, ["content"])
def propose_memory(content: str, kind: str = "note") -> ToolResult:
    store, session_id = _store()
    memory_id = store.remember(content, kind=kind, source="session:" + session_id, approved=False)
    return _result({"memory_id": memory_id, "approved": False, "status": "pending_review"})


@tool("search_session_history", "检索当前会话未压缩的脱敏历史原文，包括工具结果；返回消息下标和有界片段。",
      {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 0, "maximum": 20}}, ["query"])
def search_session_history(query: str, limit: int = 5) -> ToolResult:
    store, session_id = _store()
    if type(limit) is not int or not 0 <= limit <= 20:
        raise ValueError("limit 必须为 0..20")
    return _result(store.search_history(session_id, query, limit))
