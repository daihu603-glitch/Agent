'use strict';

const vscode = require('vscode');
const { Backend } = require('./backend');
const { Sidebar } = require('./sidebar');

function activate(context) {
  const output = vscode.window.createOutputChannel('Agent 工作台');
  const backend = new Backend(vscode, context, output);
  const sidebar = new Sidebar(vscode, context, backend, output);
  context.subscriptions.push(output, backend, sidebar);
  context.subscriptions.push(vscode.window.registerWebviewViewProvider('agentWorkbench.sidebar', sidebar));
  const register = (name, handler) => context.subscriptions.push(vscode.commands.registerCommand(`agentWorkbench.${name}`, async () => {
    try { return await handler(); }
    catch (error) {
      output.appendLine(error.message);
      await vscode.window.showErrorMessage(`Agent：${error.message}`);
    }
  }));
  const focus = () => vscode.commands.executeCommand('agentWorkbench.sidebar.focus');
  register('open', focus);
  register('upgrade', async () => {
    backend.requireTrust();
    const { findCore } = require('./backend');
    const config = vscode.workspace.getConfiguration('agentWorkbench');
    const core = await findCore(context.extensionPath, config.get('corePath', '').trim());
    const chosen = await vscode.window.showOpenDialog({ canSelectFiles: true, canSelectFolders: false,
      canSelectMany: false, title: '选择已审核的 upgrade.local.yaml', filters: { YAML: ['yaml', 'yml'] } });
    if (!chosen?.[0] || chosen[0].scheme !== 'file') return;
    const action = await vscode.window.showQuickPick([
      { label: '检查升级环境', value: 'doctor' },
      { label: '总结问题、分支修复与测试', value: 'run' },
      { label: '发布已通过测试的草稿 PR', value: 'publish' }
    ], { title: '自动升级：主分支始终由你审核合并' });
    if (!action) return;
    const args = [require('node:path').join(core, 'manage.py'), 'upgrade', action.value, '--config', chosen[0].fsPath];
    if (action.value !== 'doctor') {
      const value = await vscode.window.showInputBox({ title: action.value === 'run' ? '描述待修复问题' : '输入已验证候选的 run_id',
        prompt: '终端会展示计划并等待你的确认；不会自动合并' });
      if (!value?.trim()) return;
      args.push(action.value === 'run' ? '--issue' : '--run-id', value.trim());
    }
    backend.requireTrust();
    const python = config.get('pythonPath', 'python').trim();
    if (!python || /[\r\n\0]/.test(python)) throw new Error('Python 解释器路径无效');
    // Pass argv directly to a terminal process; never interpolate into shell text.
    const terminal = vscode.window.createTerminal({ name: 'Agent 自动升级', shellPath: python, shellArgs: args, cwd: core });
    terminal.show();
  });
  register('chooseCore', async () => {
    backend.requireTrust();
    const selected = await vscode.window.showOpenDialog({
      canSelectFiles: false, canSelectFolders: true, canSelectMany: false,
      title: '选择包含 ide_bridge.py 或 core/ide_bridge.py 的目录', openLabel: '使用核心目录'
    });
    if (!selected?.[0]) return;
    if (selected[0].scheme !== 'file') throw new Error('仅支持本机目录');
    const { findCore } = require('./backend');
    await findCore(context.extensionPath, selected[0].fsPath);
    await vscode.workspace.getConfiguration('agentWorkbench').update('corePath', selected[0].fsPath, vscode.ConfigurationTarget.Global);
  });
  register('choosePython', async () => {
    backend.requireTrust();
    const value = await vscode.window.showInputBox({
      title: '设置 Python 解释器', prompt: '输入可执行文件绝对路径或 PATH 命令名（不含参数）',
      value: vscode.workspace.getConfiguration('agentWorkbench').get('pythonPath', 'python'),
      validateInput: (input) => !input.trim() || /[\r\n\0]/.test(input) ? '请输入有效的解释器路径或命令名' : undefined
    });
    if (value !== undefined) await vscode.workspace.getConfiguration('agentWorkbench').update('pythonPath', value.trim(), vscode.ConfigurationTarget.Global);
  });
  register('environment', async () => { await focus(); sidebar.showTab('environment'); await sidebar.refresh(); });
  register('openImports', () => backend.openImports());
  register('restart', async () => { sidebar.resetConversation(); await backend.restart(); await sidebar.refresh(); });
  register('chooseProject', () => backend.chooseProject());
  register('selfCheck', async () => {
    const client = await backend.ensure();
    const status = await client.request('status');
    const calculation = await client.request('call', { name: 'calculator', arguments: { expression: '6*7' } });
    if (!calculation.success || calculation.content !== '42') throw new Error('工具连接自检失败');
    await focus();
    sidebar.setStatus(status);
    sidebar.state.result = calculation;
    sidebar.addLog(`连接自检通过：${status.tools_count} 个工具；计算器 6*7=42；未调用模型。`);
    sidebar.publish();
    output.appendLine('连接自检通过：' + JSON.stringify({ status, calculation }));
    return { status, calculation };
  });
  register('memory', async () => {
    backend.requireTrust();
    const client = await backend.ensure();
    const { memories } = await client.request('memory', { action: 'pending' });
    const selected = await vscode.window.showQuickPick(memories.map(item => ({ label: item.content.slice(0, 90), description: item.memory_id, item })), { title: '审核项目记忆候选' });
    if (!selected) return;
    const choice = await vscode.window.showWarningMessage('批准此项目记忆？', { modal: true, detail: selected.item.content }, '批准', '保留待审');
    if (choice === '批准' && vscode.workspace.isTrusted) await client.request('memory', { action: 'approve', id: selected.item.memory_id });
    await sidebar.refresh();
  });
  context.subscriptions.push(vscode.workspace.onDidChangeConfiguration((event) => {
    if (!event.affectsConfiguration('agentWorkbench')) return;
    backend.stop();
    sidebar.resetConversation();
    void vscode.window.showInformationMessage('Agent 设置已更新，请连接或刷新工作台。');
  }));
  context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(() => {
    backend.stop();
    backend.projectRoot = undefined;
    sidebar.resetConversation();
  }));
  context.subscriptions.push(vscode.workspace.onDidGrantWorkspaceTrust(() => sidebar.publish()));
}

module.exports = { activate };
