"""Model registry editing and serial-team presentation for the Tk workbench."""
from __future__ import annotations

from copy import deepcopy
import re
import tkinter as tk
from tkinter import ttk


ROLES = (("controller", "主控"), ("requirements", "需求"), ("developer", "开发"),
         ("tester", "测试"), ("reviewer", "审查"))
MODEL_FIELDS = ("provider", "model", "base_url", "api_key_env")
RUN_MODES = ("单 AI", "AI 团队（串行）")


class ModelsUI:
    def _init_models_ui(self):
        self.models_registry = {
            "schema_version": 2, "active_model": "model-1",
            "models": [{"id": f"model-{index}", "name": f"模型 {index}", "provider": "deepseek",
                        "model": "", "base_url": "https://api.deepseek.com", "api_key_env": "DEEPSEEK_API_KEY"}
                       for index in range(1, 9)],
            "roles": {role: "model-1" for role, _ in ROLES},
        }
        self.model_drafts = {}
        self.selected_model_id = "model-1"
        self.models_supported = None
        self.config_saving = False
        self.models_generation = 0
        self.team_running = False
        self.team_request_id = None
        self.team_stage_seen = set()
        self.team_session_ids = set()
        self.config_widgets = []

    def _build_model_editor(self, parent):
        form = ttk.Frame(parent, padding=8)
        form.pack(fill="x")
        self.model_selection = tk.StringVar()
        self.model_combo = ttk.Combobox(form, textvariable=self.model_selection, state="readonly")
        self.model_combo.grid(row=0, column=0, columnspan=2, sticky="ew", pady=3)
        self.model_combo.bind("<<ComboboxSelected>>", self._select_model)
        self.model_name = tk.StringVar()
        ttk.Label(form, text="名称").grid(row=1, column=0, sticky="w", pady=3)
        name_entry = ttk.Entry(form, textvariable=self.model_name)
        name_entry.grid(row=1, column=1, sticky="ew", padx=6, pady=3)
        self.config_widgets.extend(((self.model_combo, "readonly"), (name_entry, "normal")))
        self.model_fields = {}
        for index, key in enumerate(MODEL_FIELDS, start=2):
            ttk.Label(form, text=key).grid(row=index, column=0, sticky="w", pady=3)
            variable = tk.StringVar()
            self.model_fields[key] = variable
            if key == "provider":
                widget = ttk.Combobox(form, textvariable=variable, state="readonly",
                                      values=("deepseek", "openai", "anthropic", "openai-compatible"))
            else:
                widget = ttk.Entry(form, textvariable=variable)
            widget.grid(row=index, column=1, sticky="ew", padx=6, pady=3)
            self.config_widgets.append((widget, "readonly" if key == "provider" else "normal"))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="仅填环境变量名，例如 DEEPSEEK_API_KEY；不要输入真实 Key。",
                  style="Muted.TLabel", wraplength=420).grid(row=6, columnspan=2, sticky="w", pady=3)
        actions = ttk.Frame(form)
        actions.grid(row=7, columnspan=2, sticky="ew", pady=4)
        self.add_model_button = ttk.Button(actions, text="新增配置", command=self.add_model)
        self.add_model_button.pack(side="left", padx=2)
        self.save_model_button = ttk.Button(actions, text="保存模型配置", command=self.save_model)
        self.save_model_button.pack(side="left", padx=2)
        self.activate_model_button = ttk.Button(actions, text="设为单聊模型", command=self.activate_model)
        self.activate_model_button.pack(side="left", padx=2)
        self.active_model_label = ttk.Label(form, style="Muted.TLabel", wraplength=420)
        self.active_model_label.grid(row=8, columnspan=2, sticky="w", pady=3)
        self._render_model_options()
        return form

    def _build_team(self):
        tab = self.tabs["AI团队"]
        form = ttk.Frame(tab, padding=8)
        form.pack(fill="x")
        ttk.Label(form, text="主控 → 需求 → 开发 → 测试 → 审查 → 主控汇总；每阶段独立会话。",
                  wraplength=420, style="Muted.TLabel").grid(row=0, columnspan=2, sticky="w", pady=6)
        self.role_fields = {}
        self.role_combos = {}
        for row, (role, name) in enumerate(ROLES, start=1):
            ttk.Label(form, text=f"{name} ({role})").grid(row=row, column=0, sticky="w", pady=4)
            variable = tk.StringVar()
            combo = ttk.Combobox(form, textvariable=variable, state="readonly")
            combo.grid(row=row, column=1, sticky="ew", padx=6, pady=4)
            self.role_fields[role] = variable
            self.role_combos[role] = combo
            self.config_widgets.append((combo, "readonly"))
        form.columnconfigure(1, weight=1)
        self.save_roles_button = ttk.Button(form, text="保存角色绑定", command=self.save_roles)
        self.save_roles_button.grid(row=6, columnspan=2, sticky="e", pady=6)
        ttk.Label(tab, text="在聊天页选择“AI 团队（串行）”后运行任务。", padding=8).pack(anchor="w")
        self.team_status = tk.StringVar(value="等待团队任务")
        ttk.Label(tab, textvariable=self.team_status, padding=8, wraplength=420).pack(anchor="w")
        self.team_progress = self._text_area(tab, height=16)
        self._render_model_options()

    @staticmethod
    def _choice_id(value):
        return value.partition(" | ")[0]

    def _edited_models(self):
        models = {item["id"]: deepcopy(item) for item in self.models_registry["models"]}
        models.update(deepcopy(self.model_drafts))
        return list(models.values())

    def _stash_model(self):
        if not hasattr(self, "model_name"):
            return
        row = {"id": self.selected_model_id, "name": self.model_name.get().strip(),
               **{key: value.get().strip() for key, value in self.model_fields.items()}}
        original = next((item for item in self.models_registry["models"] if item["id"] == row["id"]), None)
        if row != original:
            self.model_drafts[row["id"]] = row
        else:
            self.model_drafts.pop(row["id"], None)

    def _role_ids(self):
        return {role: self._choice_id(variable.get()) for role, variable in self.role_fields.items()}

    def _render_model_options(self, role_ids=None):
        models = self._edited_models()
        labels = {item["id"]: f"{item['id']} | {item['name']}" for item in models}
        choices = tuple(labels.values())
        if self.selected_model_id not in labels:
            self.selected_model_id = self.models_registry["active_model"]
        self.model_combo.configure(values=choices[:1] if self.models_supported is False else choices)
        self.model_selection.set(labels[self.selected_model_id])
        selected = next(item for item in models if item["id"] == self.selected_model_id)
        self.model_name.set(selected["name"])
        for key, variable in self.model_fields.items():
            variable.set(selected[key])
        active = self.models_registry["active_model"]
        self.active_model_label.configure(text=f"单聊模型：{labels.get(active, active)}；空 model 表示尚未配置。")
        if hasattr(self, "role_fields"):
            role_ids = role_ids or self._role_ids()
            for role, combo in self.role_combos.items():
                combo.configure(values=choices)
                identifier = role_ids.get(role) or self.models_registry["roles"][role]
                self.role_fields[role].set(labels.get(identifier, identifier))

    def _configuration_allowed(self):
        if self.active or self.config_saving:
            self._error("请等待当前任务或配置保存结束后修改模型和角色。")
            return False
        return True

    def _select_model(self, event=None):
        if not self._configuration_allowed():
            models = self._edited_models()
            item = next(item for item in models if item["id"] == self.selected_model_id)
            self.model_selection.set(f"{item['id']} | {item['name']}")
            return
        identifier = self._choice_id(self.model_selection.get())
        if identifier not in {item["id"] for item in self._edited_models()}:
            return
        self._stash_model()
        roles = self._role_ids()
        self.selected_model_id = identifier
        self._render_model_options(roles)

    def add_model(self):
        if not self._configuration_allowed():
            return
        self._stash_model()
        models = self._edited_models()
        if len(models) >= 100:
            self._error("最多支持 100 个模型配置。")
            return
        ids = {item["id"] for item in models}
        index = 1
        while f"model-{index}" in ids:
            index += 1
        identifier = f"model-{index}"
        self.model_drafts[identifier] = {"id": identifier, "name": f"模型 {index}", "provider": "deepseek",
                                         "model": "", "base_url": "https://api.deepseek.com",
                                         "api_key_env": "DEEPSEEK_API_KEY"}
        self.selected_model_id = identifier
        self._render_model_options()

    def _accept_models(self, result):
        if not isinstance(result, dict) or result.get("schema_version") != 2:
            raise ValueError("核心返回的模型注册表格式无效")
        self._stash_model()
        role_drafts = {role: identifier for role, identifier in self._role_ids().items()
                       if identifier != self.models_registry["roles"][role]}
        self.models_registry = deepcopy({key: result[key] for key in ("schema_version", "active_model", "models", "roles")})
        self.models_supported = True
        for item in self.models_registry["models"]:
            if self.model_drafts.get(item["id"]) == item:
                self.model_drafts.pop(item["id"])
        roles = {**self.models_registry["roles"], **role_drafts}
        self._render_model_options(roles)
        self._set_model_controls()

    def _refresh_models(self):
        self.models_generation += 1
        generation = self.models_generation

        def loaded(result):
            if generation == self.models_generation and not self.config_saving:
                self._accept_models(result)

        def legacy(error):
            if generation != self.models_generation:
                return
            self._log("模型注册表不可用：" + str(error))
            if self.models_supported is True:
                return  # A transient read failure must not downgrade a v2 core.
            # Older cores still support the original four-field form.
            def loaded_legacy(result):
                if generation != self.models_generation or self.config_saving:
                    return
                self._stash_model()
                self.models_supported = False
                self.selected_model_id = self.models_registry["models"][0]["id"]
                self.models_registry["models"][0].update({key: result[key] for key in MODEL_FIELDS})
                self._render_model_options()
                self._set_model_controls()
            self._request("model_get", {}, loaded_legacy, self._log)
        self._request("models_get", {}, loaded, legacy)

    def _set_model_controls(self):
        frozen = self.active or self.config_saving
        for widget, state in self.config_widgets:
            widget.configure(state="disabled" if frozen else state)
        ready = self.connected and not frozen
        registry_ready = ready and self.models_supported is True
        self.save_model_button.configure(state="normal" if ready else "disabled")
        for widget in (self.add_model_button, self.activate_model_button, self.save_roles_button):
            widget.configure(state="normal" if registry_ready else "disabled")
        self.run_mode_combo.configure(state="disabled" if frozen else "readonly")

    def _validate_registry_input(self, document):
        for item in document["models"]:
            if not item["name"]:
                self._error(f"{item['id']} 的名称不能为空。")
                return False
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item["api_key_env"]):
                self._error(f"{item['id']} 只能填写 Key 环境变量名，例如 DEEPSEEK_API_KEY。")
                return False
        return True

    def _save_registry(self, document, message):
        if self.models_supported is not True:
            self._error("请先连接支持模型注册表的核心并刷新状态。")
            return
        if not self._validate_registry_input(document):
            return
        self.config_saving = True
        self.models_generation += 1  # Invalidate reads issued before this save.
        self._set_busy(False)

        def failed(error):
            self.config_saving = False
            self._set_busy(False)
            self._error(str(error))

        def saved(result):
            self.config_saving = False
            self._accept_models(result)
            self._set_busy(False)
            self.new_session()
            self.refresh_status()
            self._log(message + "；已开始新单聊会话，只保存环境变量名称。")
        self._request("models_set", document, saved, failed)

    def save_model(self):
        if not self._configuration_allowed():
            return
        # Keep the original public form usable by older cores and existing callers.
        if self.models_supported is False or (self.models_supported is None and not self.connected):
            values = {key: value.get().strip() for key, value in self.model_fields.items()}
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", values["api_key_env"]):
                self._error("只能填写 Key 环境变量名，例如 DEEPSEEK_API_KEY。")
                return
            def saved(result):
                self.new_session()
                self.refresh_status()
                self._log("模型设置已保存，只保存环境变量名称。")
            self._request("model_set", values, saved)
            return
        self._stash_model()
        document = deepcopy(self.models_registry)
        document["models"] = self._edited_models()
        self._save_registry(document, "模型配置已保存")

    def activate_model(self):
        if not self._configuration_allowed():
            return
        self._stash_model()
        document = deepcopy(self.models_registry)
        document["models"] = self._edited_models()
        selected = next(item for item in document["models"] if item["id"] == self.selected_model_id)
        if not selected["model"]:
            self._error("请先填写选中槽位的 model，再设为单聊模型。")
            return
        document["active_model"] = self.selected_model_id
        self._save_registry(document, "单聊模型已切换")

    def save_roles(self):
        if not self._configuration_allowed():
            return
        document = deepcopy(self.models_registry)
        document["roles"] = self._role_ids()
        ids = {item["id"] for item in document["models"]}
        if any(identifier not in ids for identifier in document["roles"].values()):
            self._error("角色绑定了未保存的新增模型，请先保存模型配置。")
            return
        self._save_registry(document, "角色绑定已保存")

    def _has_unsaved_models(self):
        self._stash_model()
        return bool(self.model_drafts) or self._role_ids() != self.models_registry["roles"]

    def _run_mode_changed(self, event=None):
        # A team stage's session must never become the next ordinary chat session.
        self.session_id = None
        self.session_label.configure(text="AI 团队 · 各阶段独立会话" if self.run_mode.get() == RUN_MODES[1] else "新会话")

    def _team_stage(self, message):
        if not self.team_running:
            return
        request_id = message.get("request_id")
        if request_id and self.team_request_id and str(request_id) != self.team_request_id:
            return
        data = message.get("data", {})
        if not isinstance(data, dict):
            return
        self._record_team_stage(data)

    def _record_team_stage(self, data):
        if data.get("session_id"):
            self.team_session_ids.add(str(data["session_id"]))
        signature = tuple(str(data.get(key, "")) for key in ("role", "phase", "status", "model_id", "model", "text"))
        if signature in self.team_stage_seen:
            return
        self.team_stage_seen.add(signature)
        role = data.get("role", "")
        name = data.get("role_name") or dict(ROLES).get(role, role)
        status = str(data.get("status", ""))
        phase = str(data.get("phase", ""))
        label = {"running": "开始", "started": "开始", "start": "开始", "completed": "完成",
                 "complete": "完成", "blocked": "阻塞", "cancelled": "已停止", "failed": "失败"}.get(status, status or phase)
        heading = f"[AI 团队 · {name} · {label} · {phase}] {data.get('model_id', '')} / {data.get('model', '')}"
        text = heading + ("\n" + str(data["text"]) if data.get("text") else "") + "\n"
        self._append_text(self.chat, "\n" + text)
        self._append_text(self.team_progress, text)
        self.team_status.set(f"{name} · {label} · {phase}")

    def _start_team_run(self):
        self.team_running = True
        self.team_request_id = None
        self.team_stage_seen.clear()
        self.session_id = None
        self.session_label.configure(text="AI 团队 · 各阶段独立会话")
        self.team_status.set("串行团队运行中…")
        self._set_text(self.team_progress, "串行顺序：主控 → 需求 → 开发 → 测试 → 审查 → 主控汇总\n")

    def _finish_team_run(self, result):
        for stage in result.get("stages", []):
            if isinstance(stage, dict):
                self._record_team_stage(stage)
        status = str(result.get("status", "完成"))
        summary = f"[AI 团队 · {status}]\n运行 ID：{result.get('run_id', '')}\n{result.get('text', '')}\n"
        if result.get("report_path"):
            summary += f"报告保存路径：{result['report_path']}\n"
        self._append_text(self.chat, "\n" + summary)
        self._append_text(self.team_progress, "\n" + summary)
        self.team_status.set(f"团队任务：{status}")
        self.team_running = False
        self.team_request_id = None
        self.session_id = None
        self._log(summary)
