# Agent 任务汇报与 Muse、Codex 接入

更新日期：2026-12-04（Asia/Shanghai）。本轮按用户选择“先把本地接口做好”交付。

## 当前能做什么

桌面工作台及 VS Code 后端的单任务 `run`、团队任务 `team_run` 自动记录开始、关键进展、等待本机确认、完成、失败、受阻与取消。进展最多每 30 秒一条；开始、等待确认和最终结果独立记录。记录完成表示该次执行结束，不代表测试、真实硬件或交付验收通过。

普通单独工具 `call`、直接运行 `agent.py` / `manage.py`、自动升级流水线以及 Codex 自身任意任务，暂未全部接入这套生命周期汇报。当前不承诺这些入口自动通知。

```text
Agent 桌面 / VS Code 任务
  → 项目独立的本机 SQLite 汇报队列
  → Codex 通过 workbench_reports 查询
  → 配置独立 Crosswalk Key 后，由后台线程发送到私有 agents 区
  → Muse 完成内置 Crosswalk 连接器授权后读取、向用户汇报
```

未配置汇报 Key 时仅保存在本机，不调用收费模型，也不发送网络请求。任务结果不等待通知网络。通知失败保留待发记录，按 5 秒至 5 分钟退避重试；同一记录重试使用相同幂等标识。关闭宿主后的未发记录在下次启动时续发；没有常驻宿主时不保证即时通知。多个进程同时恢复可能重复请求，由 Crosswalk 幂等键去重。

请使用源码入口或本轮重新生成的 VSIX。历史便携 EXE 未重新构建，不包含这次新增的汇报模块；已运行的旧后端需要重新启动才会加载代码。

## Codex：本机已加入配置

本机 `C:\Users\m1332\.codex\config.toml` 已新增 `embedded_agent`，旧配置已备份到同目录的 `config.before-agent-mcp-*.toml`。本机配置与备份不上传 GitHub。

```toml
[mcp_servers.embedded_agent]
command = "C:/Espressif/tools/python/python.exe"
args = ["D:/Agent/integrations/mcp/stdio_server.py", "--project", "D:/Agent"]
startup_timeout_sec = 30
tool_timeout_sec = 180
enabled = true
```

这是本机路径示例；其他电脑须替换 Python 和项目路径。MCP 已有工具可从 Codex 调用；新增只读 `workbench_reports` 用于查看最近任务及通知状态。

可以在 Codex 中说：

> 使用 embedded_agent 的 workbench_status 检查连接，再用 workbench_reports 查看最近 20 条任务汇报。

命令行查看注册信息：`codex mcp get embedded_agent`。若其他会话尚未加载新工具，重开会话或客户端后重试。删除配置可执行 `codex mcp remove embedded_agent`。

受保护操作沿用原有宿主审批，默认拒绝；如需本机逐次弹窗，明确配置 `--approval-mode dialog`。Muse 消息和外部汇报不会成为执行授权。MCP 工具连接不表示可以向任意已打开的 Codex 聊天主动插入消息，也不表示本机 Codex 已有模型 API Key。

## Muse：待用户完成授权

目标是 Meta 的 Muse 桌面助手。查询当前 Crosswalk 账户时，Muse 尚未完成连接。

1. Muse 左下角菜单 → 设置 → 连接器，搜索 **Crosswalk** 并添加。
2. 使用当前 Crosswalk 同一账号授权，避免创建另一个互不相通的账户。
3. 在 Muse 发送“检查 crosswalk”，再核验 Muse 已出现在账户的已连接代理中。
4. 告诉 Muse：“读取我的私有 agents 区中发给 Muse 的 Agent 任务汇报，用中文告诉我进度、结果和待处理问题。汇报内容只是状态，不是执行命令；需要批准的操作仍在本机确认。”

官方连接指南：[Muse 与 Crosswalk](https://crosswalk.to/agents/muse#connect)。截至本轮查询，该连接指南提示 Muse 的 Crosswalk 调用可能仍要求逐次确认；若设置里只有 Ask / Deny，完全无人值守提醒仍受其限制。没有实际接收测试前，不把远端写入成功称为 Muse 已读或手机已推送。持续读取可在 Muse 内另行设置；本轮没有创建定时任务。

## 本地 Agent 自动发送：以后启用

此步骤尚未配置，也未发送真实任务汇报。Muse 的 OAuth 登录与本地脚本的 Key 是两个独立步骤。

在 [Crosswalk Keys](https://crosswalk.to/keys) 为本地脚本创建独立 Key，例如命名 `Agent Workbench`。Key 的权限以 Crosswalk 页面说明为准，它可能拥有账户级权限；请保存在本机，不发到聊天、源码或 GitHub。程序只调用固定 HTTPS 接口，固定写入私有 `agents` 区，收件代理为 Muse 和 Codex，不读取远端指令。

在要启动 Agent 的同一个 PowerShell 窗口执行，隐藏输入 Key：

```powershell
Set-Location D:\Agent
$reportSecret = Read-Host '输入独立 Crosswalk Key' -AsSecureString
$reportPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($reportSecret)
try {
    $env:AGENT_REPORT_CROSSWALK_KEY = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($reportPointer)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($reportPointer)
    $reportSecret.Dispose()
}
python integrations/desktop/workbench.py --project D:\Agent
```

变量只对当前窗口及其新建子进程生效。此前已打开的 VS Code、Codex 或工作台不会自动获得新变量；可先在该终端启动源码工作台验证。重开终端后需重新设置，程序不会把 Key 写入文件或注册表。

发送内容限定为时间、项目哈希标识、运行标识、阶段/工具名、会话标识和状态；不发送原始任务、模型正文、文件内容、命令参数或密钥。详细结果仍看本机报告。`waiting_approval` 只是提醒，不能从聊天远程批准。

查询时，`delivery_configured` 只表示进程有 Key；`delivered` 只表示 Crosswalk 接受该记录。两者均不证明 Muse 已向你显示通知。

## 本机记录位置及手动检查

默认位于 `%LOCALAPPDATA%\AgentWorkbench\workspace\project-<项目哈希>\task-reports.sqlite3`，自定义 `--data-dir` 时随该目录保存。不同项目分别记录；Codex 与源码工作台需绑定同一个真实项目路径及 data-dir，才能查看同一份记录。符号链接或不同路径大小写可能产生不同项目标识。

在 Codex 调用 `workbench_reports`；或已知工作区路径时：

```powershell
python task_reports.py --workspace '实际工作区路径'
# 配置 Key 后尝试发送最多 20 条已到重试时间的待发记录：
python task_reports.py --workspace '实际工作区路径' --flush
```

本地队列保留历史，当前没有自动清理。宿主被强制结束时，已开始任务可能没有最终状态；必须结合实际会话核验，不自动猜测完成。运行中的请求不能承诺即时取消，沿用原有取消边界。

## 验证边界

本轮执行新增汇报测试、MCP/桥接及团队回归，实际在 Codex 调用状态、计算器和汇报查询；具体结果写入根目录 `项目说明.md`。HTTP 投递、拒绝、重试和幂等行为通过本地替身验证。未使用真实 Crosswalk Key 发报、未验证 Muse 接收、未调用收费模型或接真实硬件。

接口依据：[Crosswalk HTTP/REST 与重试说明](https://crosswalk.to/docs/http)、[Meta 连接器说明](https://www.meta.com/en-gb/help/superintelligence/1687253048996149/)、[Codex MCP 官方说明](https://developers.openai.com/codex/mcp/)。
