"""Standalone Chinese Tk workbench for the shared Agent IDE bridge.

Launch: python integrations/desktop/workbench.py --project <absolute-directory>
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

# The launcher keeps generated files out of the source tree, including import caches.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

if __package__:
    from .desktop_support import BridgeClient, Document, FileConflictError, app_data_home, confined_path
else:
    from desktop_support import BridgeClient, Document, FileConflictError, app_data_home, confined_path


BG = "#171c26"
PANEL = "#202735"
TEXT = "#e4eaf3"
MUTED = "#a4b3c9"
ACCENT = "#86b7ff"


def pretty(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def text_area(parent: tk.Misc, *, editable: bool = False, height: int = 10,
              wrap: str = "word", code: bool = False) -> tk.Text:
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True, padx=6, pady=6)
    widget = tk.Text(frame, height=height, wrap=wrap, undo=editable, maxundo=200,
                     background=BG, foreground=TEXT, insertbackground=TEXT,
                     selectbackground="#34557e", relief="flat", borderwidth=0,
                     padx=12, pady=10, font=("Consolas" if code else "Microsoft YaHei UI", 11))
    scroll = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
    widget.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    if wrap == "none":
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=widget.xview)
        widget.configure(xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
    widget.pack(fill="both", expand=True)
    if not editable:
        widget.configure(state="disabled")
    return widget


def set_text(widget: tk.Text, text: str, *, editable: bool = False) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    if not editable:
        widget.configure(state="disabled")


def append_text(widget: tk.Text, text: str) -> None:
    widget.configure(state="normal")
    widget.insert("end", text)
    # Bound long-lived logs/transcripts without displaying fabricated content.
    if int(widget.index("end-1c").split(".")[0]) > 8000:
        widget.delete("1.0", "1001.0")
    widget.see("end")
    widget.configure(state="disabled")


if __package__:
    from .capabilities_ui import CapabilitiesUI
    from .models_ui import ModelsUI, RUN_MODES
else:
    from capabilities_ui import CapabilitiesUI
    from models_ui import ModelsUI, RUN_MODES


class Workbench(ModelsUI, CapabilitiesUI):
    _text_area = staticmethod(text_area)
    _set_text = staticmethod(set_text)
    _append_text = staticmethod(append_text)

    def __init__(self, root: tk.Tk, project: Path | None = None, *, core: Path | None = None,
                 python: str = sys.executable, data_dir: Path | None = None):
        self.root = root
        self.core = (core or Path(__file__).resolve().parents[2]).expanduser().resolve()
        self.python = python
        self.data_dir = (data_dir or app_data_home()).expanduser().resolve()
        self.project: Path | None = None
        self.document: Document | None = None
        self.events: queue.Queue = queue.Queue()
        self.bridge: BridgeClient | None = None
        self.clients: list[BridgeClient] = []
        self.pending: dict[str, tuple] = {}
        self.connected = False
        self.closing = False
        self.active = False
        self.session_id: str | None = None
        self.status: dict = {}
        self.tools: list[dict] = []
        self.skill_items: dict[str, dict] = {}
        self.session_items: dict[str, dict] = {}
        self.memory_items: dict[str, dict] = {}
        self.tree_paths: dict[str, Path] = {}
        self.tree_generation = 0
        self.skill_generation = 0
        self.memory_generation = 0
        self.approval_queue: list[tuple[BridgeClient, dict]] = []
        self.approval_prompt = False
        self.after_ids: set[str] = set()
        self._init_models_ui()
        from model_settings import atomic_json
        if __package__:
            from .preferences import THEMES, mcp_template
        else:
            from preferences import THEMES, mcp_template
        self.themes, self.mcp_template, self.atomic_json = THEMES, mcp_template, atomic_json
        self.theme = tk.StringVar(value="昏暗")
        try:
            saved = json.loads((self.data_dir / "preferences.json").read_text(encoding="utf-8"))
            if saved.get("theme") in THEMES:
                self.theme.set(saved["theme"])
        except (OSError, ValueError, AttributeError):
            pass
        self._configure_style()
        self._build()
        self.apply_theme(save=False)
        icon = Path(__file__).resolve().parent / "assets" / "agent.png"
        if icon.exists():
            self.icon = tk.PhotoImage(file=str(icon))
            self.root.iconphoto(True, self.icon)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Control-s>", lambda event: self.save_document())
        self.root.bind("<Control-o>", lambda event: self.choose_project())
        self.root.bind("<Control-Return>", lambda event: self.run_task())
        self.root.bind("<Destroy>", self._destroyed, add="+")
        self._schedule(40, self._drain)
        if project is not None:
            self.set_project(project)
        else:
            self._log("请打开项目。模型 Key 仅从核心进程环境读取，界面不保存 Key。")

    def _schedule(self, delay: int | None, callback: Callable) -> None:
        identifier = ""

        def invoke() -> None:
            self.after_ids.discard(identifier)
            callback()
        identifier = self.root.after_idle(invoke) if delay is None else self.root.after(delay, invoke)
        self.after_ids.add(identifier)

    def _cancel_timers(self) -> None:
        for identifier in self.after_ids:
            try:
                self.root.after_cancel(identifier)
            except tk.TclError:
                pass
        self.after_ids.clear()

    def _destroyed(self, event: Any) -> None:
        if event.widget is self.root:
            self.closing = True
            self._cancel_timers()
            for client in self.clients:
                client.close()

    def _configure_style(self) -> None:
        self.root.title("Agent 工作台")
        self.root.geometry("1440x900")
        self.root.minsize(1080, 700)
        self.root.configure(background=BG)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=PANEL, foreground=TEXT, font=("Microsoft YaHei UI", 10))
        style.configure("TFrame", background=PANEL)
        style.configure("TLabel", background=PANEL, foreground=TEXT)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 15, "bold"), foreground=ACCENT)
        style.configure("TButton", padding=(10, 6), background="#303e53", foreground=TEXT)
        style.map("TButton", background=[("active", "#405a7b"), ("disabled", PANEL)],
                  foreground=[("disabled", "#77849a")])
        style.configure("TEntry", fieldbackground=BG, foreground=TEXT, insertcolor=TEXT)
        style.configure("TCombobox", fieldbackground=BG, foreground=TEXT, arrowcolor=TEXT)
        style.map("TCombobox", fieldbackground=[("readonly", BG)], foreground=[("readonly", TEXT)])
        style.configure("Treeview", background=BG, fieldbackground=BG, foreground=TEXT,
                        rowheight=28, borderwidth=0)
        style.configure("Treeview.Heading", background=PANEL, foreground=MUTED)
        style.map("Treeview", background=[("selected", "#34557e")])
        style.configure("TNotebook", background=PANEL, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(10, 8), background=PANEL, foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", "#303e53")], foreground=[("selected", TEXT)])
        style.configure("TPanedwindow", background=BG)

    def _build(self) -> None:
        toolbar = ttk.Frame(self.root, padding=(12, 9))
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Agent 工作台", style="Title.TLabel").pack(side="left", padx=(0, 16))
        self.project_button = ttk.Button(toolbar, text="打开项目", command=self.choose_project)
        self.project_button.pack(side="left", padx=3)
        ttk.Button(toolbar, text="自动升级", command=self.open_upgrade).pack(side="left", padx=3)
        ttk.Button(toolbar, text="刷新文件", command=self.refresh_tree).pack(side="left", padx=3)
        ttk.Button(toolbar, text="导入目录", command=self.open_imports).pack(side="left", padx=3)
        self.project_label = ttk.Label(toolbar, text="尚未打开项目", style="Muted.TLabel")
        self.project_label.pack(side="left", padx=12)
        ttk.Button(toolbar, text="重新连接", command=self.reconnect).pack(side="right")
        self.status_label = ttk.Label(self.root, text="等待打开项目", padding=(14, 6), style="Muted.TLabel")
        self.status_label.pack(fill="x")
        vertical = ttk.Panedwindow(self.root, orient="vertical")
        vertical.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        main = ttk.Panedwindow(vertical, orient="horizontal")
        vertical.add(main, weight=8)
        left, center, right = ttk.Frame(main, width=210), ttk.Frame(main, width=540), ttk.Frame(main, width=580)
        main.add(left, weight=1)
        main.add(center, weight=4)
        main.add(right, weight=4)
        ttk.Label(left, text="项目文件", padding=8).pack(anchor="w")
        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True)
        self.file_tree = ttk.Treeview(tree_frame, show="tree", selectmode="browse")
        tree_scroll = ttk.Scrollbar(tree_frame, command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=tree_scroll.set)
        tree_scroll.pack(side="right", fill="y")
        self.file_tree.pack(fill="both", expand=True)
        self.file_tree.bind("<<TreeviewOpen>>", self._expand_tree)
        self.file_tree.bind("<Double-1>", self._open_tree_file)
        self.file_tree.bind("<Return>", self._open_tree_file)
        ttk.Label(left, text="双击打开 · Ctrl+S 保存", style="Muted.TLabel", padding=8).pack(anchor="w")
        editor_bar = ttk.Frame(center)
        editor_bar.pack(fill="x", padx=6, pady=6)
        self.file_label = ttk.Label(editor_bar, text="选择 UTF-8 文件")
        self.file_label.pack(side="left", fill="x", expand=True)
        ttk.Button(editor_bar, text="保存", command=self.save_document).pack(side="right", padx=3)
        ttk.Button(editor_bar, text="重新加载", command=self.reload_document).pack(side="right", padx=3)
        self.editor = text_area(center, editable=True, wrap="none", code=True)
        self.editor.configure(state="disabled")
        self.editor.bind("<<Modified>>", self._editor_changed)
        self.notebook = ttk.Notebook(right)
        self.notebook.pack(fill="both", expand=True, padx=4, pady=4)
        self.tabs = {}
        for name in ("聊天", "AI团队", "工具", "Skills", "会话", "记忆", "环境"):
            tab = ttk.Frame(self.notebook)
            self.notebook.add(tab, text=name)
            self.tabs[name] = tab
        self._build_chat()
        self._build_tools()
        self._build_skills()
        self._build_sessions()
        self._build_memory()
        self._build_environment()
        self._build_team()
        self._build_capabilities()
        log_frame = ttk.Frame(vertical)
        vertical.add(log_frame, weight=1)
        log_bar = ttk.Frame(log_frame)
        log_bar.pack(fill="x")
        ttk.Label(log_bar, text="运行日志", padding=(8, 3)).pack(side="left")
        ttk.Button(log_bar, text="清空", command=lambda: set_text(self.log, "")).pack(side="right")
        self.log = text_area(log_frame, height=5)
        self._set_busy(False)

    def open_upgrade(self) -> None:
        if __package__:
            from .upgrade_ui import open_upgrade
        else:
            from upgrade_ui import open_upgrade
        open_upgrade(self)

    def _build_chat(self) -> None:
        tab = self.tabs["聊天"]
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        self.session_label = ttk.Label(bar, text="新会话", style="Muted.TLabel")
        self.session_label.pack(side="left", fill="x", expand=True)
        self.new_session_button = ttk.Button(bar, text="新会话", command=self.new_session)
        self.new_session_button.pack(side="right")
        self.chat = text_area(tab)
        ttk.Label(tab, text="任务", padding=(10, 0)).pack(anchor="w")
        self.task = text_area(tab, editable=True, height=4)
        options = ttk.Frame(tab, padding=6)
        options.pack(fill="x")
        mode = ttk.Frame(options)
        mode.pack(fill="x", pady=(0, 5))
        ttk.Label(mode, text="运行模式").pack(side="left", padx=(0, 8))
        self.run_mode = tk.StringVar(value=RUN_MODES[0])
        self.run_mode_combo = ttk.Combobox(mode, textvariable=self.run_mode, values=RUN_MODES, state="readonly")
        self.run_mode_combo.pack(side="left", fill="x", expand=True)
        self.run_mode_combo.bind("<<ComboboxSelected>>", self._run_mode_changed)
        ttk.Label(options, text="允许工具（逗号分隔；留空使用核心策略）", style="Muted.TLabel").pack(anchor="w")
        self.allowed_tools = ttk.Entry(options)
        self.allowed_tools.pack(fill="x", pady=5)
        actions = ttk.Frame(tab, padding=6)
        actions.pack(fill="x")
        self.run_button = ttk.Button(actions, text="运行  Ctrl+Enter", command=self.run_task)
        self.run_button.pack(side="left", padx=3)
        self.stop_button = ttk.Button(actions, text="停止", command=self.stop_task)
        self.stop_button.pack(side="left", padx=3)
        self.run_label = ttk.Label(actions, text="就绪", style="Muted.TLabel")
        self.run_label.pack(side="right")

    def _build_tools(self) -> None:
        tab = self.tabs["工具"]
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        self.tool_query = ttk.Entry(bar)
        self.tool_query.pack(side="left", fill="x", expand=True)
        self.tool_query.bind("<KeyRelease>", lambda event: self._filter_tools())
        ttk.Button(bar, text="刷新", command=self.refresh_tools).pack(side="right", padx=4)
        self.tool_tree = ttk.Treeview(tab, columns=("name",), show="headings", height=5, selectmode="browse")
        self.tool_tree.heading("name", text="可执行工具（来自核心）")
        self.tool_tree.pack(fill="both", expand=True, padx=6)
        self.tool_tree.bind("<<TreeviewSelect>>", self._select_tool)
        self.tool_description = text_area(tab, height=4)
        ttk.Label(tab, text="JSON 参数", padding=(10, 0)).pack(anchor="w")
        self.tool_arguments = text_area(tab, editable=True, code=True, height=5)
        set_text(self.tool_arguments, "{}", editable=True)
        self.call_button = ttk.Button(tab, text="执行选中工具", command=self.call_tool)
        self.call_button.pack(anchor="e", padx=8, pady=4)
        self.tool_output = text_area(tab, height=5)

    def _build_skills(self) -> None:
        tab = self.tabs["Skills"]
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        self.skill_query = ttk.Entry(bar)
        self.skill_query.pack(side="left", fill="x", expand=True)
        self.skill_query.bind("<Return>", lambda event: self.search_skills())
        ttk.Button(bar, text="搜索", command=self.search_skills).pack(side="right", padx=4)
        self.skill_tree = ttk.Treeview(tab, columns=("name",), show="headings", height=7, selectmode="browse")
        self.skill_tree.heading("name", text="技能说明")
        self.skill_tree.pack(fill="both", expand=True, padx=6)
        self.skill_tree.bind("<<TreeviewSelect>>", self._select_skill)
        self.skill_tree.bind("<Double-1>", lambda event: self.load_skill())
        self.load_skill_button = ttk.Button(tab, text="读取选中技能正文", command=self.load_skill)
        self.load_skill_button.pack(anchor="e", padx=8, pady=6)
        self.skill_body = text_area(tab, height=18)

    def _build_sessions(self) -> None:
        tab = self.tabs["会话"]
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新会话", command=self.refresh_sessions).pack(side="left")
        self.restore_button = ttk.Button(bar, text="恢复选中会话", command=self.restore_session)
        self.restore_button.pack(side="right")
        self.session_tree = ttk.Treeview(tab, columns=("id", "updated"), show="headings", selectmode="browse")
        self.session_tree.heading("id", text="会话 ID")
        self.session_tree.heading("updated", text="更新时间")
        self.session_tree.column("id", width=180)
        self.session_tree.column("updated", width=160)
        self.session_tree.pack(fill="both", expand=True, padx=6, pady=6)
        self.session_tree.bind("<Double-1>", lambda event: self.restore_session())
        ttk.Label(tab, text="恢复后继续使用原 session_id 执行任务。", style="Muted.TLabel", padding=8).pack(anchor="w")

    def _build_memory(self) -> None:
        tab = self.tabs["记忆"]
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        self.memory_mode = tk.StringVar(value="pending")
        ttk.Radiobutton(bar, text="待批准", variable=self.memory_mode, value="pending",
                        command=self.refresh_memory).pack(side="left")
        ttk.Radiobutton(bar, text="已批准", variable=self.memory_mode, value="list",
                        command=self.refresh_memory).pack(side="left")
        ttk.Button(bar, text="刷新", command=self.refresh_memory).pack(side="right")
        self.memory_tree = ttk.Treeview(tab, columns=("kind", "content"), show="headings", height=8, selectmode="browse")
        self.memory_tree.heading("kind", text="类型")
        self.memory_tree.heading("content", text="内容摘要")
        self.memory_tree.column("kind", width=80, stretch=False)
        self.memory_tree.pack(fill="both", expand=True, padx=6)
        self.memory_tree.bind("<<TreeviewSelect>>", self._select_memory)
        self.memory_body = text_area(tab, height=15)
        actions = ttk.Frame(tab, padding=6)
        actions.pack(fill="x")
        self.approve_button = ttk.Button(actions, text="批准选中记忆", command=lambda: self.change_memory("approve"))
        self.approve_button.pack(side="left")
        self.forget_button = ttk.Button(actions, text="遗忘选中记忆", command=lambda: self.change_memory("forget"))
        self.forget_button.pack(side="right")

    def apply_theme(self, save=True):
        global BG, PANEL, TEXT, MUTED, ACCENT
        BG, PANEL, TEXT, MUTED, ACCENT = self.themes[self.theme.get()]
        geometry, title = self.root.geometry(), self.root.title()
        self._configure_style()
        self.root.geometry(geometry)
        self.root.title(title)
        style = ttk.Style(self.root)
        style.configure("TButton", background=PANEL)
        style.map("TButton", background=[("active", BG)], foreground=[("disabled", MUTED)])
        style.map("TNotebook.Tab", background=[("selected", BG)])
        style.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", BG)])
        def recolor(parent):
            for child in parent.winfo_children():
                if isinstance(child, (tk.Text, tk.Listbox)):
                    child.configure(background=BG, foreground=TEXT, selectbackground=ACCENT)
                    if isinstance(child, tk.Text):
                        child.configure(insertbackground=TEXT)
                recolor(child)
        recolor(self.root)
        if save:
            try:
                self.atomic_json(self.data_dir / "preferences.json", {"theme": self.theme.get()})
            except OSError as error:
                self._error(str(error))

    def export_mcp(self, host):
        if self.project is None:
            self._error("请先打开项目。")
            return
        extension = ".toml" if host == "Codex" else ".json"
        target = filedialog.asksaveasfilename(parent=self.root, title=f"导出 {host} MCP 模板",
                                            initialfile=host.lower() + "-agent" + extension, defaultextension=extension)
        if target:
            try:
                content = self.mcp_template(host, self.core, self.project, self.data_dir, self.python,
                                            getattr(sys, "frozen", False))
                # Export is deliberately create-only, including when a host settings file is selected.
                with open(target, "x", encoding="utf-8") as stream:
                    stream.write(content)
                self._log(f"已导出 {target}；请在宿主中审阅后手动接入。默认 deny。")
            except (OSError, ValueError) as error:
                self._error(str(error))

    def _build_environment(self) -> None:
        tab = self.tabs["环境"]
        form = self._build_model_editor(tab)
        theme = ttk.Combobox(form, textvariable=self.theme, values=tuple(self.themes), state="readonly")
        theme.grid(row=9, columnspan=2, sticky="ew", pady=4)
        theme.bind("<<ComboboxSelected>>", lambda event: self.apply_theme())
        exports = ttk.Frame(tab, padding=6)
        exports.pack(fill="x")
        for host in ("Qoder", "Codex", "通用MCP"):
            ttk.Button(exports, text=f"导出 {host}", command=lambda host=host: self.export_mcp(host)).pack(side="left", padx=2)
        bar = ttk.Frame(tab, padding=6)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新状态", command=self.refresh_status).pack(side="left")
        ttk.Button(bar, text="数据目录", command=lambda: self.open_folder(self.data_dir)).pack(side="right")
        self.environment = text_area(tab, height=20)
        set_text(self.environment, "打开项目后读取真实环境状态。\n\nKey 由核心继承环境变量；本界面不输入、不保存模型 Key。")

    def _log(self, text: str) -> None:
        append_text(self.log, f"{time.strftime('%H:%M:%S')}  {text}\n")

    def _error(self, text: str) -> None:
        self._log(text)
        if not self.closing:
            messagebox.showerror("Agent 工作台", text, parent=self.root)

    def _job(self, action: Callable, success: Callable) -> None:
        def worker() -> None:
            try:
                result, error = action(), None
            except Exception as caught:
                result, error = None, caught
            self.events.put((None, "local", (success, result, error)))
        threading.Thread(target=worker, daemon=True).start()

    def _request(self, method: str, params: dict | None, success: Callable,
                 failure: Callable | None = None) -> str | None:
        if not self.connected or self.bridge is None:
            (failure or self._error)("Agent 桥接未连接；仍可编辑和保存本地文件。")
            return None
        try:
            request_id = self.bridge.send(method, params)
        except (RuntimeError, ValueError) as error:
            (failure or self._error)(str(error))
            return None
        deadline = None if method in {"run", "team_run", "call"} else time.monotonic() + 60
        self.pending[request_id] = (self.bridge, method, success, failure or self._error, deadline)
        return request_id

    def _drain(self) -> None:
        if self.closing:
            return
        try:
            for _ in range(160):
                try:
                    client, kind, payload = self.events.get_nowait()
                except queue.Empty:
                    break
                if kind == "local":
                    callback, result, error = payload
                    callback(result, error)
                    continue
                if client is not self.bridge:
                    continue
                if kind == "connected":
                    self.connected = True
                    self._set_busy(False)
                    self._log("已连接共享 Agent 核心。")
                    self.refresh_status()
                    self.refresh_tools()
                    self.search_skills()
                    self.refresh_sessions()
                    self.refresh_memory()
                elif kind == "log":
                    self._log(str(payload))
                elif kind == "disconnected":
                    self.connected = False
                    self._set_busy(False)
                    self.status_label.configure(text="Agent 桥接已断开 · 本地编辑仍可使用")
                    self._log(f"桥接已断开，退出码：{payload}")
                    failed = [(key, item) for key, item in self.pending.items() if item[0] is client]
                    for key, item in failed:
                        self.pending.pop(key, None)
                        item[3]("桥接已断开，请检查日志后重新连接。")
                elif kind == "message":
                    self._message(client, payload)
            now = time.monotonic()
            for request_id, item in list(self.pending.items()):
                if item[4] is not None and now > item[4]:
                    self.pending.pop(request_id, None)
                    item[3](f"{item[1]} 请求超时；可重新连接核心。")
        except Exception as error:
            self._log(f"界面事件处理失败：{type(error).__name__}: {error}")
        finally:
            if not self.closing:
                self._schedule(40, self._drain)

    def _message(self, client: BridgeClient, message: dict) -> None:
        event = message.get("event")
        if event == "log":
            data = message.get("data", {})
            self._log(str(data.get("text", "")) if isinstance(data, dict) else str(data))
        elif event == "team_stage":
            self._team_stage(message)
        elif event == "approval":
            self.approval_queue.append((client, message["data"]))
            self._schedule(None, self._show_approval)
        elif event:
            self._log(f"{event}: {pretty(message.get('data', {}))}")
        else:
            item = self.pending.pop(str(message.get("id")), None)
            if item is None:
                return
            if "error" in message:
                error = message["error"]
                item[3](str(error.get("message", error)) if isinstance(error, dict) else str(error))
            else:
                item[2](message["result"])

    def _show_approval(self) -> None:
        if self.approval_prompt or self.closing or not self.approval_queue:
            return
        client, data = self.approval_queue.pop(0)
        if client is not self.bridge or client.closing.is_set():
            client.answer_approval(data["approval_id"], False)
            self._schedule(None, self._show_approval)
            return
        self.approval_prompt = True
        allowed = False
        try:
            if isinstance(data.get("operation"), dict) and data["operation"]:
                allowed = messagebox.askyesno(
                    "授权本次具体操作", "核心请求执行以下操作：\n\n" + pretty(data["operation"]) +
                    "\n\n仅允许本次操作？关闭窗口视为拒绝。", parent=self.root, default="no", icon="warning")
            else:
                self._log("授权事件没有具体操作，已拒绝。")
        finally:
            client.answer_approval(data["approval_id"], bool(allowed and not self.closing))
            self.approval_prompt = False
            if not self.closing:
                self._schedule(None, self._show_approval)

    def _set_busy(self, busy: bool) -> None:
        self.active = busy
        ready = self.connected and not busy and not self.config_saving
        for widget in (self.run_button, self.call_button, self.load_skill_button, self.new_session_button,
                       self.restore_button, self.approve_button, self.forget_button):
            widget.configure(state="normal" if ready else "disabled")
        self.stop_button.configure(state="normal" if self.connected and busy else "disabled")
        self.project_button.configure(state="disabled" if busy or self.config_saving else "normal")
        self._set_model_controls()

    def choose_project(self) -> None:
        if self.active or self.closing:
            return
        directory = filedialog.askdirectory(parent=self.root, title="打开项目目录",
                                             initialdir=str(self.project or Path.home()), mustexist=True)
        if directory:
            self.set_project(Path(directory))

    def set_project(self, project: Path) -> bool:
        if self.active or self.config_saving or not self._confirm_dirty():
            return False
        try:
            project = project.expanduser().resolve(strict=True)
            if not project.is_dir():
                raise ValueError("请选择项目目录")
        except (OSError, ValueError) as error:
            self._error(str(error))
            return False
        self.project = project
        self.document = None
        set_text(self.editor, "")
        self.file_label.configure(text="选择 UTF-8 文件")
        self.project_label.configure(text=str(project))
        self.root.title(f"{project.name} — Agent 工作台")
        self.new_session()
        self.refresh_tree()
        self.reconnect()
        return True

    def reconnect(self) -> None:
        if self.project is None or self.closing:
            return
        if self.active or self.config_saving:
            self._error("请先等待当前任务或配置保存结束，再重新连接。")
            return
        if self.bridge:
            self.bridge.close()
        self.connected = False
        self.pending.clear()
        self.status = {}
        self.tools = []
        self._filter_tools()
        set_text(self.tool_description, "")
        set_text(self.tool_output, "")
        set_text(self.skill_body, "")
        set_text(self.memory_body, "")
        for tree in (self.skill_tree, self.session_tree, self.memory_tree):
            tree.delete(*tree.get_children())
        self.skill_items.clear()
        self.session_items.clear()
        self.memory_items.clear()
        self.skill_generation += 1
        self.memory_generation += 1
        set_text(self.environment, f"正在连接核心：{self.core}\n项目：{self.project}\n数据目录：{self.data_dir}")
        self.status_label.configure(text="正在连接 Agent 核心…")
        try:
            self.bridge = BridgeClient(self.core, self.project, self.data_dir, self.events, self.python)
        except ValueError as error:
            self.bridge = None
            self.status_label.configure(text="数据目录无效 · 本地编辑仍可使用")
            self._set_busy(False)
            self._error(str(error))
            return
        self.clients = [client for client in self.clients if client.process is None or client.process.poll() is None]
        self.clients.append(self.bridge)
        self._set_busy(False)
        self.bridge.start()

    def refresh_tree(self) -> None:
        self.tree_generation += 1
        self.file_tree.delete(*self.file_tree.get_children())
        self.tree_paths.clear()
        if self.project is None:
            return
        item = self.file_tree.insert("", "end", text=self.project.name, open=True)
        self.tree_paths[item] = self.project
        self._list_directory(item)

    def _expand_tree(self, event: Any = None) -> None:
        item = self.file_tree.focus()
        children = self.file_tree.get_children(item)
        if children and self.file_tree.item(children[0], "text") == "…":
            self._list_directory(item)

    def _list_directory(self, item: str) -> None:
        path = self.tree_paths.get(item)
        if path is None or self.project is None:
            return
        generation, project = self.tree_generation, self.project
        self.file_tree.delete(*self.file_tree.get_children(item))
        self.file_tree.insert(item, "end", text="读取中…")

        def scan() -> list[tuple[str, Path, bool]]:
            result = []
            directory = confined_path(project, path)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name in {".git", "__pycache__", "node_modules", ".venv"}:
                        continue
                    try:
                        safe = confined_path(project, Path(entry.path))
                        result.append((entry.name, safe, entry.is_dir(follow_symlinks=False)))
                    except (OSError, ValueError):
                        continue
                    if len(result) >= 3000:
                        break
            return sorted(result, key=lambda row: (not row[2], row[0].casefold()))

        def show(entries: Any, error: Exception | None) -> None:
            if generation != self.tree_generation or not self.file_tree.exists(item):
                return
            self.file_tree.delete(*self.file_tree.get_children(item))
            if error:
                self._log(f"读取目录失败：{error}")
                return
            for name, child_path, is_dir in entries:
                child = self.file_tree.insert(item, "end", text=name + ("/" if is_dir else ""))
                self.tree_paths[child] = child_path
                if is_dir:
                    self.file_tree.insert(child, "end", text="…")
            if len(entries) >= 3000:
                self._log(f"目录 {path} 仅显示前 3000 项。")
        self._job(scan, show)

    def _open_tree_file(self, event: Any = None) -> None:
        path = self.tree_paths.get(self.file_tree.focus())
        if path is not None and path.is_file():
            self.open_document(path)

    def _dirty(self) -> bool:
        return self.document is not None and self.editor.get("1.0", "end-1c") != self.document.text

    def _confirm_dirty(self) -> bool:
        if not self._dirty():
            return True
        answer = messagebox.askyesnocancel("尚未保存", f"保存对 {self.document.path.name} 的修改？\n\n否：放弃修改；取消：继续编辑。",
                                           parent=self.root, default="cancel")
        if answer is None:
            return False
        if answer:
            return self.save_document()
        set_text(self.editor, self.document.text, editable=True)
        self.editor.edit_reset()
        self.editor.edit_modified(False)
        self._update_file_label()
        return True

    def open_document(self, path: Path) -> bool:
        if self.project is None or not self._confirm_dirty():
            return False
        try:
            document = Document(self.project, path)
        except (OSError, ValueError, UnicodeError) as error:
            self._error(f"无法打开文件：{error}")
            return False
        self.document = document
        set_text(self.editor, document.text, editable=True)
        self.editor.edit_reset()
        self.editor.edit_modified(False)
        self._update_file_label()
        return True

    def _editor_changed(self, event: Any = None) -> None:
        if self.editor.edit_modified():
            self.editor.edit_modified(False)
            self._update_file_label()

    def _update_file_label(self) -> None:
        if self.document:
            self.file_label.configure(text=("● " if self._dirty() else "") + str(self.document.path.relative_to(self.project)))

    def save_document(self) -> bool:
        if self.document is None:
            return False
        try:
            self.document.save(self.editor.get("1.0", "end-1c"))
        except FileConflictError as error:
            self._error(str(error) + "\n编辑内容已保留，未覆盖磁盘文件。")
            return False
        except (OSError, ValueError, UnicodeError) as error:
            self._error(f"保存失败：{error}")
            return False
        self._update_file_label()
        self._log(f"已保存：{self.document.path}")
        return True

    def reload_document(self) -> None:
        if self.document:
            path = self.document.path
            if self._dirty() and not messagebox.askyesno("重新加载", "放弃当前编辑并读取磁盘文件？", parent=self.root, default="no"):
                return
            try:
                document = Document(self.project, path)
            except (OSError, ValueError, UnicodeError) as error:
                self._error(str(error))
                return
            self.document = document
            set_text(self.editor, document.text, editable=True)
            self.editor.edit_reset()
            self.editor.edit_modified(False)
            self._update_file_label()

    def refresh_status(self) -> None:
        def loaded(result: dict) -> None:
            self.status = result
            key = "Key 已配置" if result.get("key_configured") else f"缺少 {result.get('key_env', '模型 Key')}（运行将由核心返回 blocked）"
            self.status_label.configure(text=f"{result.get('provider', '未知 provider')} / {result.get('model', '未知 model')}  ·  "
                                        f"{key}  ·  工具 {result.get('tools_count', '?')}  ·  Skills {result.get('skills_count', '?')}")
            display = {"核心目录": str(self.core), "Python": self.python, **result}
            set_text(self.environment, pretty(display) + "\n\n模型 Key 仅由核心进程继承环境。界面不存储 Key；修改环境后重新启动工作台。")
        self._request("status", {}, loaded, self._log)
        self._refresh_models()

    def refresh_tools(self) -> None:
        def loaded(result: dict) -> None:
            self.tools = result.get("tools", [])
            self._filter_tools()
            self._log(f"已读取 {len(self.tools)} 个工具。")
        self._request("tools", {}, loaded, self._log)

    def _filter_tools(self) -> None:
        self.tool_tree.delete(*self.tool_tree.get_children())
        query = self.tool_query.get().strip().casefold()
        for index, tool in enumerate(self.tools):
            if not query or query in (str(tool.get("name", "")) + " " + str(tool.get("description", ""))).casefold():
                self.tool_tree.insert("", "end", iid=str(index), values=(tool.get("name", ""),))

    def _selected_tool(self) -> dict | None:
        selection = self.tool_tree.selection()
        return self.tools[int(selection[0])] if selection else None

    def _select_tool(self, event: Any = None) -> None:
        tool = self._selected_tool()
        if tool is None:
            return
        schema = tool.get("input_schema", {})
        set_text(self.tool_description, str(tool.get("description", "")) + "\n\n参数 schema：\n" + pretty(schema))
        defaults = {key: value["default"] for key, value in schema.get("properties", {}).items()
                    if isinstance(value, dict) and "default" in value}
        set_text(self.tool_arguments, pretty(defaults), editable=True)

    def call_tool(self) -> None:
        if self.active or self.config_saving:
            return
        tool = self._selected_tool()
        if tool is None:
            self._error("请先选择一个工具。")
            return
        try:
            arguments = json.loads(self.tool_arguments.get("1.0", "end-1c"),
                                   parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"无效 JSON 常量：{value}")))
            if not isinstance(arguments, dict):
                raise ValueError("工具参数必须是 JSON 对象")
        except ValueError as error:
            self._error(f"JSON 参数无效：{error}")
            return
        self._set_busy(True)
        self.run_label.configure(text="工具执行中…")
        set_text(self.tool_output, "执行中…")

        def done(result: dict) -> None:
            self._set_busy(False)
            set_text(self.tool_output, pretty(result))
            self.run_label.configure(text=str(result.get("status", "完成")))
            self.refresh_tree()
        self._request("call", {"name": tool["name"], "arguments": arguments}, done, self._execution_failed)

    def search_skills(self) -> None:
        self.skill_generation += 1
        generation = self.skill_generation

        def loaded(result: dict) -> None:
            if generation != self.skill_generation:
                return
            self.skill_tree.delete(*self.skill_tree.get_children())
            self.skill_items.clear()
            for index, skill in enumerate(result.get("skills", [])):
                item = str(index)
                self.skill_items[item] = skill
                self.skill_tree.insert("", "end", iid=item, values=(skill.get("name", skill.get("id", "")),))
            set_text(self.skill_body, "选择技能查看元数据，点击按钮读取正文。")
            for warning in result.get("warnings", []):
                self._log("技能目录提示：" + pretty(warning))
        self._request("skills", {"query": self.skill_query.get().strip(), "limit": 50}, loaded, self._log)

    def _select_skill(self, event: Any = None) -> None:
        selection = self.skill_tree.selection()
        if selection:
            set_text(self.skill_body, pretty(self.skill_items[selection[0]]))

    def load_skill(self) -> None:
        selection = self.skill_tree.selection()
        if self.active or self.config_saving or not selection:
            return
        skill = self.skill_items[selection[0]]
        skill_id = skill.get("id", skill.get("skill_id"))
        if not skill_id:
            self._error("核心返回的技能没有 ID。")
            return
        self._set_busy(True)

        def loaded(result: dict) -> None:
            self._set_busy(False)
            content = result.get("content", "")
            try:
                payload = json.loads(content) if isinstance(content, str) else content
            except ValueError:
                payload = content
            if isinstance(payload, dict) and "content" in payload:
                body = str(payload["content"])
                if payload.get("truncated"):
                    body += "\n\n[核心已截断正文]"
                body += "\n\n资源：\n" + pretty(payload.get("resources", []))
            else:
                body = pretty(payload)
            if not result.get("success", False):
                body = pretty(result)
            set_text(self.skill_body, body)
        self._request("call", {"name": "load_skill", "arguments": {"skill_id": skill_id}}, loaded, self._execution_failed)

    def refresh_sessions(self) -> None:
        def loaded(result: dict) -> None:
            self.session_tree.delete(*self.session_tree.get_children())
            self.session_items.clear()
            for index, session in enumerate(result.get("sessions", [])):
                item = str(index)
                self.session_items[item] = session
                self.session_tree.insert("", "end", iid=item,
                                         values=(session.get("session_id", session.get("id", "")), session.get("updated_at", "")))
        self._request("sessions", {}, loaded, self._log)

    def restore_session(self) -> None:
        selection = self.session_tree.selection()
        if self.active or self.config_saving or not selection:
            return
        session = self.session_items[selection[0]]
        session_id = session.get("session_id", session.get("id"))
        if not session_id:
            return
        if str(session_id) in self.team_session_ids:
            self._error("这是 AI 团队的独立阶段会话，请在 AI团队页查看交接结果，并新建单聊会话。")
            return
        self._set_busy(True)

        def loaded(result: dict) -> None:
            self._set_busy(False)
            self.run_mode.set(RUN_MODES[0])
            self.session_id = session_id
            self.session_label.configure(text=f"会话：{session_id}")
            lines = []
            for message in result.get("messages", []):
                lines.append(f"[{message.get('role', 'unknown')}]\n{pretty(message.get('content', ''))}\n")
            set_text(self.chat, "\n".join(lines))
            self.notebook.select(self.tabs["聊天"])
        self._request("history", {"session_id": session_id}, loaded, self._execution_failed)

    def new_session(self) -> None:
        if self.active:
            return
        self.session_id = None
        self.session_label.configure(text="新会话")
        set_text(self.chat, "")

    def refresh_memory(self) -> None:
        self.memory_generation += 1
        generation = self.memory_generation
        mode = self.memory_mode.get()

        def loaded(result: dict) -> None:
            if generation != self.memory_generation:
                return
            self.memory_tree.delete(*self.memory_tree.get_children())
            self.memory_items.clear()
            set_text(self.memory_body, "")
            for index, memory in enumerate(result.get("memories", [])):
                item = str(index)
                self.memory_items[item] = memory
                self.memory_tree.insert("", "end", iid=item,
                                        values=(memory.get("kind", ""), str(memory.get("content", "")).replace("\n", " ")[:120]))
        self._request("memory", {"action": mode}, loaded, self._log)

    def _select_memory(self, event: Any = None) -> None:
        selection = self.memory_tree.selection()
        if selection:
            set_text(self.memory_body, pretty(self.memory_items[selection[0]]))

    def change_memory(self, action: str) -> None:
        selection = self.memory_tree.selection()
        if self.active or self.config_saving or not selection:
            return
        memory = dict(self.memory_items[selection[0]])
        memory_id = memory.get("memory_id", memory.get("id"))
        if not memory_id:
            self._error("核心返回的记忆没有 ID。")
            return
        if action == "approve" and memory.get("approved"):
            self._log("该记忆已经批准。")
            return
        title = "批准记忆" if action == "approve" else "遗忘记忆"
        if not messagebox.askyesno(title, title + "？\n\n" + pretty(memory), parent=self.root, default="no", icon="warning"):
            return
        if self.closing:
            return
        self._set_busy(True)

        def loaded(result: dict) -> None:
            self._set_busy(False)
            self._log(title + "操作已完成。")
            self.refresh_memory()
        self._request("memory", {"action": action, "id": memory_id}, loaded, self._execution_failed)

    def run_task(self) -> None:
        if self.active or self.closing or self.config_saving:
            return
        task = self.task.get("1.0", "end-1c").strip()
        if not task:
            self._error("请输入任务。")
            return
        team = self.run_mode.get() == RUN_MODES[1]
        if team and self.models_supported is not True:
            self._error("请先连接支持 AI 团队的核心并刷新模型配置。")
            return
        if self.models_supported is True and self._has_unsaved_models():
            self._error("模型或角色配置尚未保存，请先保存后运行任务。")
            return
        if self._dirty() and not self._confirm_dirty():
            return
        params: dict = {"task": task}
        if not team and self.session_id:
            params["session_id"] = self.session_id
        allowed = self.allowed_tools.get().strip()
        if allowed:
            names = [name.strip() for name in allowed.replace("，", ",").split(",") if name.strip()]
            known = {tool["name"] for tool in self.tools}
            if not names or set(names) - known:
                self._error("允许工具中包含未知名称，请从工具页复制准确的工具名。")
                return
            params["allowed_tools"] = names
        append_text(self.chat, f"\n[用户{' · AI 团队' if team else ''}]\n{task}\n")
        if team:
            self._start_team_run()
        self._set_busy(True)
        self.run_label.configure(text="团队串行运行中…" if team else "运行中…")

        def done(result: dict) -> None:
            self._set_busy(False)
            status = str(result.get("status", "完成"))
            self.run_label.configure(text=status)
            if team:
                self._finish_team_run(result)
            else:
                append_text(self.chat, f"\n[Agent · {status}]\n{result.get('text', '')}\n")
                if result.get("session_id"):
                    self.session_id = result["session_id"]
                    self.session_label.configure(text=f"会话：{self.session_id}")
            self._log(f"任务状态：{status}\nusage: {pretty(result.get('usage', {}))}\ntool_calls: {pretty(result.get('tool_calls', []))}")
            self.refresh_sessions()
            self.refresh_memory()
            self.refresh_tree()
        request_id = self._request("team_run" if team else "run", params, done, self._execution_failed)
        if team and self.team_running:
            self.team_request_id = request_id

    def _execution_failed(self, text: str) -> None:
        if self.team_running:
            self._finish_team_run({"status": "failed", "text": text})
        self._set_busy(False)
        self.run_label.configure(text="失败")
        self._error(text)

    def stop_task(self) -> None:
        if not self.connected:
            return
        self.run_label.configure(text="正在停止…")
        self._request("cancel", {}, lambda result: self._log("已发送停止请求：" + pretty(result)), self._log)

    def open_imports(self) -> None:
        path = Path(self.status.get("imports_dir") or self.data_dir / "imports")
        self.open_folder(path)

    def open_folder(self, path: Path) -> None:
        path = path.expanduser().resolve()
        if not path.is_dir():
            self._error(f"目录尚不存在：{path}\n请先连接核心并刷新环境状态。")
            return

        def launch() -> None:
            if os.name == "nt":
                os.startfile(str(path))
            else:
                process = subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)], shell=False,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                process.wait(timeout=10)
                if process.returncode:
                    raise OSError(f"系统文件管理器退出码：{process.returncode}")
        self._job(launch, lambda result, error: self._log(f"打开目录失败：{error}") if error else None)

    def close(self) -> None:
        if self.closing or not self._confirm_dirty():
            return
        self.closing = True
        self._cancel_timers()
        for client, data in self.approval_queue:
            client.answer_approval(data["approval_id"], False)
        self.approval_queue.clear()
        for client in self.clients:
            client.close()
        self.status_label.configure(text="正在关闭核心进程…")
        deadline = time.monotonic() + 5

        def finish() -> None:
            if all(client.stopped.is_set() and (client.process is None or client.process.poll() is not None)
                   for client in self.clients) or time.monotonic() >= deadline:
                self.root.destroy()
            else:
                self._schedule(50, finish)
        self._schedule(50, finish)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent 独立桌面编程工作台（tkinter，无新增依赖）")
    parser.add_argument("--project", type=Path, help="要编辑的项目目录")
    parser.add_argument("--core", type=Path, default=Path(__file__).resolve().parents[2], help="包含 ide_bridge.py 的核心目录")
    parser.add_argument("--python", default=sys.executable, help="运行核心的 Python 解释器")
    parser.add_argument("--data-dir", type=Path, default=app_data_home(), help="每用户运行数据目录，可与其他前端共用")
    args = parser.parse_args()
    root = tk.Tk()
    Workbench(root, args.project, core=args.core, python=args.python, data_dir=args.data_dir)
    root.mainloop()


if __name__ == "__main__":
    main()
