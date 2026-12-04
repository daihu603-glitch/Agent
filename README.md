# Agent 全流程开发与交付工作台

Python 开发智能体，提供模型工具调用、需求与验收证据、桌面工作台、VS Code 扩展、串行 AI 团队及经人工审核的自动修复流程。

## 开始运行

需要 Python 3.11、Git；按目标平台另装 SDK。PowerShell：

```powershell
python -m pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml
# 在本机环境中配置 DEEPSEEK_API_KEY，随后执行：
python agent.py --doctor
python integrations/desktop/workbench.py --project .
```

现有 config.yaml 请保留并核对配置，勿覆盖。本机 Key、会话与客户数据不进入仓库。模型调用会发送选定上下文并产生 API 用量。

## 自动修复与审核

```text
问题记录 → 独立分支修复 → 固定测试 → GitHub 草稿 PR → 仓库所有者审核合并
```

详见 [自动升级使用说明](自动升级使用说明.md)。运行一次处理一个问题，没有自动合并或后台定时修改。VS Code 扩展可用 `python build_workbench.py` 生成本地 VSIX，再通过“从 VSIX 安装”加载。

## 资料

- [Muse 与 Codex 接入说明](Muse与Codex接入说明.md)：本机任务汇报、Codex 查询、Muse 授权与后续通知配置。
- [源码与本机文件说明](源码与本机文件说明.md)：GitHub 上传范围、本机保留文件、新机器获取及 VS Code 提交流程。
- [环境与资源包安装清单](环境与资源包安装清单.md)：基础必装、Python 依赖、平台选装工具及官网下载入口。
- [项目说明与迭代记录](项目说明.md)：当前状态、实际验证与已知边界，每次迭代必须更新。
- [环境配置与使用说明](环境配置与使用说明.md)：各目标平台的环境前提。
- [持续维护规则](Agent%20项目的持续维护规则.md)。
- [待实现功能与方案](待实现功能与方案.md)。

`workspace/`、分发包、缓存、私密配置和第三方运行环境不纳入源码版本管理。项目说明中的历史本机证据链接可能仅在原开发机器存在；公开验证概况见 [0.4.0 验证记录](UPGRADE_0.4.0_VALIDATION.md)。源码/仿真通过不代表真实设备或客户验收通过。
