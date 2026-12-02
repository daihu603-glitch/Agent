"""Offline session storage and deterministic Anthropic request views.

Only the trusted CLI host may pass approved=True or call approve(); model-facing
wrappers must expose remember() with its default approval and never expose approve.
No tools, plugins, configuration, or model clients are imported here. Context size
uses len(json.dumps(view, ensure_ascii=False)) + len(summary), including JSON spaces.
The returned summary is transcript DATA and must not be installed as system policy.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
import uuid
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runtime_support import redact_data, redact_secrets

MAX_STATE_BYTES = 8 * 1024 * 1024
SQLITE_TIMEOUT = 10.0
SCHEMA_VERSION = 1
_APP_ID = 0x41534754
_SCHEMA = "agent-session"
_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z", re.ASCII)
_REDACTED = "***REDACTED***"
_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization|credentials?|key)"
_FIELD = re.compile(r"^(?:" + _SECRET_NAME + r")$", re.I)
_ASSIGNMENT = re.compile(
    r"(?<![\w.-])([\"']?" + _SECRET_NAME + r"[\"']?\s*[:=]\s*)"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]\"']+)", re.I,
)
_PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----[\s\S]*?(?:-----END \1-----|$)")
_SK = re.compile(r"\bsk-[A-Za-z0-9_-]{3,}")
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]+=*", re.I)
_TRUNCATED = "\n[已截断；原始历史可通过 search_history 检索]\n"
_DDL = {
    "runtime_meta": "CREATE TABLE runtime_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "sessions": "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "memories": "CREATE TABLE memories (memory_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, content TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL, approved INTEGER NOT NULL CHECK(approved IN (0, 1)), created_at TEXT NOT NULL)",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _json_types(value: Any, depth: int = 0) -> None:
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64 levels")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _json_types(item, depth + 1)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _json_types(item, depth + 1)
        return
    raise ValueError("State must contain only finite JSON values and string keys")


def _text(text: str) -> str:
    text = _PEM.sub(_REDACTED, text)
    text = _BEARER.sub("Bearer " + _REDACTED, text)
    text = _ASSIGNMENT.sub(lambda m: m[1] + _REDACTED, text)
    return _SK.sub(_REDACTED, redact_secrets(text))


def sanitize(value: Any) -> Any:
    """Sanitize structured data before serialization, without mutating the input."""
    _json_types(value)
    value = redact_data(value)

    def visit(item: Any) -> Any:
        if isinstance(item, str):
            return _text(item)
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, dict):
            output = {}
            for key, child in item.items():
                safe_key = _text(key)
                if safe_key in output:
                    raise ValueError("Redaction would collide JSON keys")
                metadata = key.lower().endswith(("_env", "_path"))
                output[safe_key] = _REDACTED if _FIELD.fullmatch(key) and not metadata else visit(child)
            return output
        return item

    return visit(value)


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid id: expected [a-zA-Z0-9_-]{1,64}")
    return value


def _limit(value: int, maximum: int = 100) -> int:
    if type(value) is not int or value < 0 or value > maximum:
        raise ValueError(f"limit must be an integer from 0 to {maximum}")
    return value


def _validate_messages(messages: Any, pairs: bool = False) -> None:
    if type(messages) is not list:
        raise ValueError("messages must be a list of Anthropic dicts")
    pending: set[str] = set()
    seen: set[str] = set()
    for message in messages:
        if type(message) is not dict or message.get("role") not in ("user", "assistant"):
            raise ValueError("Each message must have a user/assistant role")
        content = message.get("content")
        if not isinstance(content, (str, list)):
            raise ValueError("Message content must be text or a block list")
        calls, results = [], []
        for block in content if isinstance(content, list) else []:
            if type(block) is not dict or not isinstance(block.get("type"), str):
                raise ValueError("Each content block needs a type")
            kind = block["type"]
            if kind == "text" and not isinstance(block.get("text"), str):
                raise ValueError("text block requires string text")
            if kind == "tool_use":
                if (message["role"] != "assistant" or not isinstance(block.get("input"), dict)
                        or not isinstance(block.get("id"), str) or not block["id"].strip()
                        or not isinstance(block.get("name"), str) or not block["name"].strip()):
                    raise ValueError("Invalid assistant tool_use id/name/input")
                calls.append(block["id"])
            if kind == "tool_result":
                if (message["role"] != "user" or not isinstance(block.get("tool_use_id"), str)
                        or not block["tool_use_id"].strip()
                        or not isinstance(block.get("content", ""), (str, list))
                        or ("is_error" in block and type(block["is_error"]) is not bool)):
                    raise ValueError("Invalid user tool_result")
                results.append(block["tool_use_id"])
        if pairs:
            if len(results) != len(set(results)) or set(results) != pending:
                raise ValueError("tool_use/tool_result must be completely paired in the next user message")
            if pending and (not isinstance(content, list) or any(b["type"] != "tool_result" for b in content[:len(results)])):
                raise ValueError("tool_result blocks must precede other user content")
            if len(calls) != len(set(calls)) or seen.intersection(calls):
                raise ValueError("Duplicate tool_use id")
            seen.update(calls)
            pending = set(calls)
    if pairs and pending:
        raise ValueError("Unpaired tool_use: results are required before a model request")


def _validate_state(state: Any) -> None:
    if type(state) is not dict:
        raise ValueError("state must be a dict")
    _json_types(state)
    if "messages" in state:
        # A saved crash checkpoint may contain an unfinished tool call.
        _validate_messages(state["messages"])


def _encode_state(state: dict) -> str:
    _validate_state(state)
    try:
        payload = _json({"schema": _SCHEMA, "version": SCHEMA_VERSION, "state": state})
        if len(payload.encode("utf-8")) > MAX_STATE_BYTES:
            raise ValueError("Session state exceeds 8 MiB")
    except (UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid JSON state encoding") from exc
    return payload


def _unique_object(items: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key in saved state")
        result[key] = value
    return result


def _decode_state(payload: Any) -> dict:
    if not isinstance(payload, str):
        raise ValueError("Saved state must be JSON text within 8 MiB")
    try:
        if len(payload.encode("utf-8")) > MAX_STATE_BYTES:
            raise ValueError("Saved state exceeds 8 MiB")
        data = json.loads(payload, object_pairs_hook=_unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))
        if (type(data) is not dict or set(data) != {"schema", "version", "state"}
                or data["schema"] != _SCHEMA or type(data["version"]) is not int
                or data["version"] != SCHEMA_VERSION):
            raise ValueError("Unsupported session schema/version")
        _validate_state(data["state"])
        return data["state"]
    except (UnicodeError, RecursionError, OverflowError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid saved JSON state") from exc


def _path_stat(path: Path, directory: bool = False, missing: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return
        raise ValueError(f"Storage path does not exist: {path}") from None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Symlink/reparse storage path rejected: {path}")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Storage directory is not a directory: {path}")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"SQLite path is not a regular file: {path}")


class SessionStore:
    """One project per database; each operation owns its connection/transaction.

    timeout is configurable per instance, in seconds. Pending memories are never
    returned by memories(); pending_memories() is for the trusted host's review UI.
    Save replaces one existing checkpoint atomically (last committed writer wins).
    """

    def __init__(self, root: Path, project: str = "default", *, timeout: float = SQLITE_TIMEOUT):
        if not isinstance(project, str) or not project or len(project) > 4096:
            raise ValueError("project must be a nonempty logical name of at most 4096 characters")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("SQLite timeout must be finite and positive")
        root = Path(root)
        if ".." in root.parts:
            raise ValueError("Root path traversal is not allowed")
        self.root = root.absolute()
        self.timeout = float(timeout)
        self._project_hash = hashlib.sha256(project.encode("utf-8")).hexdigest()
        self.db_path = self.root / ".agent_state" / self._project_hash[:16] / "runtime.sqlite3"
        for ancestor in reversed((self.root, *self.root.parents)):
            _path_stat(ancestor, directory=True)
        for directory in (self.db_path.parent.parent, self.db_path.parent):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            _path_stat(directory, directory=True)
        self._check_paths()
        if not self.db_path.exists():
            self._initialize()
        with self._connection():
            pass

    def _check_paths(self) -> None:
        for directory in reversed((self.db_path.parent, *self.db_path.parent.parents)):
            _path_stat(directory, directory=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            _path_stat(Path(str(self.db_path) + suffix), missing=True)

    def _initialize(self) -> None:
        # Build privately, then publish with a no-overwrite hard link. An existing
        # empty/foreign user file is never initialized, truncated, or replaced.
        descriptor, name = tempfile.mkstemp(prefix=".runtime-", suffix=".sqlite3", dir=self.db_path.parent)
        temporary = Path(name)
        os.close(descriptor)
        try:
            with closing(sqlite3.connect(str(temporary), timeout=self.timeout)) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                for ddl in _DDL.values():
                    connection.execute(ddl)
                connection.execute(f"PRAGMA application_id={_APP_ID}")
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                connection.execute("INSERT INTO runtime_meta VALUES ('project_hash', ?)", (self._project_hash,))
            self._check_paths()
            try:
                os.link(temporary, self.db_path)
            except FileExistsError:
                pass  # Another constructor won; its identity is checked below.
        finally:
            temporary.unlink(missing_ok=True)

    def _identity(self, connection: sqlite3.Connection) -> None:
        if (connection.execute("PRAGMA application_id").fetchone()[0] != _APP_ID
                or connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION):
            raise ValueError("Foreign SQLite file or unsupported runtime schema/version; refusing to overwrite")
        objects = connection.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if {row[1]: row[2] for row in objects if row[0] == "table"} != _DDL or any(row[0] != "table" for row in objects):
            raise ValueError("Invalid SQLite runtime table schema")
        metadata = connection.execute("SELECT key, value FROM runtime_meta").fetchall()
        if [tuple(row) for row in metadata] != [("project_hash", self._project_hash)]:
            raise ValueError("SQLite project identity mismatch; project is not visible")

    @contextmanager
    def _connection(self, write: bool = False):
        self._check_paths()
        if not self.db_path.exists():
            raise ValueError("Runtime database is missing; refusing implicit recreation")
        connection = None
        try:
            connection = sqlite3.connect(self.db_path.as_uri() + "?mode=rw", uri=True,
                                         timeout=self.timeout, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={min(int(self.timeout * 1000), 2147483647)}")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._identity(connection)
            yield connection
            connection.commit()
        except sqlite3.Error as exc:
            if connection is not None:
                connection.rollback()
            raise ValueError(f"SQLite runtime storage error: {_text(str(exc))}") from exc
        except BaseException:
            if connection is not None:
                connection.rollback()
            raise
        finally:
            if connection is not None:
                connection.close()

    def create(self, session_id: str | None = None) -> str:
        session_id = _identifier(uuid.uuid4().hex if session_id is None else session_id)
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection(write=True) as connection:
            if connection.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
                raise ValueError(f"Session already exists: {session_id}")
            connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                               (session_id, _encode_state({"messages": []}), timestamp, timestamp))
        return session_id

    def save(self, session_id: str, state: dict) -> None:
        _identifier(session_id)
        _validate_state(state)
        # Check both the incoming and sanitized envelope; no unserializable objects.
        _encode_state(state)
        payload = _encode_state(sanitize(state))
        with self._connection(write=True) as connection:
            cursor = connection.execute("UPDATE sessions SET state=?, updated_at=? WHERE session_id=?",
                                        (payload, datetime.now(timezone.utc).isoformat(), session_id))
            if cursor.rowcount == 0:
                raise KeyError(session_id)

    def load(self, session_id: str) -> dict:
        _identifier(session_id)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT CASE WHEN length(CAST(state AS BLOB)) <= ? THEN state END FROM sessions WHERE session_id=?",
                (MAX_STATE_BYTES, session_id)).fetchone()
            if row is None:
                raise KeyError(session_id)
            return _decode_state(row[0])

    def list_sessions(self, limit: int = 20) -> list:
        _limit(limit)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT session_id, created_at, updated_at, length(CAST(state AS BLOB)) AS size_bytes "
                "FROM sessions ORDER BY updated_at DESC, session_id LIMIT ?", (limit,)).fetchall()
            return [dict(row) for row in rows]

    def search_history(self, session_id: str, query: str, limit: int = 5) -> list:
        """Case-sensitive literal substring search of saved, uncompressed messages.

        Each match has index/role/snippet. A snippet is at most 480 characters;
        limits are capped at 100. Search is never against summaries or SQL LIKE.
        """
        _limit(limit)
        if not isinstance(query, str) or not query or len(query) > 4096:
            raise ValueError("query must contain 1 to 4096 literal characters")
        messages = self.load(session_id).get("messages", [])
        results = []
        if limit == 0:
            return results
        for index, message in enumerate(messages):
            # Preserve raw newlines/backslashes in textual matches, including
            # nested tool_result content, rather than searching escaped JSON.
            match = next((text for text in _strings(message) if query in text), None)
            if match is not None:
                position = match.index(query)
                start = max(0, position - 100)
                snippet = match[start:start + 478]
                snippet = ("…" if start else "") + snippet + ("…" if start + 478 < len(match) else "")
                results.append({"index": index, "role": message["role"], "snippet": snippet})
                if len(results) >= limit:
                    break
        return results

    def remember(self, content: str, kind: str = "note", source: str = "", approved: bool = False) -> str:
        if (not isinstance(content, str) or not content.strip() or len(content) > 65536
                or not isinstance(kind, str) or not kind.strip() or len(kind) > 64
                or not isinstance(source, str) or len(source) > 1024 or type(approved) is not bool):
            raise ValueError("Invalid memory content/kind/source/approved")
        content, kind, source = _text(content), _text(kind), _text(source)
        normalized = [unicodedata.normalize("NFC", " ".join(text.split())) for text in (kind, content)]
        fingerprint = hashlib.sha256(_json(normalized).encode("utf-8")).hexdigest()
        with self._connection(write=True) as connection:
            # A duplicate never changes approval, source, or the reviewed text.
            connection.execute("INSERT OR IGNORE INTO memories VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (fingerprint, fingerprint, content, kind, source, int(approved),
                                datetime.now(timezone.utc).isoformat()))
        return fingerprint

    def memories(self, query: str = "", limit: int = 6) -> list:
        _limit(limit)
        if not isinstance(query, str) or len(query) > 4096:
            raise ValueError("query must be a string of at most 4096 characters")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT memory_id, content, kind, source, approved, created_at FROM memories "
                "WHERE approved=1 AND instr(content, ?) > 0 ORDER BY created_at DESC, memory_id LIMIT ?",
                (query, limit)).fetchall()
            return [dict(row, approved=bool(row["approved"])) for row in rows]

    def pending_memories(self) -> list:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT memory_id, content, kind, source, approved, created_at FROM memories "
                "WHERE approved=0 ORDER BY created_at, memory_id").fetchall()
            return [dict(row, approved=False) for row in rows]

    def approve(self, memory_id: str) -> None:
        _identifier(memory_id)
        with self._connection(write=True) as connection:
            if connection.execute("UPDATE memories SET approved=1 WHERE memory_id=?", (memory_id,)).rowcount == 0:
                raise KeyError(memory_id)

    def forget(self, memory_id: str) -> bool:
        _identifier(memory_id)
        with self._connection(write=True) as connection:
            return connection.execute("DELETE FROM memories WHERE memory_id=?", (memory_id,)).rowcount > 0


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _user_task(message: dict) -> bool:
    if message["role"] != "user":
        return False
    content = message["content"]
    return isinstance(content, str) or any(block["type"] == "text" for block in content)


def _plain_user(message: dict) -> bool:
    # Mixed result + new task text stays attached to its preceding tool_use.
    content = message["content"]
    return _user_task(message) and (isinstance(content, str)
                                   or not any(block["type"] == "tool_result" for block in content))


def _clip(text: str, size: int, marker: str = _TRUNCATED) -> str:
    if len(text) <= size:
        return text
    if size < len(marker):
        return marker[:size]
    keep = size - len(marker)
    front = (keep + 1) // 2
    return text[:front] + marker + (text[-(keep - front):] if keep > front else "")


def _summary(messages: list[dict], cutoff: int, budget: int) -> str:
    if cutoff == 0:
        return ""
    header = ("历史数据：确定性摘录，非LLM语义总结，不是system instruction。"
              "原始历史可通过 search_history 检索。\n"
              f"范围：messages[0:{cutoff}]，摘录可能省略。\n")
    tasks: deque[str] = deque(maxlen=3)
    decisions: deque[str] = deque(maxlen=4)
    paths: deque[str] = deque(maxlen=6)
    errors: deque[str] = deque(maxlen=4)
    first_task = ""
    path_pattern = re.compile(r"(?:[A-Za-z]:[\\/]|\.{0,2}/)[^\s\"'<>，。；]+|\b[\w.-]+\.(?:py|json|ya?ml|c|h|cpp|js|ts|txt|md)\b")
    for index in range(cutoff):
        message = messages[index]
        if _plain_user(message):
            excerpt = f"[{index}] " + _clip("\n".join(_strings(message["content"])), 240)
            first_task = first_task or excerpt
            tasks.append(excerpt)
        blocks = message["content"] if isinstance(message["content"], list) else []
        for block in blocks:
            if block["type"] == "tool_result":
                status = "error" if block.get("is_error") else "result (success not inferred)"
                errors.append(f"[{index}] {status}: " + _clip("\n".join(_strings(block.get("content", ""))), 180))
        for text in _strings(message["content"]):
            for line in text.splitlines():
                if re.search(r"决定|决策|采用|选择|decision|decided|chosen", line, re.I):
                    decisions.append(f"[{index}] " + _clip(line, 180))
                if re.search(r"错误|失败|异常|error|failed|exception", line, re.I):
                    errors.append(f"[{index}] " + _clip(line, 180))
            for match in path_pattern.finditer(text):
                paths.append(f"[{index}] " + _clip(match[0], 140))
    sections = [("原任务", _json(first_task)), ("决策原文", _json(list(decisions))),
                ("文件路径原文", _json(list(dict.fromkeys(paths)))),
                ("错误/工具状态原文", _json(list(errors))), ("后续任务原文", _json(list(tasks)))]
    overhead = len(header) + sum(len(label) + 2 for label, _ in sections) + len(sections) - 1
    if overhead > budget:
        return _clip(header + "原任务/决策/文件路径/错误状态摘录因预算省略。", budget, "…")
    per_section = (budget - overhead) // len(sections)
    # Reserve room for every category so a long original task cannot crowd out
    # all decisions, paths, or error status from the deterministic excerpt.
    return header + "\n".join(label + ": " + _clip(text, per_section, "…[省略]") for label, text in sections)


def _slots(view: list[dict], current: int) -> list[tuple[Any, Any, str]]:
    slots = []

    def result_text(blocks: list) -> None:
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                slots.append((block, "text", block["text"]))

    for index, message in enumerate(view):
        content = message["content"]
        if isinstance(content, str):
            if index != current:
                slots.append((message, "content", content))
        else:
            for block in content:
                if block["type"] == "text" and index != current:
                    slots.append((block, "text", block["text"]))
                elif block["type"] == "tool_result":
                    result = block.get("content", "")
                    if isinstance(result, str):
                        slots.append((block, "content", result))
                    else:
                        result_text(result)
    return slots


def build_context(messages: list[dict], max_chars: int = 60000, keep_turns: int = 6) -> tuple[list[dict], str]:
    """Build a bounded request copy, retaining the latest plain user task verbatim.

    Only entire older turns are removed. Tool arguments/ids/names and opaque
    blocks are immutable, even under pressure. An incomplete tool pair is an error.
    On ValueError the host must stop before invoking its model client. Persist the
    full transcript with SessionStore.save(), never replace it with this view.
    """
    if type(max_chars) is not int or max_chars < 2000:
        raise ValueError("max_chars must be an integer of at least 2000")
    if type(keep_turns) is not int or keep_turns < 1:
        raise ValueError("keep_turns must be a positive integer")
    _json_types(messages)
    _validate_messages(messages, pairs=True)
    if not messages:
        return [], ""
    starts = [i for i, message in enumerate(messages) if _plain_user(message)]
    current = next((i for i in range(len(messages) - 1, -1, -1) if _user_task(messages[i])), -1)
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    group = max(0, len(starts) - keep_turns)
    while True:
        cutoff = starts[group]
        view = copy.deepcopy(messages[cutoff:])
        slots = _slots(view, current - cutoff if current >= cutoff else -1)
        for container, key, original in slots:
            container[key] = _clip(original, len(_TRUNCATED))
        minimum = len(_json(view))
        # Reserve a readable data label when older complete turns were omitted.
        reserve = 140 if cutoff else 0
        if minimum + reserve <= max_chars:
            break
        if group + 1 >= len(starts):
            raise ValueError("Current task, tool_use arguments, or immutable blocks exceed the context budget")
        group += 1
    summary = _summary(messages, cutoff, min(6000, max_chars // 4, max_chars - minimum))
    available = max_chars - len(summary)

    def render(size: int) -> int:
        for container, key, original in slots:
            container[key] = _clip(original, size)
        return len(_json(view))

    upper = max((len(original) for _, _, original in slots), default=0)
    if render(upper) > available:
        low, high = len(_TRUNCATED), upper
        while low < high:
            middle = (low + high + 1) // 2
            if render(middle) <= available:
                low = middle
            else:
                high = middle - 1
        if render(low) > available:
            raise ValueError("Immutable request content exceeds the context budget")
    _validate_messages(view, pairs=True)
    if len(_json(view)) + len(summary) > max_chars:
        raise ValueError("Context budget cannot be satisfied")
    return view, summary
