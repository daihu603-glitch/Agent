"""Typed acceptance evidence and portable source/artifact bindings.

Evidence is a runner attestation, not an inference from a file's existence.
These checks validate scope, outcomes and the exact files tested; they do not
turn a local simulation into physical-device or customer approval.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SOURCE_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".s", ".asm", ".ld", ".dts", ".dtsi", ".mk", ".ps1", ".bat", ".cmd", ".sh", ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".java", ".kt", ".kts", ".rs", ".go", ".cmake", ".toml", ".gradle", ".ioc", ".yaml", ".yml", ".json"}
SOURCE_NAMES = {"makefile", "cmakelists.txt", "sdkconfig", "requirements.txt", "cargo.lock", "gradle.properties"}
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".gradle", "build", "dist", "delivery", "release", "evidence", "logs", "reports", "test_reports", "workflow_results", "improvement_backups", ".agent_state", ".agent_evolution", "golden"}
SCOPE_METHODS = {"inspection": {"analysis"}, "analysis": {"analysis"}, "bench_test": {"local_simulation", "device"}, "hil_test": {"device"}, "stress_test": {"device"}, "customer_test": {"customer"}}
_HEX = re.compile(r"^[0-9a-f]{64}$")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def requirement_digest(spec: dict, requirement: dict) -> str:
    project = spec.get("project", {})
    payload = {"project": {key: project.get(key) for key in ("name", "platform", "requirement_baseline", "interfaces")},
               "requirement": {key: value for key, value in requirement.items() if key != "trace"}}
    return sha256_bytes(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def evidence_refs(evidence: str) -> list[str]:
    if evidence.lstrip().startswith("["):
        values = json.loads(evidence)
        if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
            raise ValueError("evidence JSON 必须是非空路径字符串数组")
    else:
        values = [value.strip() for value in evidence.split(",") if value.strip()]
    if not values or len(values) != len(set(values)):
        raise ValueError("必须提供不重复的结构化证据文件路径")
    return values


def _file_ref(spec_path: Path, ref: str, workspace: Path, *, anchor: bool = False) -> Path:
    path_text = ref.split("#", 1)[0].split("::", 1)[0] if anchor else ref
    candidate = Path(path_text)
    candidates = [candidate] if candidate.is_absolute() else [spec_path.parent / candidate, workspace / candidate]
    path = next((item.resolve() for item in candidates if item.is_file()), None)
    if path is None:
        raise ValueError(f"绑定文件不存在: {ref}")
    return path


def _source_root(spec_path: Path, spec: dict) -> Path:
    value = spec.get("project", {}).get("source_dir", ".")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("project.source_dir 必须是有效目录路径")
    root = Path(value)
    root = (root if root.is_absolute() else spec_path.parent / root).resolve()
    if not root.is_dir():
        raise ValueError(f"源码目录不存在: {root}")
    return root


def source_assets(spec_path: Path, spec: dict, req: dict, workspace: Path, excluded: set[Path]) -> dict[str, Path]:
    refs = req.get("trace", {}).get("code", [])
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
        raise ValueError("pass 必须绑定实际存在的 trace.code 文件")
    result = {ref: _file_ref(spec_path, ref, workspace, anchor=True) for ref in refs}
    root = _source_root(spec_path, spec)
    # Explicit trace references are always bound, even when generated or outside the source tree.
    for current, directories, names in os.walk(root, followlinks=False):
        directory = Path(current)
        directories[:] = sorted(name for name in directories if name.casefold() not in SKIP_DIRS)
        for name in directories + sorted(names):
            path = directory / name
            relative = path.relative_to(root)
            if path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
                raise ValueError(f"源码快照不接受符号链接/junction，请绑定真实文件: {relative}")
            if not path.is_file() or path.resolve() in excluded:
                continue
            if path.name.casefold() in {"requirements.yaml", "acceptance_results.yaml"}:
                continue
            if path.suffix.casefold() in {".json", ".yaml", ".yml"} and re.search(r"evidence|report|test_results", path.stem, re.I):
                continue
            if path.suffix.casefold() in SOURCE_SUFFIXES or path.name.casefold() in SOURCE_NAMES:
                result[f"@tree/{relative.as_posix()}"] = path.resolve()
    return result


def artifact_assets(spec_path: Path, spec: dict, workspace: Path) -> dict[str, Path]:
    refs = spec.get("project", {}).get("artifacts", [])
    if not isinstance(refs, list) or not all(isinstance(ref, str) and ref.strip() for ref in refs) or len(refs) != len(set(refs)):
        raise ValueError("project.artifacts 必须是不重复的产物文件路径数组")
    return {ref: _file_ref(spec_path, ref, workspace) for ref in refs}


def resolve_assets(spec_path: Path, spec: dict, req: dict, result: dict, workspace: Path) -> dict[str, Path]:
    evidence = {ref: _file_ref(spec_path, ref, workspace) for ref in evidence_refs(str(result.get("evidence", "")))}
    source = source_assets(spec_path, spec, req, workspace, set(evidence.values()) | {spec_path.resolve(), (spec_path.parent / "acceptance_results.yaml").resolve()})
    artifacts = artifact_assets(spec_path, spec, workspace)
    return {**{f"evidence:{key}": value for key, value in evidence.items()},
            **{f"source:{key}": value for key, value in source.items()},
            **{f"artifact:{key}": value for key, value in artifacts.items()}}


def _hash_map(data: Any) -> bool:
    return isinstance(data, dict) and all(isinstance(key, str) and isinstance(value, str) and _HEX.fullmatch(value) for key, value in data.items())


def document_issues(document: Any, spec: dict, req: dict, source: dict, artifacts: dict) -> list[str]:
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        return ["证据必须是 schema_version: 1 的结构化 JSON 对象"]
    issues = []
    rid = req["id"]
    if document.get("status") != "PASS":
        issues.append("证据测试状态不是 PASS")
    scope = document.get("scope")
    if not isinstance(scope, str) or scope not in SCOPE_METHODS.get(req.get("method"), set()):
        issues.append(f"证据范围 {scope!r} 不能证明 {req.get('method')}；本地仿真不能代替真实设备/客户验收")
    requested_scope = req.get("evidence_scope")
    if requested_scope is not None and scope != requested_scope:
        issues.append("证据范围与需求 evidence_scope 不一致")
    if document.get("method") != req.get("method"):
        issues.append("证据 method 与需求验证方法不一致")
    ids = document.get("requirement_ids")
    if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids) or rid not in ids:
        issues.append("证据未明确覆盖当前需求 ID")
    if not isinstance(document.get("requirement_sha256"), dict) or document["requirement_sha256"].get(rid) != requirement_digest(spec, req):
        issues.append("证据未绑定当前需求条件，必须重新执行测试")
    for field, expected in (("source_sha256", source), ("artifact_sha256", artifacts)):
        recorded = document.get(field)
        if not _hash_map(recorded) or any(recorded.get(key) != value for key, value in expected.items()):
            issues.append(f"证据 {field} 未绑定当前源码/产物版本")
        elif field == "artifact_sha256" and set(recorded) != set(expected):
            issues.append("证据产物清单已变化，必须重新测试")
        elif field == "source_sha256" and {key for key in recorded if key.startswith("@tree/")} != {key for key in expected if key.startswith("@tree/")}:
            issues.append("证据源码快照清单已变化，必须重新测试")
    checks = document.get("checks")
    if not isinstance(checks, list) or not checks or any(not isinstance(check, dict) or not isinstance(check.get("name"), str) or not check["name"].strip() or check.get("status") != "PASS" for check in checks):
        issues.append("证据必须有非空且全部 PASS 的逐项 checks")
    for field in ("reporter", "run_id", "recorded_at"):
        if not isinstance(document.get(field), str) or not document[field].strip():
            issues.append(f"证据缺少 {field}")
    if isinstance(scope, str) and scope in {"device", "customer"}:
        identity = document.get("identity")
        if not isinstance(identity, dict) or any(not isinstance(identity.get(field), str) or not identity[field].strip() for field in ("device_id", "source_revision")):
            issues.append("真实验收证据必须包含 identity.device_id/source_revision")
        if not artifacts:
            issues.append("真实设备/客户验收必须配置 project.artifacts 绑定固件或部署产物")
    return issues


class FileAssetContents(Mapping[str, bytes]):
    """Hash large images as streams; read only structured evidence into memory."""
    def __init__(self, paths: dict[str, Path]):
        self.paths = paths

    def __iter__(self):
        return iter(self.paths)

    def __len__(self):
        return len(self.paths)

    def __getitem__(self, key: str) -> bytes:
        path = self.paths[key]
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("结构化证据超过 16 MiB，请分拆报告并保留原始大文件为产物")
        return path.read_bytes()

    def digest(self, key: str) -> str:
        return sha256_file(self.paths[key])


def portable_issues(spec: dict, req: dict, result: dict, assets: Mapping[str, bytes]) -> list[str]:
    if not isinstance(result, dict) or result.get("status") != "pass":
        return [f"验收状态为 {result.get('status', 'not_run') if isinstance(result, dict) else 'invalid'}"]
    issues = []
    if result.get("requirement_sha256") != requirement_digest(spec, req):
        issues.append("验收未绑定当前需求基线，必须重新验证")
    for field in ("source_sha256", "artifact_sha256", "evidence_sha256"):
        if not _hash_map(result.get(field)):
            issues.append(f"验收缺少有效 {field}，必须重新验证")
    if issues:
        return issues
    source, artifacts, evidence = (result[field] for field in ("source_sha256", "artifact_sha256", "evidence_sha256"))
    if not source:
        issues.append("验收未绑定源码文件")
    try:
        expected_evidence = set(evidence_refs(str(result.get("evidence", ""))))
    except (ValueError, json.JSONDecodeError) as error:
        return [str(error)]
    if set(evidence) != expected_evidence:
        issues.append("证据文件清单与验收记录不一致")
    trace_refs = set(req.get("trace", {}).get("code", []))
    if not trace_refs or not trace_refs.issubset(source):
        issues.append("源码绑定缺少 trace.code 引用")
    inventory = result.get("source_inventory")
    if not isinstance(inventory, list) or not all(isinstance(value, str) for value in inventory) or sorted(inventory) != sorted(key for key in source if key.startswith("@tree/")):
        issues.append("源码快照清单缺失或不一致")
    if set(artifacts) != set(spec.get("project", {}).get("artifacts", [])):
        issues.append("产物绑定与 project.artifacts 不一致")
    expected = {**{f"source:{key}": value for key, value in source.items()},
                **{f"artifact:{key}": value for key, value in artifacts.items()},
                **{f"evidence:{key}": value for key, value in evidence.items()}}
    if set(assets) != set(expected):
        issues.append("验收绑定的文件清单已变化或包内证据缺失")
    for key, digest in expected.items():
        actual_digest = None
        if key in assets:
            digest_reader = getattr(assets, "digest", None)
            if callable(digest_reader):
                actual_digest = digest_reader(key)
            else:
                value = assets[key]
                if isinstance(value, bytes):
                    actual_digest = sha256_bytes(value)
        if actual_digest != digest:
            prefix = "验收证据内容已变化或缺失" if key.startswith("evidence:") else "绑定文件内容已变化或缺失"
            issues.append(f"{prefix}: {key}")
    for ref in evidence:
        value = assets.get(f"evidence:{ref}")
        if value is None:
            continue
        try:
            document = json.loads(value.decode("utf-8"))
        except (ValueError, UnicodeError):
            issues.append(f"证据必须为结构化 JSON，不能只提供日志/截图: {ref}")
            continue
        issues.extend(f"{ref}: {issue}" for issue in document_issues(document, spec, req, source, artifacts))
    return issues
