"""Visible local plugin and evidence workflow controls."""
import json
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox


class CapabilitiesUI:
    def _build_capabilities(self):
        plugin = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(plugin, text="插件")
        ttk.Label(plugin, text="已安装插件（启动及调用均需本次确认）").pack(anchor="w")
        self.plugin_list = tk.Listbox(plugin, height=12, exportselection=False)
        self.plugin_list.pack(fill="both", expand=True)
        ttk.Button(plugin, text="刷新插件", command=self.refresh_plugins).pack(fill="x", pady=4)
        ttk.Button(plugin, text="连接选中插件", command=self.connect_selected_plugin).pack(fill="x", pady=4)
        ttk.Button(plugin, text="打开导入文件夹", command=self.open_imports).pack(fill="x", pady=4)
        ttk.Label(plugin, text="plugins/*.json 声明已安装 MCP 可执行文件；\n不会自动执行下载包或安装脚本。", wraplength=370).pack(anchor="w", pady=8)
        self.plugin_ids = []
        experience = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(experience, text="项目经验")
        ttk.Label(experience, text="从本会话实际工具结果提炼候选，审核后供后续任务检索。", wraplength=370).pack(anchor="w")
        for label, callback in (("提炼当前会话", self.distill_current), ("查看已审核工作流", self.show_workflows),
                                ("审核候选（记忆页）", lambda: (self.notebook.select(self.tabs["记忆"]), self.refresh_memory())),
                                ("导出已审核经验", self.export_experience), ("导入其他项目经验（待审核）", self.import_experience)):
            ttk.Button(experience, text=label, command=callback).pack(fill="x", pady=4)
        self.experience_text = tk.Text(experience, height=18, wrap="word")
        self.experience_text.pack(fill="both", expand=True)

    def refresh_plugins(self):
        def loaded(result):
            self.plugin_list.delete(0, "end")
            self.plugin_ids = [item["id"] for item in result["plugins"]]
            for item in result["plugins"]:
                self.plugin_list.insert("end", item["id"] + (" · 已连接" if item["connected"] else " · 未连接"))
        self._request("plugins", {}, loaded)

    def connect_selected_plugin(self):
        selected = self.plugin_list.curselection()
        if not selected or self.active:
            return
        self._request("plugin_connect", {"id": self.plugin_ids[selected[0]]},
                      lambda result: (self._log(json.dumps(result, ensure_ascii=False)), self.refresh_plugins(), self.refresh_tools()))

    def _experience_result(self, result):
        self.experience_text.delete("1.0", "end")
        self.experience_text.insert("1.0", json.dumps(result, ensure_ascii=False, indent=2))

    def distill_current(self):
        if not self.session_id:
            self._error("请先选择一个有实际工具结果的会话。")
            return
        self._request("experience", {"action": "distill", "session_id": self.session_id},
                      lambda result: (self._experience_result(result), self.refresh_memory()))

    def show_workflows(self):
        self._request("experience", {"action": "search", "query": ""}, self._experience_result)

    def export_experience(self):
        if not messagebox.askyesno("共享项目经验", "导出内容可能包含项目任务描述。请确认可分享，导出不包含模型密钥。", default="no", parent=self.root):
            return
        target = filedialog.asksaveasfilename(parent=self.root, defaultextension=".json", initialfile="project-experience.json")
        if not target:
            return
        def save(result):
            try:
                with open(target, "x", encoding="utf-8") as stream:
                    json.dump(result, stream, ensure_ascii=False, indent=2)
                self._log("经验已导出：" + target)
            except OSError as error:
                self._error(str(error))
        self._request("experience", {"action": "export"}, save)

    def import_experience(self):
        target = filedialog.askopenfilename(parent=self.root, filetypes=[("经验JSON", "*.json")])
        if not target:
            return
        try:
            path = Path(target)
            if path.stat().st_size > 262144:
                raise ValueError("导入文件超过256KiB")
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self._error(str(error))
            return
        self._request("experience", {"action": "import", "document": document},
                      lambda result: (self._experience_result(result), self.refresh_memory()))
