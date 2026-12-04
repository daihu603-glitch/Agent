"""Registered-project development tools. Host approval is required; this is not a sandbox."""
from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from itertools import islice
from pathlib import Path
from typing import Any

from runtime_support import redact_data, redact_secrets
from tool_results import ToolResult
from tools import _project_path, tool

MANIFEST_MAX_BYTES = 64 * 1024
MANIFEST_TOTAL_BYTES = 256 * 1024
SEARCH_FILE_BYTES = 512 * 1024
SEARCH_TOTAL_BYTES = 16 * 1024 * 1024
SEARCH_MAX_ENTRIES = 20000
OUTPUT_BYTES = 24000
PROGRAMS = ("python", "python3", "node", "npm", "go", "mvn", "gradle", "cargo")
_WINDOWS = os.name == "nt"
_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "build", "dist", "target", "__pycache__",
    ".ssh", ".aws", ".azure", ".kube", ".secrets", "secrets", "credentials", ".gradle",
    ".agent_state", ".agent_evolution",
}
_PRIVATE_NAMES = {
    ".npmrc", ".pypirc", ".netrc", "_netrc", ".git-credentials", "id_rsa", "id_ed25519",
    "settings.xml", "gradle.properties", "config.yaml", "config.yml",
}
_PRIVATE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"}
_SECRET_NAME = re.compile(r"password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential|authorization|opcua[_-]?username", re.I)
_ASSIGNMENT = re.compile(
    r'''(?ix)(["']?[\w.\-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?|authorization|opcua[_-]?username)[\w.\-]*["']?\s*(?:=|:|\s)\s*)("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;<>]+)'''
)
_BATCH_UNSAFE = re.compile(r'[&|<>%^!"\r\n\x00()\x1a]')
_ENV_NAMES = {
    "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "PATHEXT",
    "COMSPEC", "JAVA_HOME", "LANG", "LC_ALL", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
}
_MANIFESTS = {
    "package.json": "Node.js", "pyproject.toml": "Python", "requirements.txt": "Python",
    "go.mod": "Go", "pom.xml": "Java/Maven", "build.gradle": "Java/Gradle",
    "build.gradle.kts": "Java/Gradle", "settings.gradle": "Java/Gradle",
    "settings.gradle.kts": "Java/Gradle", "Cargo.toml": "Rust",
}
_PATH_PROPERTIES = {"root": {"type": "string"}, "subdir": {"type": "string", "default": "."}}


