"""UTF-8 newline JSON host bridge; stdout is protocol only."""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
import threading
import uuid
from pathlib import Path

from runtime_support import ensure_utf8_stdio, redact_data, redact_secrets

MAX_LINE = 8 * 1024 * 1024


class Bridge:
    def __init__(self, project, data_dir, output=None):
        self.output = output or sys.stdout
        self.write_lock = threading.Lock()
        self.approval_lock = threading.Lock()
        self.approvals = {}
        self.active_id = None
        self.worker = None
        self.closed = threading.Event()
        from ide_service import HostCore
        self.core = HostCore(project, data_dir, emit=self.event, approval=self.authorize)

    def send(self, message):
        with self.write_lock:
            self.output.write(json.dumps(redact_data(message), ensure_ascii=False) + "\n")
            self.output.flush()

    def event(self, event, data):
        self.send({"event": event, "request_id": self.active_id, "data": data})

    def authorize(self, operation):
        approval_id = uuid.uuid4().hex
        signal = threading.Event()
        entry = {"signal": signal, "allowed": False}
        with self.approval_lock:
            if self.closed.is_set():
                return False
            self.approvals[approval_id] = entry
        try:
            self.event("approval", {"approval_id": approval_id, "operation": operation})
            signal.wait(timeout=180)
            return entry["allowed"] is True and not self.closed.is_set() and not self.core.cancelled.is_set()
        finally:
            with self.approval_lock:
                self.approvals.pop(approval_id, None)

    def handle(self, request):
        request_id = request.get("id")
        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
            raise ValueError("请求需要字符串或数字 id")
        method, params = request.get("method"), request.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise ValueError("method/params 格式无效")
        if method == "approval":
            with self.approval_lock:
                entry = self.approvals.get(params.get("approval_id"))
                if entry is None:
                    raise ValueError("授权已过期或不存在")
                entry["allowed"] = params.get("allowed") is True
                entry["signal"].set()
            self.send({"id": request_id, "result": {"accepted": True}})
            return
        if method == "cancel":
            result = self.core.dispatch("cancel")
            with self.approval_lock:
                for entry in self.approvals.values():
                    entry["allowed"] = False
                    entry["signal"].set()
            self.send({"id": request_id, "result": result})
            return
        if method in {"run", "team_run", "call", "plugin_connect"}:
            if self.worker is not None and self.worker.is_alive():
                raise ValueError("已有任务运行中，请先停止或等待")
            self.core.cancelled.clear()
            self.active_id = request_id
            self.worker = threading.Thread(target=self.execute, args=(request_id, method, params), daemon=True)
            self.worker.start()
            return
        if self.worker is not None and self.worker.is_alive() and method in {"skills_refresh", "memory", "model_set", "models_set"}:
            raise ValueError("请等待当前任务结束后再更改记忆或刷新 Skills")
        self.execute(request_id, method, params)

    def execute(self, request_id, method, params):
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = self.core.dispatch(method, params, prepared=True)
            self.send({"id": request_id, "result": result})
        except Exception as error:
            self.send({"id": request_id, "error": {"message": redact_secrets(f"{type(error).__name__}: {error}")}})

    def close(self):
        self.closed.set()
        self.core.cancelled.set()
        with self.approval_lock:
            for entry in self.approvals.values():
                entry["allowed"] = False
                entry["signal"].set()
        self.core.close()
        if self.worker is not None:
            self.worker.join(timeout=2)


def main():
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Agent Workbench 本地可视化桥接")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    output = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        bridge = Bridge(args.project, args.data_dir, output)
    try:
        while True:
            line = sys.stdin.buffer.readline(MAX_LINE + 1)
            if not line:
                break
            if len(line) > MAX_LINE:
                bridge.send({"id": None, "error": {"message": "请求超过 8 MiB，连接关闭"}})
                break
            request = None
            try:
                request = json.loads(line.decode("utf-8"))
                if not isinstance(request, dict):
                    raise ValueError("请求必须为对象")
                bridge.handle(request)
            except Exception as error:
                bridge.send({"id": request.get("id") if isinstance(request, dict) else None,
                             "error": {"message": redact_secrets(f"{type(error).__name__}: {error}")}})
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
