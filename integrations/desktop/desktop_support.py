"""File safety and an asynchronous, Tk-free NDJSON bridge client."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
from typing import Any


class FileConflictError(OSError):
    """The file changed after it was opened; overwriting is unsafe."""


def confined_path(root: Path, path: Path) -> Path:
    """Reject traversal, links, junctions and special files within a project."""
    root = root.resolve(strict=True)
    candidate = Path(os.path.abspath(path if path.is_absolute() else root / path))
    if not candidate.is_relative_to(root):
        raise PermissionError("文件必须位于当前项目内")
    current = root
    for part in candidate.relative_to(root).parts:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError("不允许通过符号链接或目录联接访问文件")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise PermissionError("文件路径超出当前项目")
    return resolved


def _snapshot(path: Path) -> tuple[bytes, tuple]:
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise PermissionError("仅支持普通文件，不支持硬链接")
        data = stream.read(4 * 1024 * 1024 + 1)
        after = os.fstat(stream.fileno())
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("编辑器支持最大 4 MiB 的 UTF-8 文本")
    stamp = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
    if stamp(info) != stamp(after):
        raise FileConflictError("文件正在被外部修改，请重新打开")
    return data, (*stamp(after), hashlib.sha256(data).digest())


class Document:
    """An existing UTF-8 document with optimistic external-change detection."""

    def __init__(self, root: Path, path: Path):
        self.root = root.resolve(strict=True)
        self.path = confined_path(self.root, path)
        data, self.fingerprint = _snapshot(self.path)
        self.bom = data.startswith(b"\xef\xbb\xbf")
        text = data.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError("这是二进制文件，无法作为 UTF-8 文本编辑")
        self.newline = "\r\n" if "\r\n" in text else "\n"
        self.text = text.replace("\r\n", "\n").replace("\r", "\n")

    def save(self, text: str) -> None:
        def unchanged() -> None:
            try:
                path = confined_path(self.root, self.path)
                if _snapshot(path)[1] != self.fingerprint:
                    raise FileConflictError("外部程序已修改此文件，保存已中止。请先比较或重新加载。")
            except (FileNotFoundError, PermissionError) as error:
                raise FileConflictError("文件已删除或路径发生变化，保存已中止") from error

        unchanged()
        payload = text.replace("\n", self.newline).encode("utf-8")
        if self.bom:
            payload = b"\xef\xbb\xbf" + payload
        if len(payload) > 4 * 1024 * 1024:
            raise ValueError("保存内容超过 4 MiB 上限")
        descriptor, temporary = tempfile.mkstemp(prefix=".workbench-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, stat.S_IMODE(self.path.stat().st_mode))
            unchanged()  # Check again immediately before the atomic replacement.
            os.replace(temporary, self.path)
            saved, fingerprint = _snapshot(self.path)
            if saved != payload:
                raise FileConflictError("文件在保存时被外部程序再次修改，请比较后重新加载")
            self.fingerprint = fingerprint
            self.text = text
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def encode_request(request_id: str, method: str, params: dict) -> str:
    frame = json.dumps({"id": request_id, "method": method, "params": params},
                       ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    if len(frame.encode("utf-8")) > 8 * 1024 * 1024:
        raise ValueError("请求超过桥接的 8 MiB 上限")
    return frame


def decode_frame(line: str) -> dict:
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("桥接消息必须为 JSON 对象")
    if isinstance(value.get("event"), str):
        return value
    if "id" not in value or ("result" in value) == ("error" in value):
        raise ValueError("桥接回复必须包含 id 和 result/error")
    return value


def app_data_home() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return (base / "AgentWorkbench").resolve()


class BridgeClient:
    """Workers only publish queue entries; all UI work belongs to the caller."""

    def __init__(self, core: Path, project: Path, data_dir: Path, events: queue.Queue,
                 python: str = sys.executable):
        self.core = core.resolve()
        self.project = project.resolve()
        self.data_dir = data_dir.resolve()
        if self.data_dir.is_relative_to(self.core) or self.data_dir.is_relative_to(self.project):
            raise ValueError("运行数据目录必须位于核心源码和当前项目之外，请使用每用户数据目录。")
        self.python = python
        self.events = events
        self.process: subprocess.Popen | None = None
        self.outgoing: queue.Queue = queue.Queue()
        self.closing = threading.Event()
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.approvals: set[str] = set()
        self.started = False

    def _emit(self, kind: str, data: Any) -> None:
        self.events.put((self, kind, data))

    def start(self) -> None:
        if self.started:
            raise RuntimeError("桥接客户端已启动")
        self.started = True
        threading.Thread(target=self._serve, name="desktop-bridge", daemon=True).start()

    def send(self, method: str, params: dict | None = None) -> str:
        request_id = uuid.uuid4().hex
        frame = encode_request(request_id, method, params or {})
        with self.lock:
            if self.closing.is_set() or self.stopped.is_set():
                raise RuntimeError("Agent 桥接已关闭")
            self.outgoing.put(frame)
        return request_id

    def answer_approval(self, approval_id: str, allowed: bool) -> None:
        with self.lock:
            self.approvals.discard(approval_id)
            if not self.closing.is_set() and not self.stopped.is_set():
                self.outgoing.put(encode_request(uuid.uuid4().hex, "approval",
                                                {"approval_id": approval_id, "allowed": allowed is True}))

    def _write(self, process: subprocess.Popen) -> None:
        try:
            while True:
                frame = self.outgoing.get()
                if frame is None:
                    break
                process.stdin.write(frame)
                process.stdin.flush()
        except (OSError, ValueError) as error:
            self._emit("log", f"桥接写入结束：{error}")
        finally:
            try:
                process.stdin.close()
            except (OSError, ValueError):
                pass

    def _stderr(self, process: subprocess.Popen) -> None:
        try:
            for line in process.stderr:
                self._emit("log", line.rstrip())
        except (OSError, ValueError, UnicodeError):
            pass

    def _serve(self) -> None:
        process = None
        try:
            bridge = self.core / "ide_bridge.py"
            if not bridge.is_file():
                raise FileNotFoundError(f"未找到桥接程序：{bridge}。请用 --core 指向 Agent 核心目录。")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            environment = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
            if getattr(sys, "frozen", False) and self.python == sys.executable:
                runtime = Path(sys.executable).with_name("AgentRuntime.exe")
                command = [str(runtime), "--bridge"]
            else:
                command = [self.python, "-B", "-u", str(bridge)]
            process = subprocess.Popen(
                [*command, "--project", str(self.project), "--data-dir", str(self.data_dir)], cwd=str(self.core), shell=False,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="strict", bufsize=1, env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with self.lock:
                self.process = process
            threading.Thread(target=self._write, args=(process,), daemon=True).start()
            threading.Thread(target=self._stderr, args=(process,), daemon=True).start()
            self._emit("connected", None)
            for line in process.stdout:
                if not line.strip():
                    continue
                try:
                    message = decode_frame(line)
                except (ValueError, TypeError) as error:
                    self._emit("log", f"忽略无效桥接帧：{error}")
                    continue
                if message.get("event") == "approval":
                    data = message.get("data")
                    if not isinstance(data, dict) or not isinstance(data.get("approval_id"), str):
                        self._emit("log", "授权事件缺少有效 approval_id")
                        continue
                    with self.lock:
                        if self.closing.is_set():
                            continue  # EOF also denies approvals in the core.
                        self.approvals.add(data["approval_id"])
                self._emit("message", message)
        except (OSError, ValueError, UnicodeError) as error:
            self._emit("log", f"Agent 桥接不可用：{error}")
        finally:
            self.stopped.set()
            self.close()
            self._emit("disconnected", process.poll() if process else None)

    def close(self) -> None:
        """Deny pending approvals, send cancel, then EOF; never wait in the UI."""
        with self.lock:
            if self.closing.is_set():
                return
            self.closing.set()
            for approval_id in self.approvals:
                self.outgoing.put(encode_request(uuid.uuid4().hex, "approval",
                                                {"approval_id": approval_id, "allowed": False}))
            self.approvals.clear()
            self.outgoing.put(encode_request(uuid.uuid4().hex, "cancel", {}))
            self.outgoing.put(None)
        threading.Thread(target=self._reap, name="desktop-shutdown", daemon=True).start()

    def _reap(self) -> None:
        # Startup may still be inside Popen when close is requested.
        process = self.process
        if process is None:
            self.stopped.wait(2)
            process = self.process
        if process is None:
            return
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        finally:
            self.stopped.set()
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