def _redact(text: str) -> str:
    text = redact_secrets(text)
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", "***REDACTED***", text, flags=re.S)
    text = re.sub(r"(https?://|[\w+.-]+://)[^\s/@]+:[^\s/@]+@", r"\1***REDACTED***@", text)
    text = re.sub(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 ***REDACTED***", text, flags=re.I)
    text = _ASSIGNMENT.sub(lambda m: m[1] + '"***REDACTED***"', text)
    return re.sub(r"(<(?:password|username|token|secret)>).*?(</(?:password|username|token|secret)>)", r"\1***REDACTED***\2", text, flags=re.I | re.S)


def _sanitize(value: Any) -> Any:
    value = redact_data(value)
    if isinstance(value, dict):
        return {_redact(str(k)): "***REDACTED***" if _SECRET_NAME.search(str(k)) else _sanitize(v) for k, v in value.items()}
    if isinstance(value, list):
        cleaned, redact_next = [], False
        for item in value:
            cleaned.append("***REDACTED***" if redact_next else _sanitize(item))
            redact_next = isinstance(item, str) and item.startswith("-") and "=" not in item and bool(_SECRET_NAME.search(item))
        return cleaned
    return _redact(value) if isinstance(value, str) else value


def _result(success: bool, data: dict, code: str = "") -> ToolResult:
    return ToolResult(success, json.dumps(_sanitize(data), ensure_ascii=False), error_code=code)


def _private(name: str) -> bool:
    name = name.lower()
    return (name in _PRIVATE_NAMES or name.startswith((".env", "id_rsa", "id_ed25519"))
            or bool(re.search(r"(?:^|[._-])(?:secrets?|credentials?|private)(?:[._-]|$)", name))
            or Path(name).suffix in _PRIVATE_SUFFIXES)


def _linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _directory(root: str, subdir: str, *, read_only: bool = False) -> tuple[Path, Path]:
    if not isinstance(root, str) or not isinstance(subdir, str) or not subdir or "\0" in subdir:
        raise ValueError("root/subdir must be valid strings")
    base, cwd = _project_path(root, subdir)
    if not cwd.is_dir():
        raise ValueError("subdir must be an existing registered project directory")
    if read_only:
        parts = cwd.relative_to(base).parts
        if any(part.lower() in _SKIP_DIRS or _private(part) for part in parts):
            raise ValueError("private and generated directories are excluded")
    return base, cwd


def _read_bytes(root: str, base: Path, path: Path, maximum: int) -> bytes:
    _, resolved = _project_path(root, path.relative_to(base).as_posix())
    if resolved != path or _linked(path):
        raise ValueError("linked files are excluded")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("only regular files can be inspected")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError("file exceeds size limit or is not regular")
        payload = stream.read(maximum + 1)
    if len(payload) > maximum:
        raise ValueError("file grew beyond size limit")
    return payload


def _tool_environment() -> dict[str, str]:
    # Explicit allowlist: no model keys, OPC UA credentials, proxy auth or runtime hooks.
    env = {key: value for key, value in os.environ.items() if key.upper() in _ENV_NAMES}
    path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
    env[path_key] = os.pathsep.join(p for p in env.get(path_key, "").split(os.pathsep) if p and Path(p).is_absolute())
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1",
                "GOPROXY": "off", "GOSUMDB": "off", "GOTOOLCHAIN": "local",
                "npm_config_offline": "true", "npm_config_audit": "false", "npm_config_fund": "false"})
    return env


def _which(name: str, env: dict[str, str]) -> str | None:
    path = next((value for key, value in env.items() if key.upper() == "PATH"), "")
    suffixes = (".exe", ".cmd", ".bat") if _WINDOWS else ("",)
    if _WINDOWS and name not in {"npm", "mvn", "gradle"}:
        suffixes = (".exe",)
    # Absolute candidates prevent Windows which() from preferring the current directory.
    for directory in path.split(os.pathsep):
        if not directory or not Path(directory).is_absolute():
            continue
        for suffix in suffixes:
            candidate = Path(directory) / (name + suffix)
            found = shutil.which(str(candidate))
            if found and Path(found).is_file():
                return str(Path(found).resolve())
    return None


def _manifest_info(name: str, text: str) -> tuple[dict, dict, set[str]]:
    scripts: dict[str, str] = {}
    dependencies: set[str] = set()
    metadata: dict[str, Any] = {}
    if name == "package.json":
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("package.json must contain an object")
        raw_scripts = parsed.get("scripts", {})
        if isinstance(raw_scripts, dict):
            scripts = {str(k)[:100]: _redact(v)[:400] for k, v in list(raw_scripts.items())[:40] if isinstance(v, str)}
            metadata["scripts_truncated"] = len(raw_scripts) > 40
        for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            if isinstance(parsed.get(field), dict):
                dependencies.update(str(k)[:120] for k in parsed[field])
    elif name in {"pyproject.toml", "Cargo.toml"}:
        import tomllib
        parsed = tomllib.loads(text)
        if name == "pyproject.toml":
            project = parsed.get("project", {})
            metadata["requires_python"] = str(project.get("requires-python", ""))[:120]
            for dependency in project.get("dependencies", []):
                if isinstance(dependency, str):
                    match = re.match(r"[A-Za-z0-9_.-]+", dependency)
                    if match:
                        dependencies.add(match[0])
            poetry = parsed.get("tool", {}).get("poetry", {})
            dependencies.update(str(k) for k in poetry.get("dependencies", {}) if k != "python")
            for section in (project.get("scripts", {}), poetry.get("scripts", {})):
                if isinstance(section, dict):
                    scripts.update({str(k)[:100]: _redact(str(v))[:400] for k, v in list(section.items())[:40]})
            scripts = dict(list(scripts.items())[:40])
        else:
            dependencies.update(str(k) for k in parsed.get("dependencies", {}))
    elif name == "requirements.txt":
        for line in text.splitlines():
            match = re.match(r"\s*([A-Za-z0-9_.-]+)(?:\[|\s*[<>=!~;@]|\s*$)", line)
            if match:
                dependencies.add(match[1])
    metadata["dependencies"] = sorted(dependencies)[:100]
    metadata["dependencies_truncated"] = len(dependencies) > 100
    return metadata, scripts, dependencies


