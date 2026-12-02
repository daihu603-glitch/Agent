"""Human-facing upgrade launcher. CLI confirmation and reports remain authoritative."""
from pathlib import Path
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


def open_upgrade(host):
    window = tk.Toplevel(host.root)
    window.title("Agent 自动升级 · 分支修复与草稿 PR")
    window.geometry("760x420")
    panel = ttk.Frame(window, padding=16)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="问题总结 → 独立分支修复 → 实际测试 → GitHub 草稿 PR → 你审核合并", wraplength=710).pack(anchor="w")
    ttk.Label(panel, text="先审核配置中的文件范围和测试命令；原仓库需有已提交的基线。", wraplength=710).pack(anchor="w", pady=8)
    config = tk.StringVar(value=str(host.core / "upgrade.local.yaml"))
    row = ttk.Frame(panel)
    row.pack(fill="x")
    ttk.Entry(row, textvariable=config).pack(side="left", fill="x", expand=True)
    def browse():
        value = filedialog.askopenfilename(parent=window, title="选择升级配置", filetypes=[("YAML", "*.yaml *.yml")])
        if value:
            config.set(value)
    ttk.Button(row, text="选择配置", command=browse).pack(side="right")
    ttk.Label(panel, text="待修复的问题（或先到“记忆”页查看失败候选）").pack(anchor="w", pady=(14, 3))
    issue = tk.Text(panel, height=5, wrap="word")
    issue.pack(fill="x")
    ttk.Label(panel, text="发布时填写测试报告中的 run_id：").pack(anchor="w", pady=(10, 3))
    run_id = tk.StringVar()
    ttk.Entry(panel, textvariable=run_id).pack(fill="x")
    buttons = ttk.Frame(panel)
    buttons.pack(fill="x", pady=16)
    notice = tk.StringVar(value="运行将在独立终端显示；终端里仍需确认执行计划。")
    ttk.Label(panel, textvariable=notice, wraplength=710).pack(anchor="w")
    def launch(action):
        cfg = Path(config.get()).expanduser().resolve()
        if not cfg.is_file():
            messagebox.showerror("缺少配置", "请先复制并审核 upgrade.example.yaml 为 upgrade.local.yaml。", parent=window)
            return
        if getattr(sys, "frozen", False):
            messagebox.showinfo("源码运行入口", "自动升级请使用 Python 源码版，确保 Git 与测试解释器可用；详见自动升级使用说明.md。", parent=window)
            return
        args = [host.python, str(host.core / "manage.py"), "upgrade", action, "--config", str(cfg)]
        if action == "run":
            value = issue.get("1.0", "end-1c").strip()
            if not value:
                messagebox.showerror("缺少问题", "请描述需要修复的问题。", parent=window)
                return
            args += ["--issue", value]
        elif action == "publish":
            if not run_id.get().strip():
                messagebox.showerror("缺少候选", "请填写已通过测试的 run_id。", parent=window)
                return
            args += ["--run-id", run_id.get().strip()]
        if os.name != "nt":
            messagebox.showinfo("终端入口", "请在终端执行：python manage.py upgrade " + action + " --config 已审核配置路径", parent=window)
            return
        try:
            subprocess.Popen(args, cwd=str(host.core), creationflags=subprocess.CREATE_NEW_CONSOLE, shell=False)
            notice.set("已打开运行终端。完成后到配置的 output 目录查看 report.json 与 review.md。")
        except OSError as error:
            messagebox.showerror("启动失败", str(error), parent=window)
    for label, action in [("检查环境", "doctor"), ("生成修复并测试", "run"), ("创建草稿 PR", "publish")]:
        ttk.Button(buttons, text=label, command=lambda a=action: launch(a)).pack(side="left", padx=4)
    ttk.Button(buttons, text="使用说明", command=lambda: os.startfile(str(host.core / "自动升级使用说明.md")) if os.name == "nt" else None).pack(side="right")
    return window
