"""发布门禁、环境记录和带 SHA256 校验的客户交付包。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import yaml

from tools import tool, WORKSPACE, _safe_path
from tools_requirements import _load_spec, _validate_spec, _load_results, _requirements, acceptance_issues
from runtime_support import redact_secrets

ARTIFACT_KEYS = ("firmware", "source", "docs", "test_reports", "tools", "config")

_SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "node_modules", ".gradle", ".idea", ".aws", ".ssh", ".azure", ".gnupg", ".agent_state", ".agent_evolution"}
_SECRET_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials", "credentials.json", "secrets.yaml", "secrets.yml", "secrets.json"}
_SECRET_SUFFIXES = {".key", ".p12", ".pfx", ".jks", ".keystore"}
_ARCHIVE_SUFFIXES = {".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz"}
_BINARY_SUFFIXES = {".bin", ".hex", ".elf", ".apk", ".aab", ".ko", ".img", ".exe", ".dll", ".so", ".a"}
_SOURCE_SUFFIXES = {".c", ".h", ".cpp", ".hpp", ".cc", ".py", ".js", ".ts", ".java", ".kt", ".rs", ".go", ".s", ".ld", ".dts", ".dtsi", ".mk", ".ps1", ".bat", ".sh"}
_SECRET_BYTES = re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{16,}\b|\bAIza[0-9A-Za-z_-]{35}\b|(?i:(?:api[_-]?key|client[_-]?secret|access[_-]?token|password)\s*[=:]\s*[\"'][^\"'\r\n]{12,}[\"'])")
_MAX_FILES = 20000
_MAX_FILE_BYTES = 256 * 1024 * 1024
_MAX_PACKAGE_BYTES = 512 * 1024 * 1024
_MAX_METADATA_BYTES = 16 * 1024 * 1024


def _excluded(path: Path) -> bool:
    name = path.name.casefold()
    if any(part.casefold() in {".agent_state", ".agent_evolution"} for part in path.parts):
        return True
    return (name in _SKIP_DIRS or name in _SECRET_NAMES or name == ".env" or name.startswith(".env.")
            or name.endswith(".env") or ".env." in name or path.suffix.casefold() in _SECRET_SUFFIXES)


def _is_reparse(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _check_no_links(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.exists() and _is_reparse(candidate):
            raise ValueError(f"不允许符号链接或 junction: {candidate.name}")


def _safe_content(data: bytes, name: str) -> None:
    if len(data) > _MAX_FILE_BYTES:
        raise ValueError(f"文件超出安全校验上限: {name}")
    if _SECRET_BYTES.search(data) or redact_secrets(data.decode("utf-8", errors="replace")) != data.decode("utf-8", errors="replace"):
        raise ValueError(f"检测到敏感内容，未打包: {name}")


def _safe_bytes(path: Path) -> bytes:
    _check_no_links(path)
    if _excluded(path):
        raise ValueError(f"敏感文件不得进入交付包: {path.name}")
    if path.suffix.casefold() in _ARCHIVE_SUFFIXES:
        raise ValueError(f"暂不接受未展开的压缩包，请传入已检查目录: {path.name}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"文件超出安全校验上限: {path.name}")
    data = path.read_bytes()
    _safe_content(data, path.name)
    if path.suffix.casefold() in {".apk", ".aab"}:
        _inspect_application_archive(io.BytesIO(data), path.name)
    return data


def _selected_files(source: Path):
    _check_no_links(source)
    if _excluded(source):
        return
    if source.is_file():
        yield source, Path(source.name)
        return
    for current, directories, filenames in os.walk(source, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(name for name in directories if not _excluded(current_path / name))
        for name in directories:
            _check_no_links(current_path / name)
        for name in sorted(filenames):
            file = current_path / name
            if _excluded(file):
                continue
            _check_no_links(file)
            if not file.resolve().is_relative_to(source.resolve()):
                raise ValueError("源文件越出授权目录")
            yield file, Path(source.name) / file.relative_to(source)


def _safe_relative(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts and "." not in path.parts and "\\" not in value and ":" not in value and "\x00" not in value and path.as_posix() == value


def _payload_binding_issues(files: list[dict], results: dict) -> list[str]:
    if any(not isinstance(result, dict) or any(not isinstance(result.get(key, {}), dict) for key in ("source_sha256", "artifact_sha256")) for result in results.values()):
        return ["验收记录的源码或产物哈希映射无效"]
    source_hashes = {digest for result in results.values() if isinstance(result, dict) for digest in result.get("source_sha256", {}).values()}
    artifact_hashes = {digest for result in results.values() if isinstance(result, dict) for digest in result.get("artifact_sha256", {}).values()}
    errors = []
    for item in files:
        if not item["path"].startswith("payload/"):
            continue
        path = PurePosixPath(item["path"])
        if path.suffix.casefold() in _BINARY_SUFFIXES and item["sha256"] not in artifact_hashes:
            errors.append(f"产物没有绑定已验收版本: {item['path']}（配置 project.artifacts 后重新测试）")
        if (path.suffix.casefold() in _SOURCE_SUFFIXES or path.name in {"Makefile", "CMakeLists.txt"}) and item["sha256"] not in source_hashes:
            errors.append(f"源码没有绑定已验收快照: {item['path']}")
    return errors


def _cleanup_owned(path: Path, parent: Path) -> None:
    if path.resolve().parent != parent.resolve() or _is_reparse(path):
        raise ValueError("拒绝清理越出交付目录或已被替换的路径")
    shutil.rmtree(path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _zip_sha256(zf: zipfile.ZipFile, name: str) -> str:
    digest = hashlib.sha256()
    with zf.open(name) as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_zip_metadata(archive: zipfile.ZipFile, name: str) -> bytes:
    if archive.getinfo(name).file_size > _MAX_METADATA_BYTES:
        raise ValueError("结构化证据或包元数据超过 16 MiB，请分拆报告")
    return archive.read(name)


def _scan_zip_member(archive: zipfile.ZipFile, name: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    overlap = b""
    with archive.open(name) as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            total += len(block)
            if total > _MAX_FILE_BYTES:
                raise ValueError("包内文件超出安全校验上限")
            _safe_content(overlap + block, name)
            overlap = (overlap + block)[-65536:]
            digest.update(block)
    return total, digest.hexdigest()


def _inspect_application_archive(stream, label: str) -> None:
    """APK/AAB are deliverable artifacts, but their embedded assets need filtering too."""
    try:
        with zipfile.ZipFile(stream) as application:
            infos = application.infolist()
            if len(infos) > _MAX_FILES or sum(item.file_size for item in infos) > _MAX_PACKAGE_BYTES:
                raise ValueError(f"应用包内部数量或容量超出检查上限: {label}")
            names = set()
            for info in infos:
                relative = info.filename.rstrip("/") if info.is_dir() else info.filename
                if not _safe_relative(relative) or relative.casefold() in names or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1:
                    raise ValueError(f"应用包内部路径或条目非法: {label}")
                names.add(relative.casefold())
                if any(_excluded(Path(part)) for part in PurePosixPath(relative).parts):
                    raise ValueError(f"应用包包含敏感文件: {label}!{relative}")
                if info.is_dir():
                    continue
                if Path(relative).suffix.casefold() in _ARCHIVE_SUFFIXES | {".apk", ".aab"}:
                    raise ValueError(f"应用包包含未经检查的嵌套压缩包: {label}!{relative}")
                _scan_zip_member(application, info.filename)
    except zipfile.BadZipFile:
        raise ValueError(f"APK/AAB 不是有效应用 ZIP: {label}") from None


class _ZipAssetContents(Mapping):
    """Evidence JSON is bounded; binary/source snapshots are hashed as streams."""
    def __init__(self, archive: zipfile.ZipFile, root: str, mapping: dict[str, str]):
        self.archive, self.root, self.mapping = archive, root, mapping

    def __iter__(self):
        return iter(self.mapping)

    def __len__(self):
        return len(self.mapping)

    def __contains__(self, key):
        return key in self.mapping

    def __getitem__(self, key: str) -> bytes:
        return _read_zip_metadata(self.archive, self.root + "/" + self.mapping[key])

    def digest(self, key: str) -> str:
        return _zip_sha256(self.archive, self.root + "/" + self.mapping[key])


def _delivery_gate(spec_path: Path, spec: dict) -> list[str]:
    blockers = _validate_spec(spec)
    if blockers:
        return blockers
    if spec.get("baseline_status", "approved") != "approved":
        blockers.append("需求基线仍为草案，需客户评审后显式设置 baseline_status: approved")
    results = _load_results(spec_path).get("results", {})
    for req in _requirements(spec):
        rid = req.get("id", "")
        trace = req.get("trace", {}) or {}
        for key in ("design", "code", "tests"):
            if not trace.get(key):
                blockers.append(f"{rid}: 缺少追踪 {key}")
        result = results.get(rid, {})
        blockers.extend(f"{rid}: {issue}" for issue in acceptance_issues(spec_path, spec, req, result))
    return blockers


@tool(
    "check_delivery_gate",
    "检查是否满足最终交付条件：需求规格有效、追踪完整、每条需求均 pass 且有证据。",
    {"spec_path": {"type": "string"}},
    ["spec_path"],
)
def check_delivery_gate(spec_path: str) -> str:
    try:
        p, spec = _load_spec(spec_path)
        blockers = _delivery_gate(p, spec)
    except (ValueError, yaml.YAMLError) as e:
        return f"DELIVERY_BLOCKED\n- {e}"
    if blockers:
        return "DELIVERY_BLOCKED\n" + "\n".join(f"- {b}" for b in blockers)
    return f"DELIVERY_PASS\n{_requirements(spec).__len__()} 条需求全部验收通过，可生成交付包。"


@tool(
    "record_build_environment",
    "记录构建环境、SDK 路径、工具版本和 Git 提交，用于交付复现。不会读取或输出密钥。",
    {
        "project_dir": {"type": "string"},
        "platform_name": {"type": "string"},
        "sdk_path": {"type": "string"},
        "tool_versions": {"type": "string", "description": "JSON 对象，如 {\"gcc\":\"14.3\",\"idf\":\"5.4\"}"},
        "output_path": {"type": "string", "description": "默认 workspace/build_environment.json"},
    },
    ["project_dir", "platform_name"],
)
def record_build_environment(project_dir: str, platform_name: str, sdk_path: str = "", tool_versions: str = "{}", output_path: str = "build_environment.json") -> str:
    try:
        versions = json.loads(tool_versions)
        if not isinstance(versions, dict):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        return "错误：tool_versions 必须是 JSON 对象"
    data = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform_name,
        "host": {"os": platform.platform(), "python": sys.version.split()[0], "machine": platform.machine()},
        "project_dir": str(Path(project_dir).resolve()),
        "sdk_path": sdk_path,
        "tool_versions": versions,
        "source_revision": "",
        "source_dirty": None,
    }
    proj = Path(project_dir)
    if (proj / ".git").exists():
        import subprocess
        rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=proj, capture_output=True, text=True)
        data["source_revision"] = rev.stdout.strip() if rev.returncode == 0 else ""
        data["source_dirty"] = bool(dirty.stdout.strip()) if dirty.returncode == 0 else None
    try:
        out = _safe_path(output_path)
    except ValueError as e:
        return f"错误：{e}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return f"构建环境已记录: {out}\n{json.dumps(data, ensure_ascii=False, indent=2)}"


@tool(
    "package_delivery",
    "生成经过敏感文件过滤、版本绑定和独立复核的交付 ZIP；仅允许已确认操作。",
    {"spec_path": {"type": "string"}, "version": {"type": "string"},
     "artifact_paths": {"type": "string", "description": "JSON 路径数组或逗号分隔路径"},
     "release_notes": {"type": "string"}, "output_dir": {"type": "string"},
     "allow_incomplete": {"type": "boolean"}},
    ["spec_path", "version", "artifact_paths"],
)
def package_delivery(spec_path: str, version: str, artifact_paths: str, release_notes: str = "", output_dir: str = "delivery", allow_incomplete: bool = False) -> str:
    from tools_requirements import acceptance_assets, portable_acceptance_issues
    from acceptance_evidence import FileAssetContents

    staging = None
    package_root = None
    created_root = False
    created_zip = False
    zip_path = None
    try:
        spec_file, spec = _load_spec(spec_path)
        blockers = _delivery_gate(spec_file, spec)
        if blockers and not allow_incomplete:
            return "DELIVERY_BLOCKED，未创建交付包:\n" + "\n".join(f"- {item}" for item in blockers)
        if not isinstance(version, str) or not version.strip():
            raise ValueError("version 必须是非空字符串")
        if artifact_paths.lstrip().startswith("["):
            raw = json.loads(artifact_paths)
            if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
                raise ValueError("artifact_paths JSON 必须是字符串数组")
        else:
            raw = artifact_paths.split(",")
        artifacts = [Path(item.strip()).absolute() for item in raw if item.strip()]
        if not artifacts or any(not item.exists() for item in artifacts):
            raise ValueError("至少需要一个存在的交付产物")
        if len({item.name.casefold() for item in artifacts}) != len(artifacts):
            raise ValueError("不同产物同名，禁止覆盖 payload")
        safe_project = "".join(c if c.isalnum() or c in "._-" else "-" for c in str(spec["project"]["name"])) or "project"
        safe_version = "".join(c if c.isalnum() or c in "._-" else "-" for c in version) or "version"
        package_root = _safe_path(str(Path(output_dir) / f"{safe_project}-{safe_version}"))
        zip_path = package_root.with_name(package_root.name + ".zip")
        if package_root.exists() or zip_path.exists() or zip_path.with_suffix(".zip.sha256").exists():
            raise ValueError(f"目标目录或 ZIP 已存在，避免覆盖历史版本: {package_root}")
        _check_no_links(package_root)
        for source in artifacts:
            _check_no_links(source)
            if source.is_dir() and (package_root.is_relative_to(source.resolve()) or zip_path.is_relative_to(source.resolve())):
                raise ValueError("交付输出目录不得位于待打包源码目录内")
        package_root.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".delivery-", dir=package_root.parent))
        files = []
        total_bytes = 0

        def write(relative: str, content: bytes) -> None:
            nonlocal total_bytes
            if not _safe_relative(relative):
                raise ValueError("交付文件路径非法")
            if any(_excluded(Path(part)) for part in PurePosixPath(relative).parts):
                raise ValueError(f"敏感文件不得进入交付包: {relative}")
            _safe_content(content, relative)
            if any(item["path"].casefold() == relative.casefold() for item in files):
                raise ValueError(f"重复交付路径: {relative}")
            total_bytes += len(content)
            if len(files) >= _MAX_FILES or total_bytes > _MAX_PACKAGE_BYTES:
                raise ValueError("交付包超出安全文件数量或容量上限")
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            files.append({"path": relative, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})

        payload_count = 0
        for source in artifacts:
            for file, relative in _selected_files(source):
                write("payload/" + relative.as_posix(), _safe_bytes(file))
                payload_count += 1
        if payload_count == 0:
            raise ValueError("过滤后交付 payload 为空")
        results = _load_results(spec_file).get("results", {})
        binding_errors = _payload_binding_issues(files, results)
        if binding_errors and not allow_incomplete:
            raise ValueError("\n".join(binding_errors))
        blockers.extend(binding_errors)
        verification = {}
        for requirement in _requirements(spec):
            rid = requirement["id"]
            result = results.get(rid, {})
            mapping = {}
            assets = {}
            try:
                references = acceptance_assets(spec_file, spec, requirement, result)
                for key, original in references.items():
                    data = _safe_bytes(original)
                    identifier = hashlib.sha256((rid + "\0" + key).encode("utf-8")).hexdigest()
                    relative = "verification/assets/" + identifier + "/" + original.name
                    write(relative, data)
                    mapping[key] = relative
                    assets[key] = staging / relative
                issues = portable_acceptance_issues(spec, requirement, result, FileAssetContents(assets))
            except (OSError, ValueError) as error:
                issues = [str(error)]
            if issues and not allow_incomplete:
                raise ValueError(f"{rid} 打包复核失败: {'; '.join(issues)}")
            blockers.extend(f"{rid}: {issue}" for issue in issues)
            verification[rid] = mapping
        write("requirements.yaml", yaml.safe_dump(spec, allow_unicode=True, sort_keys=False).encode("utf-8"))
        write("acceptance_results.yaml", yaml.safe_dump({"results": results}, allow_unicode=True, sort_keys=False).encode("utf-8"))
        manifest = {
            "schema_version": 2, "project": spec["project"], "release_version": version,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "internal_debug_package": bool(allow_incomplete and blockers),
            "delivery_gate": "WAIVED_INTERNAL_ONLY" if blockers else "PASS",
            "gate_blockers": blockers, "verification_assets": verification,
            "files": files, "total_bytes": total_bytes, "release_notes": release_notes,
            "selection_policy": "EXCLUDE_SECRETS_AND_VCS_REJECT_LINKS_AND_OPAQUE_ARCHIVES",
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        _safe_content(manifest_bytes, "manifest.json")
        (staging / "manifest.json").write_bytes(manifest_bytes)
        checksum_lines = [f"{_sha256(file)}  {file.relative_to(staging).as_posix()}" for file in sorted(staging.rglob("*")) if file.is_file()]
        (staging / "SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
        staging.rename(package_root)
        staging = None
        created_root = True
        # Exclusive creation never overwrites a concurrent or historical release.
        with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            created_zip = True
            for file in sorted(package_root.rglob("*")):
                if file.is_file():
                    archive.write(file, arcname=f"{package_root.name}/{file.relative_to(package_root).as_posix()}")
        zip_hash = _sha256(zip_path)
        with zip_path.with_suffix(".zip.sha256").open("x", encoding="utf-8") as stream:
            stream.write(f"{zip_hash}  {zip_path.name}\n")
        if not blockers:
            checked = verify_delivery_package(str(zip_path))
            if "校验通过" not in checked:
                raise ValueError(checked)
        return f"交付包已生成: {zip_path}\nSHA256: {zip_hash}\n文件 {payload_count} 个，完整快照 {total_bytes} bytes\n门禁: {manifest['delivery_gate']}"
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as error:
        if created_zip and zip_path is not None:
            zip_path.unlink(missing_ok=True)
            zip_path.with_suffix(".zip.sha256").unlink(missing_ok=True)
        if created_root and package_root is not None:
            _cleanup_owned(package_root, package_root.parent)
        return redact_secrets(f"交付终止：{error}")
    finally:
        if staging is not None and staging.exists():
            _cleanup_owned(staging, staging.parent)


@tool(
    "verify_delivery_package",
    "独立校验完整清单、包内需求与证据和源码/固件快照；不依赖原始本机路径。",
    {"zip_path": {"type": "string"}}, ["zip_path"],
)
def verify_delivery_package(zip_path: str) -> str:
    from tools_requirements import portable_acceptance_issues

    path = Path(zip_path)
    if not path.is_absolute():
        path = WORKSPACE / path
    if not path.is_file():
        return f"错误：交付包不存在: {path}"
    try:
        sidecar = path.with_suffix(".zip.sha256")
        if not sidecar.is_file():
            raise ValueError("缺少外部 SHA256 文件")
        tokens = sidecar.read_text(encoding="utf-8").split()
        if len(tokens) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", tokens[0]) or tokens[1] != path.name:
            raise ValueError("外部 SHA256 文件格式或文件名错误")
        if _sha256(path) != tokens[0].lower():
            raise ValueError("ZIP 外部 SHA256 不匹配")
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > _MAX_FILES + 2 or sum(info.file_size for info in infos) > _MAX_PACKAGE_BYTES:
                raise ValueError("ZIP 文件数量或容量异常")
            names = [info.filename for info in infos]
            if len({name.casefold() for name in names}) != len(names):
                raise ValueError("ZIP 含重复文件条目")
            for info in infos:
                if (not _safe_relative(info.filename) or info.is_dir() or stat.S_ISLNK(info.external_attr >> 16)
                        or info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                    raise ValueError(f"ZIP 含非法路径或链接: {info.filename}")
            roots = {name.split("/", 1)[0] for name in names}
            if len(roots) != 1 or any("/" not in name for name in names):
                raise ValueError("ZIP 必须具有唯一根目录")
            root = roots.pop()
            manifest_bytes = _read_zip_metadata(archive, root + "/manifest.json")
            manifest = json.loads(manifest_bytes)
            if not isinstance(manifest, dict) or manifest.get("schema_version") != 2:
                raise ValueError("manifest schema_version 必须为 2，旧包需重新打包")
            if manifest.get("delivery_gate") != "PASS" or manifest.get("internal_debug_package") is not False or manifest.get("gate_blockers") != []:
                raise ValueError("非正式交付门禁，内部调试包不能通过正式校验")
            if not isinstance(manifest.get("project"), dict) or not isinstance(manifest.get("release_version"), str) or not manifest["release_version"].strip():
                raise ValueError("manifest 项目或版本无效")
            files = manifest.get("files")
            if not isinstance(files, list) or not files:
                raise ValueError("manifest 文件清单为空或无效")
            seen = set()
            contents = set()
            total_bytes = 0
            for item in files:
                if not isinstance(item, dict):
                    raise ValueError("manifest 文件项必须为对象")
                relative = item.get("path")
                if (not isinstance(relative, str) or not _safe_relative(relative) or relative.casefold() in seen
                        or not (relative.startswith(("payload/", "verification/assets/")) or relative in {"requirements.yaml", "acceptance_results.yaml"})):
                    raise ValueError("manifest 非法或重复路径")
                if any(_excluded(Path(part)) for part in PurePosixPath(relative).parts):
                    raise ValueError(f"包内包含敏感或版本控制文件: {relative}")
                if Path(relative).suffix.casefold() in _ARCHIVE_SUFFIXES:
                    raise ValueError(f"包内包含未经检查的嵌套压缩包: {relative}")
                seen.add(relative.casefold())
                if type(item.get("bytes")) is not int or item["bytes"] < 0 or not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
                    raise ValueError("manifest 大小或哈希格式错误")
                info = archive.getinfo(root + "/" + relative)
                if info.file_size > _MAX_FILE_BYTES:
                    raise ValueError("包内文件超出安全校验上限")
                size, digest = _scan_zip_member(archive, info.filename)
                if Path(relative).suffix.casefold() in {".apk", ".aab"}:
                    with archive.open(info) as application_stream:
                        _inspect_application_archive(application_stream, relative)
                if size != item["bytes"] or digest != item["sha256"]:
                    raise ValueError(f"文件哈希或大小不匹配: {relative}")
                contents.add(relative)
                total_bytes += size
            expected = {root + "/" + item["path"] for item in files} | {root + "/manifest.json", root + "/SHA256SUMS.txt"}
            if set(names) != expected:
                raise ValueError("ZIP 存在未列入清单的文件或缺少必需文件")
            if not any(name.startswith("payload/") for name in contents):
                raise ValueError("payload 为空")
            if type(manifest.get("total_bytes")) is not int or total_bytes != manifest["total_bytes"]:
                raise ValueError("manifest 总大小不匹配")
            checksum_data = _read_zip_metadata(archive, root + "/SHA256SUMS.txt").decode("utf-8")
            checksums = {}
            for line in checksum_data.splitlines():
                match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
                if not match or not _safe_relative(match[2]) or match[2] in checksums:
                    raise ValueError("SHA256SUMS 格式、路径或重复条目错误")
                checksums[match[2]] = match[1]
            expected_checksums = {item["path"]: item["sha256"] for item in files}
            expected_checksums["manifest.json"] = hashlib.sha256(manifest_bytes).hexdigest()
            if checksums != expected_checksums:
                raise ValueError("SHA256SUMS 未完整覆盖清单和 manifest")
            spec = yaml.safe_load(_read_zip_metadata(archive, root + "/requirements.yaml").decode("utf-8"))
            result_data = yaml.safe_load(_read_zip_metadata(archive, root + "/acceptance_results.yaml").decode("utf-8"))
            if not isinstance(spec, dict) or not isinstance(result_data, dict) or not isinstance(result_data.get("results"), dict):
                raise ValueError("包内需求或验收结果格式错误")
            validation = _validate_spec(spec)
            if validation:
                raise ValueError("包内需求无效: " + "; ".join(validation))
            if spec.get("baseline_status", "approved") != "approved" or spec["project"] != manifest["project"]:
                raise ValueError("需求基线未经批准或项目元数据不一致")
            results = result_data["results"]
            requirements = _requirements(spec)
            ids = {requirement["id"] for requirement in requirements}
            verification = manifest.get("verification_assets")
            if not isinstance(verification, dict) or set(verification) != ids or set(results) != ids:
                raise ValueError("验收结果或验证快照未精确覆盖所有需求")
            asset_paths = set()
            for requirement in requirements:
                rid = requirement["id"]
                if any(not requirement.get("trace", {}).get(field) for field in ("design", "code", "tests")):
                    raise ValueError(f"{rid}: 缺少完整设计/代码/测试追踪")
                mapping = verification[rid]
                if not isinstance(mapping, dict) or not mapping:
                    raise ValueError(f"{rid}: 缺少验证资产映射")
                for key, relative in mapping.items():
                    if not isinstance(key, str) or not isinstance(relative, str) or relative not in contents or not relative.startswith("verification/assets/"):
                        raise ValueError(f"{rid}: 验证资产路径非法或缺失")
                    asset_paths.add(relative)
                issues = portable_acceptance_issues(spec, requirement, results[rid], _ZipAssetContents(archive, root, mapping))
                if issues:
                    raise ValueError(f"{rid}: {'; '.join(issues)}")
            if asset_paths != {name for name in contents if name.startswith("verification/assets/")}:
                raise ValueError("包内存在未关联需求的验证资产")
            binding_errors = _payload_binding_issues(files, results)
            if binding_errors:
                raise ValueError("; ".join(binding_errors))
            return f"交付包校验通过: {path.name}\n项目 {manifest['project']['name']} 版本 {manifest['release_version']}，{len(files)} 个文件与包内验收、证据、源码/产物快照一致。"
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, zipfile.BadZipFile, yaml.YAMLError) as error:
        return redact_secrets(f"交付包校验失败: {error}")
