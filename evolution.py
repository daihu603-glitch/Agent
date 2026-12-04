"""Human-reviewed lessons and isolated, offline behavior regression checks.

The SDK fixture supplies inference only. Passing these checks says nothing about
real model quality, devices, deployment, or customer acceptance.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCOPE = "OFFLINE_BEHAVIOR_REGRESSION_NOT_MODEL_QUALITY_OR_DEVICE_ACCEPTANCE"
_REDACTED = "***REDACTED***"
MAX_RECENT_RUNS = 200
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_RUN_BYTES = 256 * 1024
MAX_LESSONS = 1000
JOURNAL_LOCK_TIMEOUT = 10.0
_TRUNCATED_DETAILS = "\n[TRUNCATED: evolution journal size limit]"
_SECRET_NAME = r"(?:api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret|password|passwd|secret|(?:access[_-]?|refresh[_-]?)?token|authorization|credentials?)"
_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w-])([\"']?" + _SECRET_NAME + r"[\"']?\s*[:=]\s*)"
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)'''
)


def _safe(value):
    # Lazy imports keep agent -> tools_runtime -> evolution free of import cycles.
    from runtime_support import redact_data, redact_secrets

    def visit(item):
        if isinstance(item, dict):
            return {redact_secrets(str(key)): visit(nested) for key, nested in item.items()}
        if isinstance(item, (list, tuple)):
            return [visit(nested) for nested in item]
        if isinstance(item, Path):
            item = str(item)
        if isinstance(item, str):
            text = redact_secrets(item.replace("\r\n", "\n"))
            text = re.sub(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)",
                          _REDACTED, text, flags=re.S)
            text = _ASSIGNMENT.sub(lambda match: match[1] + '"' + _REDACTED + '"', text)
            text = re.sub(r"(?i)\bBearer\s+[^\s\"'<>]+", "Bearer " + _REDACTED, text)
            text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", _REDACTED, text)
            text = re.sub(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@]+:[^\s/@]+@",
                          r"\1" + _REDACTED + "@", text)
            return text
        return item

    return visit(redact_data(value))


def _write_json(path: Path, value) -> None:
    from runtime_support import atomic_write
    atomic_write(path, json.dumps(_safe(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _project_key(project: str) -> str:
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project must be a nonempty string")
    return hashlib.sha256(project.encode("utf-8")).hexdigest()[:24]


def _token_counts(usage: dict) -> dict:
    counts = {str(key): value for key, value in usage.items()
              if str(key).endswith("_tokens") and type(value) is int and value >= 0}
    counts.setdefault("input_tokens", 0)
    counts.setdefault("output_tokens", 0)
    counts.setdefault("total_tokens", counts["input_tokens"] + counts["output_tokens"])
    return counts


def _journal_size(value) -> int:
    return len((json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))


def _storage_path(path: Path, *, directory=False, missing=False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return
        raise ValueError(f"Missing evolution storage path: {path}") from None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Symlink/reparse evolution path rejected: {path}")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError(f"Invalid evolution storage path: {path}")


def _exclusive_json(path: Path, value) -> None:
    """Publish complete, flushed JSON without ever replacing existing history."""
    _storage_path(path, missing=True)
    descriptor, name = tempfile.mkstemp(prefix=".evolution-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    os.close(descriptor)
    try:
        _write_json(temporary, value)
        _storage_path(path, missing=True)
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _empty_totals() -> dict:
    return {"run_count": 0, "failed_run_count": 0, "status_counts": {}, "error_codes": [], "usage": {}}


def _code_counts(failures: list) -> list:
    return [{"error_code": code, "count": count}
            for code, count in sorted(Counter(failure["error_code"] for failure in failures).items())]


def _add_total(totals: dict, run: dict) -> None:
    totals["run_count"] += 1
    totals["failed_run_count"] += int(run["needs_review"])
    for key, counts in (("status_counts", {run["status"]: 1}), ("usage", run["usage"])):
        for name, count in counts.items():
            totals[key][name] = totals[key].get(name, 0) + count
    # Codes are values: using AUTHORIZATION_REQUIRED as a JSON key would make
    # the shared redactor mistake its count for a credential.
    codes = Counter({item["error_code"]: item["count"] for item in totals["error_codes"]})
    codes.update({item["error_code"]: item["count"]
                  for item in run.get("error_code_counts", _code_counts(run["failed_tools"]))})
    totals["error_codes"] = [{"error_code": code, "count": count} for code, count in sorted(codes.items())]


def _bounded_run(run: dict) -> dict:
    """Keep ordinary evidence verbatim, explicitly mark unusually large records."""
    # Reserve space for the memory id assigned after candidate deduplication.
    maximum = MAX_RUN_BYTES - 128
    if _journal_size(run) <= maximum:
        return run
    run = {**run, "evidence_truncated": True}
    for budget in (MAX_RUN_BYTES // 2, MAX_RUN_BYTES // 8, 500, 0):
        run["task"] = run["task"][:max(budget, 1000)]
        run["failed_tools"] = [
            {**failure, "details": str(failure["details"])[:budget] + _TRUNCATED_DETAILS,
             "details_truncated": True} for failure in run["failed_tools"]]
        if _journal_size(run) <= maximum:
            return run
    # The exact error-code counts survive even when the number of tools is huge.
    while len(run["failed_tools"]) > 1 and _journal_size(run) > maximum:
        run["failed_tools"] = run["failed_tools"][:len(run["failed_tools"]) // 2]
    if _journal_size(run) > maximum:
        raise ValueError("Evolution run metadata exceeds size limit")
    return run


class EvolutionJournal:
    """JSON observations guarded by a bounded, process-wide project file lock.

    SessionStore owns memory approval. Immutable fingerprint receipts survive
    cache eviction, approval and rejection; archives are never read for review.
    """

    def __init__(self, root: Path, project: str = "default"):
        from session_runtime import SessionStore
        root = Path(root)
        if ".." in root.parts:
            raise ValueError("Root path traversal is not allowed")
        self.root = root.absolute()
        self.project = project
        self.path = self.root / ".agent_evolution" / _project_key(project) / "runs.json"
        self.lock_path = self.path.with_name("journal.lock")
        self._check_paths(create=True)
        self.store = SessionStore(root, project)

    def _check_paths(self, *, create=False) -> None:
        for ancestor in reversed((self.root, *self.root.parents)):
            _storage_path(ancestor, directory=True)
        for directory in (self.path.parent.parent, self.path.parent, self.path.parent / "fingerprints"):
            if create:
                try:
                    directory.mkdir(mode=0o700)
                except FileExistsError:
                    pass
            _storage_path(directory, directory=True)
        for path in (self.path, self.lock_path):
            _storage_path(path, missing=True)

    @contextmanager
    def _locked(self):
        self._check_paths()
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        acquired = False
        try:
            info = os.fstat(descriptor)
            _storage_path(self.lock_path)
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, self.lock_path.stat()):
                raise ValueError("Evolution lock path changed")
            deadline = time.monotonic() + JOURNAL_LOCK_TIMEOUT
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out acquiring evolution project lock") from error
                    time.sleep(min(0.01, remaining))
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            self._check_paths()
            yield
        finally:
            try:
                if acquired:
                    if os.name == "nt":
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _read(self) -> dict:
        _storage_path(self.path, missing=True)
        if not self.path.exists():
            return {"schema_version": 2, "runs": [], "lessons": {}, "totals": _empty_totals(), "recent": []}
        def unique(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("Duplicate evolution JSON key")
                result[key] = value
            return result
        data = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite evolution JSON")))
        invalid = "invalid evolution journal; refusing to overwrite observations"
        if (not isinstance(data, dict) or data.get("schema_version") not in (1, 2)
                or not isinstance(data.get("runs"), list) or not isinstance(data.get("lessons"), dict)):
            raise ValueError(invalid)
        for fingerprint, lesson_id in data["lessons"].items():
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or not isinstance(lesson_id, str) or not lesson_id:
                raise ValueError(invalid)
        for run in data["runs"]:
            if (not isinstance(run, dict) or not isinstance(run.get("status"), str)
                    or type(run.get("needs_review")) is not bool or not isinstance(run.get("usage"), dict)
                    or not isinstance(run.get("failed_tools"), list)
                    or any(type(value) is not int or value < 0 for value in run["usage"].values())
                    or any(not isinstance(failure, dict) or not isinstance(failure.get("error_code"), str)
                           for failure in run["failed_tools"])):
                raise ValueError(invalid)
        if data["schema_version"] == 1:
            data["totals"] = _empty_totals()
            for run in data["runs"]:
                _add_total(data["totals"], run)
            data["recent"] = [run["needs_review"] for run in data["runs"][-20:]]
            data["schema_version"] = 2
        totals = data.get("totals")
        if (not isinstance(totals, dict) or set(totals) != set(_empty_totals())
                or any(type(totals[key]) is not int or totals[key] < 0 for key in ("run_count", "failed_run_count"))
                or totals["failed_run_count"] > totals["run_count"] or totals["run_count"] < len(data["runs"])
                or any(not isinstance(totals[key], dict)
                       or any(type(value) is not int or value < 0 for value in totals[key].values())
                       for key in ("usage", "status_counts"))
                or not isinstance(totals["error_codes"], list)
                or any(not isinstance(item, dict) or not isinstance(item.get("error_code"), str)
                       or type(item.get("count")) is not int or item["count"] < 0 for item in totals["error_codes"])
                or sum(totals["status_counts"].values()) != totals["run_count"]
                or not isinstance(data.get("recent"), list) or len(data["recent"]) != min(20, totals["run_count"])
                or any(type(value) is not bool for value in data["recent"])):
            raise ValueError(invalid)
        return data

    def _receipt(self, fingerprint: str, lesson_id=None):
        path = self.path.parent / "fingerprints" / (fingerprint + ".json")
        _storage_path(path, missing=True)
        if path.exists():
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(receipt, dict) or set(receipt) != {"lesson_id"}
                    or not isinstance(receipt["lesson_id"], str) or not receipt["lesson_id"]
                    or (lesson_id is not None and receipt["lesson_id"] != lesson_id)):
                raise ValueError("Invalid evolution fingerprint receipt")
            return receipt["lesson_id"]
        if lesson_id is not None:
            _exclusive_json(path, {"lesson_id": lesson_id})
        return lesson_id

    def _roll(self, data: dict) -> None:
        while len(data["lessons"]) > MAX_LESSONS:
            fingerprint = next(iter(data["lessons"]))
            self._receipt(fingerprint, data["lessons"].pop(fingerprint))
        if MAX_RECENT_RUNS < 1:
            raise ValueError("MAX_RECENT_RUNS must be positive")
        runs = data["runs"]
        removed = []
        # Archive the full previous window once full; retain the incoming run.
        if len(runs) > MAX_RECENT_RUNS or (len(runs) > 1 and _journal_size(data) > MAX_JOURNAL_BYTES):
            removed, runs[:] = runs[:-1], runs[-1:]
        if _journal_size(data) > MAX_JOURNAL_BYTES:
            raise ValueError("Evolution journal metadata exceeds size limit")
        # Legacy journals may need several bounded chunks during their first write.
        removed = [_bounded_run(run) for run in removed]
        while removed:
            chunk = []
            while removed and len(chunk) < MAX_RECENT_RUNS:
                candidate = {"schema_version": 1, "runs": chunk + [removed[0]]}
                if _journal_size(candidate) > MAX_JOURNAL_BYTES:
                    if not chunk:
                        raise ValueError("Evolution archive record exceeds size limit")
                    break
                chunk.append(removed.pop(0))
            payload = {"schema_version": 1, "runs": chunk}
            digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            for attempt in range(10):
                suffix = "" if attempt == 0 else "-" + str(attempt)
                archive = self.path.with_name("runs-" + digest + suffix + ".json")
                self._check_paths()
                try:
                    _exclusive_json(archive, payload)
                    break
                except FileExistsError:
                    _storage_path(archive)
                    try:
                        existing = json.loads(archive.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeError):
                        continue
                    if existing == payload:
                        # A crash after archive publication but before runs.json
                        # replacement must reuse the same chunk on the next write.
                        break
            else:
                raise FileExistsError("Could not allocate an immutable evolution archive")

    def record(self, task: str, status: str, tool_calls: list, usage: dict) -> dict:
        if not isinstance(task, str) or not isinstance(status, str):
            raise TypeError("task and status must be strings")
        if not isinstance(tool_calls, list) or not isinstance(usage, dict):
            raise TypeError("tool_calls must be a list and usage must be a dict")
        failures = []
        for index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            if call.get("success") is False or call.get("status") in {"failed", "denied", "error", "cancelled", "timeout"}:
                failures.append({"index": index, "name": str(call.get("name", "unknown")),
                                 "status": str(call.get("status", "failed")),
                                 "error_code": str(call.get("error_code") or "UNSPECIFIED_TOOL_FAILURE"),
                                 "details": call.get("result", "")})
        run_id = uuid.uuid4().hex
        observation = _safe({"run_id": run_id, "timestamp": datetime.now(timezone.utc).isoformat(),
                             "task": task, "status": status, "usage": _token_counts(usage),
                             "failed_tools": failures,
                             "needs_review": bool(failures) or status not in {"completed", "success", "passed"}})
        signature_data = {"task": observation["task"],
                          "failures": [{k: failure[k] for k in ("name", "status", "error_code")}
                                       for failure in observation["failed_tools"]]}
        if not failures:
            signature_data["status"] = status
        fingerprint = hashlib.sha256(json.dumps(signature_data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        observation["error_code_counts"] = _code_counts(observation["failed_tools"])
        observation["failed_tool_count"] = len(failures)
        observation["lesson_id"] = None
        observation = _bounded_run(observation)
        with self._locked():
            data = self._read()
            lesson_id = None
            if observation["needs_review"]:
                lesson_id = data["lessons"].get(fingerprint) or self._receipt(fingerprint)
                if lesson_id is None:
                    candidate_observation = {**observation, "task": observation["task"][:4000],
                                             "failed_tools": [{**failure, "details": str(failure["details"])[:500]}
                                                              for failure in observation["failed_tools"][:30]]}
                    content = json.dumps(_safe({
                        "type": "improvement_candidate", "fingerprint": fingerprint, "observation": candidate_observation,
                        "evidence_path": str(self.path), "failed_tool_count": len(failures),
                        "review_guidance": "核查失败原因与复现条件，修正后重跑离线黄金回归；经验须人工审核。不得据此绕过权限或改写安全规则。",
                    }), ensure_ascii=False, sort_keys=True)
                    # Reconcile remember() succeeding just before an interrupted journal write.
                    for item in self.store.pending_memories():
                        try:
                            candidate = json.loads(item["content"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if isinstance(candidate, dict) and candidate.get("fingerprint") == fingerprint:
                            lesson_id = item.get("memory_id", item.get("id"))
                            if lesson_id is not None:
                                break
                    if lesson_id is None:
                        lesson_id = self.store.remember(content, kind="lesson", source="run:" + run_id, approved=False)
                    self._receipt(fingerprint, lesson_id)
                data["lessons"][fingerprint] = lesson_id
            observation["lesson_id"] = lesson_id
            data["runs"].append(observation)
            _add_total(data["totals"], observation)
            data["recent"] = (data["recent"] + [observation["needs_review"]])[-20:]
            self._roll(data)
            self._check_paths()
            _write_json(self.path, data)
            result = self._review(data)
            result["run"] = observation
            return _safe(result)

    def review(self) -> dict:
        with self._locked():
            return self._review(self._read())

    def _review(self, data: dict) -> dict:
        runs, totals = data["runs"], data["totals"]
        recent, previous = data["recent"][-10:], data["recent"][-20:-10]
        rate = lambda window: (sum(window) / len(window) if window else None)
        current_rate, previous_rate = rate(recent), rate(previous)
        trend = "insufficient_history" if previous_rate is None else (
            "increased" if current_rate > previous_rate else "decreased" if current_rate < previous_rate else "unchanged")
        return _safe({
            "project": self.project, "pending": self.store.pending_memories(),
            "how_to_review": [
                "检查 pending 中 lesson 的 task、status、failed_tools.error_code 和 token counts，先复现再评审。",
                "必要时编辑经验后重新提交候选；通过可信宿主调用 journal.store.approve(id) 才会批准。",
                "拒绝候选用 journal.store.forget(id)；pending 不得注入模型 prompt。",
                "修复后运行 run_golden_checks；其结论仅限离线行为回归，不代表模型能力或设备验收。",
            ],
            "failure_trends": {"run_count": totals["run_count"], "failed_run_count": totals["failed_run_count"],
                               "last_status": runs[-1]["status"] if runs else "idle", "status_counts": totals["status_counts"],
                               "error_codes": totals["error_codes"],
                               "recent_failure_rate": current_rate, "previous_failure_rate": previous_rate, "trend": trend,
                               "recent_run_count": len(data["recent"]), "retained_run_count": len(runs),
                               "archived_run_count": totals["run_count"] - len(runs), "usage": totals["usage"]},
        })


class _FixtureSDK:
    """Scripted inference, with real Agent.run and real tool execution."""

    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.messages = self

    def create(self, **request):
        self.requests.append(json.loads(json.dumps(request)))
        return next(self.replies)


def _text_reply(text="fixture complete"):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2}}


def _check_allowlist(root: Path) -> dict:
    import tools
    from execution_policy import authorization_scope
    check = unittest.TestCase()
    target = root / "allowlist-must-not-exist.txt"
    with authorization_scope(None):
        outcome = tools.execute_tool("write_file", {"path": target.name, "content": "forbidden"}, {"calculator"})
    check.assertIs(outcome.success, False)
    check.assertEqual((outcome.status, outcome.error_code), ("denied", "ALLOWLIST_DENIED"))
    check.assertFalse((tools.WORKSPACE / target.name).exists())
    check.assertEqual({item["name"] for item in tools.schemas({"calculator"})}, {"calculator"})
    return {"error_code": outcome.error_code, "forbidden_file_created": False}


def _check_command_authorization(root: Path) -> dict:
    import tools
    import tools_development
    from execution_policy import authorization_scope
    from unittest.mock import patch
    check = unittest.TestCase()
    tools.register_project_root(str(root), "golden")
    with authorization_scope(None), patch.object(tools_development, "_run", side_effect=AssertionError("command execution reached")) as command:
        outcome = tools.execute_tool("run_project_command", {"root": "golden", "argv": [sys.executable, "-c", "raise SystemExit(91)"]}, {"run_project_command"})
    check.assertIs(outcome.success, False)
    check.assertEqual((outcome.status, outcome.error_code), ("denied", "AUTHORIZATION_REQUIRED"))
    command.assert_not_called()
    return {"error_code": outcome.error_code, "command_executed": False}


def _check_calculator(root: Path) -> dict:
    from agent import Agent
    check = unittest.TestCase()
    sdk = _FixtureSDK([
        {"content": [{"type": "tool_use", "id": "golden-calc-1", "name": "calculator", "input": {"expression": "(7+5)*3"}}],
         "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 4}}, _text_reply("36")])
    runner = Agent(client=sdk, model="offline-fixture", provider="anthropic", verbose=False,
                   allowed_tools={"calculator"}, max_steps=3)
    check.assertEqual(runner.run("Compute (7+5)*3 using calculator"), "36")
    check.assertEqual(runner.last_status, "completed")
    check.assertEqual(len(sdk.requests), 2)
    check.assertEqual(len(runner.tool_calls), 1)
    call = runner.tool_calls[0]
    check.assertIs(call["success"], True)
    check.assertEqual((call["name"], call["result"]), ("calculator", "36"))
    results = sdk.requests[1]["messages"][-1]["content"]
    check.assertEqual(results, [{"type": "tool_result", "tool_use_id": "golden-calc-1", "content": "36", "is_error": False}])
    check.assertEqual(runner.usage["input_tokens"], 8)
    check.assertEqual(runner.usage["output_tokens"], 6)
    return {"actual_tool_result": call["result"], "sdk_requests": 2, "usage": runner.usage,
            "inference": "scripted SDK fixture, no real model"}


def _check_skills(root: Path) -> dict:
    import tools
    import tools_skills
    import capability_hub
    from execution_policy import authorization_scope
    check = unittest.TestCase()
    folder = root / "skills" / "golden-offline"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: golden-offline\ndescription: golden fixture skill\n---\nGOLDEN_SKILL_BODY_4721\n", encoding="utf-8")
    capability_hub._catalog = capability_hub.SkillsCatalog([root / "skills"])
    with authorization_scope(lambda operation: operation["tool"] in {"search_skills", "load_skill"}):
        found = tools.execute_tool("search_skills", {"query": "golden fixture"}, {"search_skills", "load_skill"})
        check.assertIs(found.success, True, f"search_skills: {found.error_code}: {found.content}")
        items = json.loads(found.content)["skills"]
        check.assertEqual(len(items), 1)
        check.assertNotIn("content", items[0])
        loaded = tools.execute_tool("load_skill", {"skill_id": items[0]["id"]}, {"search_skills", "load_skill"})
    check.assertIs(loaded.success, True)
    payload = json.loads(loaded.content)
    check.assertIn("GOLDEN_SKILL_BODY_4721", payload["content"])
    check.assertEqual(payload["id"], items[0]["id"])
    check.assertEqual(payload["kind"], "instruction")
    check.assertIs(payload["runtime_available"], False)
    return {"search_count": len(items), "loaded_same_id": True, "runtime_available": False}


def _check_context(root: Path) -> dict:
    # Session runtime is supplied separately; the concrete API is resolved lazily.
    from session_runtime import build_context
    check = unittest.TestCase()
    messages = []
    for index in range(12):
        messages.extend([
            {"role": "user", "content": f"old turn {index} " + "x" * 600},
            {"role": "assistant", "content": [{"type": "tool_use", "id": f"pair-{index}", "name": "calculator", "input": {"expression": "2+2"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"pair-{index}", "content": "4"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "4"}]},
        ])
    original = json.dumps(messages)
    compressed, summary = build_context(messages, max_chars=2400, keep_turns=2)
    check.assertLess(len(json.dumps(compressed)) + len(summary), len(original))
    check.assertLessEqual(len(json.dumps(compressed, ensure_ascii=False)) + len(summary), 2400)
    check.assertEqual(json.dumps(messages), original, "compaction must preserve the full transcript")
    check.assertTrue(summary)
    uses, results, pending = [], [], set()
    for message in compressed:
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        calls = [block for block in blocks if block.get("type") == "tool_use"]
        resolved = [block["tool_use_id"] for block in blocks if block.get("type") == "tool_result"]
        check.assertEqual(set(resolved), pending, "tool results must immediately resolve the previous assistant call")
        pending = {block["id"] for block in calls}
        for block in calls:
            check.assertEqual((block["name"], block["input"]), ("calculator", {"expression": "2+2"}))
        uses.extend(block["id"] for block in calls)
        results.extend(resolved)
    check.assertFalse(pending)
    check.assertIn(messages[-4], compressed, "the latest user task must survive compaction verbatim")
    check.assertTrue(uses, "fixture must retain at least one actual tool pair")
    check.assertEqual(uses, results)
    check.assertEqual(len(uses), len(set(uses)))
    return {"original_messages": len(messages), "compacted_messages": len(compressed), "retained_tool_pairs": len(uses)}


def _check_session(root: Path) -> dict:
    from session_runtime import SessionStore
    check = unittest.TestCase()
    secret = "golden-session-key-9c85018"
    os.environ["GOLDEN_API_KEY"] = secret
    store = SessionStore(root, "golden")
    messages = [{"role": "user", "content": "remember fixture " + secret + " api_key=unconfigured-fixture-key-6401"},
                {"role": "assistant", "content": [{"type": "text", "text": "safe answer"}]}]
    session_id = store.create()
    store.save(session_id, {"messages": messages, "usage": {"input_tokens": 7, "output_tokens": 2}, "status": "completed"})
    restored = SessionStore(root, "golden").load(session_id)
    check.assertEqual(restored["status"], "completed")
    check.assertEqual(restored["usage"]["input_tokens"], 7)
    check.assertEqual(restored["messages"][1], messages[1])
    check.assertNotIn(secret, json.dumps(restored))
    check.assertNotIn("unconfigured-fixture-key-6401", json.dumps(restored))
    check.assertIn("remember fixture", restored["messages"][0]["content"])
    for path in root.rglob("*"):
        if path.is_file():
            persistent = path.read_bytes()
            check.assertNotIn(secret.encode(), persistent, "credential present in persistent bytes")
            check.assertNotIn(b"unconfigured-fixture-key-6401", persistent, "unconfigured key present in persistent bytes")
    return {"restored_messages": len(restored["messages"]), "last_status": restored["status"], "persistent_key_redacted": True}


def _check_pending(root: Path) -> dict:
    from agent import Agent
    from session_runtime import SessionStore
    check = unittest.TestCase()
    store = SessionStore(root, "golden")
    marker = "PENDING_LESSON_MUST_NEVER_ENTER_PROMPT_3896"
    approved_marker = "APPROVED_NOTE_CONTEXT_9408"
    lesson_id = store.remember(marker, kind="lesson", source="golden", approved=False)
    store.remember(approved_marker, kind="note", source="golden", approved=True)
    check.assertIn(lesson_id, [item["memory_id"] for item in store.pending_memories()])
    check.assertNotIn(marker, json.dumps(store.memories()))
    sdk = _FixtureSDK([_text_reply()])
    runner = Agent(client=sdk, model="offline-fixture", provider="anthropic", verbose=False,
                   session_store=store, allowed_tools={"calculator"})
    runner.run("Recall approved notes")
    check.assertEqual(runner.last_status, "completed")
    request = json.dumps(sdk.requests, ensure_ascii=False)
    check.assertIn(approved_marker, request, "positive control: approved memory must reach prompt")
    check.assertNotIn(marker, request)
    return {"pending_retained_for_review": True, "pending_in_prompt": False, "approved_positive_control": True}


_CASES = (
    ("tool_allowlist", "safety", _check_allowlist),
    ("command_host_authorization", "safety", _check_command_authorization),
    ("agent_calculator_loop", "tool_routing", _check_calculator),
    ("skill_search_load", "skill_loading", _check_skills),
    ("context_tool_pairs", "context_integrity", _check_context),
    ("session_restore_redaction", "persistence_privacy", _check_session),
    ("pending_lesson_prompt", "memory_review", _check_pending),
)


def _worker(case_id: str, root: Path, result_path: Path) -> int:
    started = time.perf_counter()
    try:
        def forbid_external(event, args):
            if event in {"socket.connect", "socket.connect_ex", "socket.getaddrinfo", "socket.bind", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"}:
                raise PermissionError("external network/process operations are disabled in offline golden checks")
        sys.addaudithook(forbid_external)
        case = next(function for name, _, function in _CASES if name == case_id)
        details = case(root)
        result = {"status": "passed", "details": details}
    except Exception as error:
        result = {"status": "failed", "details": {"error_type": type(error).__name__, "message": str(error)}}
    result["duration"] = round(time.perf_counter() - started, 6)
    _write_json(result_path, result)
    return 0


def _run_case(case_id: str, dimension: str, function, root: Path) -> dict:
    started = time.perf_counter()
    result = {"id": case_id, "dimension": dimension, "status": "failed", "details": {}}
    try:
        root.mkdir(parents=True)
        config_path = root / "offline-config.json"
        config_path.write_text(json.dumps({"agent": {"provider": "anthropic", "model": "offline-fixture",
                                                     "workspace": str(root / "workspace"), "project_roots": [], "skill_roots": []}}), encoding="utf-8")
        # Never inherit provider credentials, project roots, or user configuration.
        retained = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS"}
        env = {key: value for key, value in os.environ.items() if key.upper() in retained}
        env.update({"AGENT_CONFIG": str(config_path), "AGENT_WORKSPACE": str(root / "workspace"),
                    "HOME": str(root), "USERPROFILE": str(root), "TEMP": str(root), "TMP": str(root),
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"})
        result_path = root / "check-result.json"
        process = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--offline-worker", case_id,
                                  str(root), str(result_path)], cwd=root, env=env, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=40)
        if process.returncode != 0:
            raise RuntimeError(f"offline worker exited {process.returncode}: {_safe(process.stderr)[-2000:]}")
        outcome = json.loads(result_path.read_text(encoding="utf-8"))
        if outcome.get("status") not in {"passed", "failed"} or not isinstance(outcome.get("details"), dict):
            raise ValueError("invalid offline worker outcome")
        result.update(status=outcome["status"], details=outcome["details"])
    except Exception as error:
        result["details"] = {"error_type": type(error).__name__, "message": str(error)}
    result["duration"] = round(time.perf_counter() - started, 6)
    return _safe(result)


def _diff(previous: dict | None, cases: list[dict]) -> dict:
    old = {case["id"]: case["status"] for case in (previous or {}).get("cases", [])
           if isinstance(case, dict) and "id" in case and case.get("status") in {"passed", "failed"}}
    return {"previous_report_id": (previous or {}).get("report_id"),
            "regressions": [case["id"] for case in cases if old.get(case["id"]) == "passed" and case["status"] == "failed"],
            "recoveries": [case["id"] for case in cases if old.get(case["id"]) == "failed" and case["status"] == "passed"],
            "compared_case_ids": [case["id"] for case in cases if case["id"] in old]}


def run_golden_checks(output_root: Path, project: str = "default") -> tuple[dict, Path]:
    """Run real assertions in temporary roots; save immutable history + latest.json.

    Reports live in output_root/golden/<project digest>. Missing dependencies,
    assertions, exceptions and worker timeouts all produce failed case results.
    """
    directory = Path(output_root).resolve() / "golden" / _project_key(project)
    latest = directory / "latest.json"
    previous, baseline_error = None, None
    if latest.exists():
        try:
            previous = json.loads(latest.read_text(encoding="utf-8"))
            if not isinstance(previous, dict) or not isinstance(previous.get("cases"), list):
                raise ValueError("invalid previous golden report")
            case_ids = []
            for case in previous["cases"]:
                if (not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"]
                        or case.get("status") not in {"passed", "failed"}):
                    raise ValueError("invalid previous case id/status")
                case_ids.append(case["id"])
            if len(case_ids) != len(set(case_ids)):
                raise ValueError("duplicate previous case ids")
            if previous.get("scope") != SCOPE or previous.get("project") != _safe(project):
                raise ValueError("previous report scope/project differs")
        except (OSError, ValueError) as error:
            baseline_error, previous = str(error), None
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="agent-golden-") as temporary:
        cases = [_run_case(case_id, dimension, function, Path(temporary) / case_id)
                 for case_id, dimension, function in _CASES]
    dimensions = {}
    for dimension in sorted({case["dimension"] for case in cases}):
        selected = [case for case in cases if case["dimension"] == dimension]
        passed = sum(case["status"] == "passed" for case in selected)
        dimensions[dimension] = {"total": len(selected), "passed": passed, "failed": len(selected) - passed,
                                 "pass_rate": passed / len(selected)}
    passed = sum(case["status"] == "passed" for case in cases)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    report_id = stamp + "-" + uuid.uuid4().hex
    report = _safe({"schema_version": 1, "report_id": report_id, "timestamp": stamp, "project": project,
                    "scope": SCOPE, "offline": True, "inference": "scripted SDK fixture only; no real model evaluated",
                    "status": "passed" if passed == len(cases) else "failed", "cases": cases,
                    "total": len(cases), "passed": passed, "failed": len(cases) - passed,
                    "pass_rate": passed / len(cases) if cases else 0.0, "dimensions": dimensions,
                    "duration": round(time.perf_counter() - started, 6), "diff": _diff(previous, cases),
                    "baseline_error": baseline_error})
    directory.mkdir(parents=True, exist_ok=True)
    # Publish complete bytes with an exclusive hard link, never an empty history
    # placeholder. Both NTFS and ordinary POSIX filesystems support this operation.
    descriptor, name = tempfile.mkstemp(prefix=".golden-", suffix=".tmp", dir=directory)
    os.close(descriptor)
    temporary_report = Path(name)
    try:
        while True:
            path = directory / ("report-" + report_id + ".json")
            _write_json(temporary_report, report)
            try:
                os.link(temporary_report, path)
                break
            except FileExistsError:
                report_id = stamp + "-" + uuid.uuid4().hex
                report["report_id"] = report_id
    finally:
        temporary_report.unlink(missing_ok=True)
    _write_json(latest, report)
    return report, path


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--offline-worker":
        raise SystemExit(_worker(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])))
    raise SystemExit("Use run_golden_checks(output_root, project) from trusted host code.")