@tool("inspect_dev_project", "只读检查注册项目的开发清单、scripts、工具链与本地依赖线索；不安装、不联网。",
      _PATH_PROPERTIES, ["root"])
def inspect_dev_project(root: str, subdir: str = ".") -> ToolResult:
    base, cwd = _directory(root, subdir, read_only=True)
    manifests, scripts, stacks, warnings = [], {}, set(), []
    dependency_names: dict[str, set[str]] = {}
    total = 0
    for name, stack in _MANIFESTS.items():
        path = cwd / name
        if not path.exists():
            continue
        try:
            payload = _read_bytes(root, base, path, min(MANIFEST_MAX_BYTES, MANIFEST_TOTAL_BYTES - total))
            total += len(payload)
            text = payload.decode("utf-8-sig")
            stacks.add(stack)
            entry = {"path": path.relative_to(base).as_posix(), "bytes": len(payload),
                     "preview": _redact(text)[:2000], "preview_truncated": len(text) > 2000}
            try:
                metadata, available, deps = _manifest_info(name, text)
                entry.update(metadata)
                scripts[name] = available
                dependency_names[name] = deps
            except (ValueError, TypeError, AttributeError) as error:
                warnings.append({"path": name, "error": _redact(str(error))[:300]})
            manifests.append(entry)
        except (OSError, ValueError, UnicodeError) as error:
            warnings.append({"path": name, "error": _redact(str(error))[:300]})
    env = _tool_environment()
    toolchain = {name: _which(name, env) for name in PROGRAMS}
    missing = []
    expected = {"Node.js": ("node", "npm"), "Python": ("python", "python3"), "Go": ("go",),
                "Java/Maven": ("mvn",), "Java/Gradle": ("gradle",), "Rust": ("cargo",)}
    for stack in sorted(stacks):
        required = expected[stack]
        if stack == "Python":
            if not any(toolchain[item] for item in required):
                missing.append({"kind": "toolchain", "name": "python/python3"})
        else:
            missing.extend({"kind": "toolchain", "name": item} for item in required if not toolchain[item])
    for name in sorted(dependency_names.get("package.json", set()))[:100]:
        # Only normal npm names; never resolve dependency text as arbitrary paths.
        if not re.fullmatch(r"(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+", name) or ".." in name:
            continue
        module = cwd / "node_modules" / name
        try:
            _, resolved = _project_path(root, module.relative_to(base).as_posix())
            present = resolved.is_dir() and base in resolved.parents
        except ValueError:
            present = False
            warnings.append({"path": name, "error": "node dependency link escapes registered project"})
        if not present:
            missing.append({"kind": "node_package", "name": name})
    # Inspect only bounded dist-info filenames in project virtual environments.
    # Never import project modules or run Python/package-manager probes.
    python_deps = set().union(*(dependency_names.get(name, set()) for name in ("pyproject.toml", "requirements.txt")))
    installed, metadata_seen, metadata_complete = set(), False, True
    for venv_name in (".venv", "venv"):
        venv = cwd / venv_name
        if not venv.exists() or _linked(venv):
            continue
        sites = [venv / "Lib" / "site-packages"]
        library = venv / "lib"
        if library.is_dir() and not _linked(library):
            with os.scandir(library) as entries:
                versions = list(islice(entries, 21))
            metadata_complete = metadata_complete and len(versions) <= 20
            sites.extend(Path(entry.path) / "site-packages" for entry in versions[:20] if entry.name.startswith("python"))
        for site in sites:
            if not site.is_dir():
                continue
            relative = site.relative_to(base)
            if any(_linked(base.joinpath(*relative.parts[:i])) for i in range(1, len(relative.parts) + 1)):
                continue
            _, safe_site = _project_path(root, relative.as_posix())
            if safe_site != site:
                continue
            metadata_seen = True
            with os.scandir(site) as entries:
                distributions = list(islice(entries, 2001))
            metadata_complete = metadata_complete and len(distributions) <= 2000
            for entry in distributions[:2000]:
                if entry.name.endswith(".dist-info") and "-" in entry.name[:-10] and not _linked(Path(entry.path)):
                    package = entry.name[:-10].rsplit("-", 1)[0]
                    installed.add(re.sub(r"[-_.]+", "-", package).lower())
    if metadata_seen and metadata_complete:
        for name in sorted(python_deps)[:100]:
            if re.sub(r"[-_.]+", "-", name).lower() not in installed:
                missing.append({"kind": "python_package", "name": name})
    checks = {"python_packages": ("local venv dist-info names only; versions, markers and imports unverified" if metadata_seen and metadata_complete
                                  else "not verified: no complete local venv metadata; no imports executed"),
              "go_maven_gradle_cargo_packages": "not verified: no resolver or network access",
              "node_packages": "directory presence only; versions and transitive dependencies unverified"}
    return _result(True, {"root": root, "subdir": cwd.relative_to(base).as_posix(), "stacks": sorted(stacks),
                          "scripts": scripts, "manifests": manifests, "toolchain": toolchain,
                          "missing_dependencies": missing, "dependency_checks": checks, "warnings": warnings})


