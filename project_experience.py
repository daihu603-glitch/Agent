"""Evidence-linked project workflow candidates; approval never executes them."""
from __future__ import annotations

import hashlib
import json
import re

from session_runtime import sanitize


def distill_session(store, session_id: str) -> dict:
    state = store.load(session_id)
    calls = state.get("tool_calls", [])
    steps, edges, produced = [], [], {}
    for index, call in enumerate(calls[:40]):
        arguments = call.get("arguments", {})
        if not isinstance(arguments, dict):
            arguments = {}
        result = str(call.get("result", ""))
        step = {"step": index + 1, "tool": str(call.get("name", "")),
                "input_fields": sorted(str(key) for key in arguments)[:24],
                "status": str(call.get("status", "unknown")), "success": call.get("success") is True,
                "output_sha256": hashlib.sha256(result.encode("utf-8")).hexdigest(),
                "artifacts": [str(path) for path in call.get("artifacts", [])[:8]]}
        steps.append(step)
        edges.append({"from": "task" if index == 0 else f"step:{index}", "to": f"step:{index + 1}",
                      "relation": "observed_execution_order_not_proven_data_dependency"})
        for field, value in arguments.items():
            if isinstance(value, str) and value in produced:
                edges.append({"from": f"step:{produced[value]}", "to": f"step:{index + 1}",
                              "relation": "declared_artifact_matches_input", "input_field": field,
                              "artifact": value})
        if call.get("success") is True:
            for path in step["artifacts"]:
                produced[path] = index + 1
    if not steps:
        return {"status": "no_tool_evidence", "candidate_id": None}
    tasks = [message["content"] for message in state.get("messages", [])
             if message.get("role") == "user" and isinstance(message.get("content"), str)]
    workflow = sanitize({"type": "project_workflow_candidate", "source_session": session_id,
                         "task": tasks[-1][:500] if tasks else "", "run_status": state.get("last_status", "unknown"),
                         "steps": steps, "data_flow": edges,
                         "reuse_rule": "参考已观察步骤；重新核验当前项目输入、工具依赖及测试，危险操作重新授权。顺序不证明数据依赖或客户验收。"})
    fingerprint = hashlib.sha256(json.dumps(workflow, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    workflow["fingerprint"] = fingerprint
    candidate_id = store.remember(json.dumps(workflow, ensure_ascii=False, sort_keys=True),
                                  kind="workflow", source="session:" + session_id, approved=False)
    return {"status": "pending_review", "candidate_id": candidate_id, "workflow": workflow}


def relevant_workflows(store, query: str, limit: int = 3) -> list:
    terms = set(re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]{1,2}", query.casefold()))
    ranked = []
    for item in store.memories(limit=100):
        if item.get("kind") != "workflow":
            continue
        try:
            value = json.loads(item["content"])
        except (ValueError, TypeError):
            continue
        if (not isinstance(value, dict) or value.get("type") != "project_workflow_candidate"
                or not isinstance(value.get("task", ""), str) or not isinstance(value.get("steps"), list)
                or any(not isinstance(step, dict) or not isinstance(step.get("tool"), str) for step in value["steps"])):
            continue
        haystack = (value.get("task", "") + " " + " ".join(step.get("tool", "") for step in value.get("steps", []))).casefold()
        score = sum(term in haystack for term in terms)
        if score or not query:
            ranked.append((score, item["memory_id"], value))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [{"memory_id": memory_id, "task": value.get("task"), "run_status": value.get("run_status"),
             "source_session": value.get("source_session"),
             "tools": [step["tool"] for step in value.get("steps", [])[:12]],
             "steps": [{key: step.get(key) for key in ("tool", "input_fields", "status", "success")} for step in value["steps"][:8]],
             "data_flow": value.get("data_flow", [])[:10],
             "reuse_rule": value.get("reuse_rule")} for _, memory_id, value in ranked[:limit]]