def _search_files(cwd: Path, state: dict):
    pending = [(cwd, 0)]
    while pending:
        directory, depth = pending.pop()
        if depth > 64:
            state["truncated"] = True
            continue
        try:
            with os.scandir(directory) as entries:
                remaining = SEARCH_MAX_ENTRIES - state["entries"]
                batch = list(islice(entries, remaining + 1))
            if len(batch) > remaining:
                state["truncated"] = True
                batch = batch[:remaining]
            state["entries"] += len(batch)
            for item in sorted(batch, key=lambda item: item.name):
                path = Path(item.path)
                if _private(item.name) or _linked(path):
                    continue
                if item.is_dir(follow_symlinks=False):
                    if item.name.lower() not in _SKIP_DIRS:
                        pending.append((path, depth + 1))
                elif item.is_file(follow_symlinks=False):
                    yield path
        except OSError:
            state["skipped"] += 1
        if state["entries"] >= SEARCH_MAX_ENTRIES:
            state["truncated"] = True
            break


@tool("project_search", "在注册项目内做有界精确文本搜索，返回文件、行号；跳过依赖、产物、私密文件及链接。",
      {**_PATH_PROPERTIES, "query": {"type": "string", "minLength": 1, "maxLength": 512},
       "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40}}, ["root", "query"])
def project_search(root: str, query: str, subdir: str = ".", limit: int = 40) -> ToolResult:
    base, cwd = _directory(root, subdir, read_only=True)
    if not isinstance(query, str) or not 1 <= len(query) <= 512 or any(c in query for c in "\0\r\n"):
        raise ValueError("query must be one literal line of 1..512 characters")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer in 1..200")
    matches = []
    state = {"entries": 0, "files": 0, "bytes": 0, "skipped": 0, "truncated": False}
    for path in _search_files(cwd, state):
        try:
            maximum = min(SEARCH_FILE_BYTES, SEARCH_TOTAL_BYTES - state["bytes"])
            if maximum <= 0:
                state["truncated"] = True
                break
            if path.stat().st_size > maximum and maximum < SEARCH_FILE_BYTES:
                state["truncated"] = True
                continue
            payload = _read_bytes(root, base, path, maximum)
            state["bytes"] += len(payload)
            state["files"] += 1
            if b"\0" in payload:
                state["skipped"] += 1
                continue
            text = payload.decode("utf-8-sig")
        except (OSError, ValueError, UnicodeError):
            state["skipped"] += 1
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if query in line:
                matches.append({"path": path.relative_to(base).as_posix(), "line": number,
                                "text": _redact(line)[:1000]})
                if len(matches) == limit:
                    state["truncated"] = True
                    break
        if len(matches) == limit:
            break
    return _result(True, {"root": root, "query": _redact(query), "matches": matches, **state})


def _command(argv: list[str], cwd: Path, base: Path, env: dict[str, str]) -> list[str]:
    if not isinstance(argv, list) or not 1 <= len(argv) <= 128 or any(not isinstance(a, str) or not a or len(a) > 8192 or "\0" in a or "\r" in a or "\n" in a for a in argv):
        raise ValueError("argv must contain 1..128 nonempty string arguments without control characters")
    if sum(map(len, argv)) > 30000 or argv[0] not in PROGRAMS:
        raise ValueError("only python/python3/node/npm/go/mvn/gradle/cargo program names are allowed")
    name = argv[0]
    executable = _which(name, env)
    if not executable and name in {"mvn", "gradle"}:
        wrapper = cwd / (("mvnw" if name == "mvn" else "gradlew") + (".cmd" if _WINDOWS and name == "mvn" else ".bat" if _WINDOWS else ""))
        if wrapper.is_file():
            # Re-resolve and reject symlink/junction escapes before any wrapper runs.
            relative = wrapper.relative_to(base)
            if any(_linked(base.joinpath(*relative.parts[:i])) for i in range(1, len(relative.parts) + 1)):
                raise ValueError("linked project wrappers are excluded")
            resolved = wrapper.resolve()
            if base not in resolved.parents:
                raise ValueError("wrapper escapes registered project")
            executable = str(resolved)
    if not executable:
        raise FileNotFoundError(f"development tool not found: {name}")
    args = argv[1:]
    if name == "mvn" and "-o" not in args and "--offline" not in args:
        args = ["-o", *args]
    elif name in {"gradle", "cargo"} and "--offline" not in args:
        args = ["--offline", *args]
    if _WINDOWS and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        # CreateProcess may invoke cmd for batch files even with shell=False.
        # Reject quoting, expansion, redirection and control operators in EVERY token.
        if any(_BATCH_UNSAFE.search(arg) for arg in [executable, *args]):
            raise ValueError("Windows batch arguments contain unsafe cmd metacharacters")
        if name not in {"npm", "mvn", "gradle"}:
            raise ValueError("batch program is not an allowed development wrapper")
    return [executable, *args]


class _WindowsJob:
    def __init__(self):
        import ctypes
        from ctypes import wintypes as w

        class Limits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ("ReadOperationCount", "WriteOperationCount",
                        "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Limits), ("IoInfo", Counters), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class ThreadEntry(ctypes.Structure):
            _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ThreadID", w.DWORD),
                        ("th32OwnerProcessID", w.DWORD), ("tpBasePri", w.LONG), ("tpDeltaPri", w.LONG), ("dwFlags", w.DWORD)]

        self.ctypes = ctypes
        self.ThreadEntry = ThreadEntry
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([w.LPVOID, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "CreateToolhelp32Snapshot": ([w.DWORD, w.DWORD], w.HANDLE),
            "Thread32First": ([w.HANDLE, ctypes.POINTER(ThreadEntry)], w.BOOL),
            "Thread32Next": ([w.HANDLE, ctypes.POINTER(ThreadEntry)], w.BOOL),
            "OpenThread": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "ResumeThread": ([w.HANDLE], w.DWORD),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # Kill every descendant when this job closes.
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def start(self, process):
        ctypes, api = self.ctypes, self.api
        if not api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        snapshot = api.CreateToolhelp32Snapshot(4, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = self.ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            found = api.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == process.pid:
                    thread = api.OpenThread(2, False, entry.th32ThreadID)
                    if not thread:
                        raise ctypes.WinError(ctypes.get_last_error())
                    try:
                        if api.ResumeThread(thread) == 0xFFFFFFFF:
                            raise ctypes.WinError(ctypes.get_last_error())
                    finally:
                        api.CloseHandle(thread)
                    return
                found = api.Thread32Next(snapshot, ctypes.byref(entry))
            raise OSError("Cannot resume the suspended development process")
        finally:
            api.CloseHandle(snapshot)

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def _kill_tree(process: subprocess.Popen, job=None) -> None:
    if job is not None:
        job.close()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()


def _run(argv: list[str], cwd: Path, timeout: int, env: dict[str, str], output_encoding: str = "auto") -> dict:
    started = time.monotonic()
    captured = bytearray()
    overflow = threading.Event()
    errors: list[str] = []
    job = _WindowsJob() if _WINDOWS else None
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 4} if _WINDOWS else {"start_new_session": True}
    try:
        process = subprocess.Popen(argv, cwd=str(cwd), env=env, shell=False, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options)
    except BaseException:
        if job is not None:
            job.close()
        raise

    def drain() -> None:
        try:
            while True:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break
                remaining = OUTPUT_BYTES - len(captured)
                captured.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    overflow.set()
        except OSError as error:
            errors.append(str(error))
        finally:
            process.stdout.close()

    reader = None
    timed_out = False
    try:
        if job is not None:
            job.start(process)
        reader = threading.Thread(target=drain, name="dev-command-output", daemon=True)
        reader.start()
        process.wait(timeout=max(0.01, timeout - (time.monotonic() - started)))
        reader.join(timeout=max(0, timeout - (time.monotonic() - started)))
        timed_out = reader.is_alive()
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            if timed_out or process.poll() is None:
                _kill_tree(process, job)
        finally:
            if job is not None:
                job.close()
            try:
                process.wait(timeout=5)
            finally:
                if reader is not None and reader.ident is not None:
                    reader.join(timeout=1)
                else:
                    process.stdout.close()
    # Redact before truncating so a credential straddling the boundary cannot leak.
    # A partial trailing line may contain only a prefix of a key: omit that line.
    payload = bytes(captured)
    if overflow.is_set():
        payload = payload[:max(payload.rfind(b"\n"), 0)].rstrip(b"\r")
    encoding = "utf-8" if output_encoding == "auto" else output_encoding
    try:
        output = payload.decode(encoding)
    except UnicodeDecodeError:
        if output_encoding == "auto" and _WINDOWS:
            import ctypes
            encoding = f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        output = payload.decode(encoding, errors="replace")
    output = _redact(output)
    return {"exit_code": process.returncode, "duration_seconds": round(time.monotonic() - started, 6),
            "command": argv, "output": output[:OUTPUT_BYTES], "output_encoding": encoding,
            "output_truncated": overflow.is_set() or len(output) > OUTPUT_BYTES,
            "timed_out": timed_out, "output_error": _redact("; ".join(errors))[:300]}


@tool("run_project_command", "经本次可信宿主确认，在注册项目内执行开发程序的本地构建/测试；精简环境、有界输出，非沙箱。",
      {**_PATH_PROPERTIES, "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 128},
       "timeout": {"type": "integer", "minimum": 5, "maximum": 300, "default": 120},
       "output_encoding": {"type": "string", "default": "auto", "description": "auto 优先 UTF-8，Windows 非 UTF-8 输出使用本机 OEM 代码页；也可指定 gb18030 等编码"}}, ["root", "argv"])
def run_project_command(root: str, argv: list[str], subdir: str = ".", timeout: int = 120, output_encoding: str = "auto") -> ToolResult:
    started = time.monotonic()
    try:
        base, cwd = _directory(root, subdir)
        if type(timeout) is not int or not 5 <= timeout <= 300:
            raise ValueError("timeout must be an integer in 5..300 seconds")
        if not isinstance(output_encoding, str) or not 1 <= len(output_encoding) <= 80:
            raise ValueError("output_encoding must be auto or a text encoding name")
        if output_encoding != "auto":
            try:
                codecs.lookup(output_encoding)
                b"validation".decode(output_encoding, errors="ignore")
            except (LookupError, UnicodeError) as error:
                raise ValueError("output_encoding must be a supported text encoding") from error
        env = _tool_environment()
        command = _command(argv, cwd, base, env)
        data = _run(command, cwd, timeout, env, output_encoding)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _result(False, {"exit_code": None, "duration_seconds": round(time.monotonic() - started, 6),
                               "command": argv, "timed_out": False, "output": _redact(str(error))[:1000]}, "COMMAND_REJECTED")
    success = data["exit_code"] == 0 and not data["timed_out"] and not data["output_error"]
    data["cwd"] = cwd.relative_to(base).as_posix()
    return _result(success, data, "" if success else "COMMAND_TIMEOUT" if data["timed_out"] else "COMMAND_FAILED")
