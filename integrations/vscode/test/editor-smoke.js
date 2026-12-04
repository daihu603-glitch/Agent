'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const vscode = require('vscode');

async function run() {
  const output = process.env.AGENT_EDITOR_TEST_RESULT;
  try {
    assert.ok(vscode.workspace.isTrusted, '测试工作区未受信任，不能执行 Agent');
    const extension = vscode.extensions.getExtension('agent-local.agent-workbench');
    assert.ok(extension, '未发现工作台扩展');
    await vscode.workspace.getConfiguration('agentWorkbench').update('corePath', process.env.AGENT_EDITOR_TEST_CORE, vscode.ConfigurationTarget.Global);
    await vscode.workspace.getConfiguration('agentWorkbench').update('pythonPath', process.env.AGENT_EDITOR_TEST_PYTHON, vscode.ConfigurationTarget.Global);
    await extension.activate();
    await vscode.commands.executeCommand('agentWorkbench.open');
    const result = await vscode.commands.executeCommand('agentWorkbench.selfCheck');
    assert.ok(result?.status.tools_count >= 100, '工具连接自检未返回工具列表');
    assert.equal(result.calculation.content, '42');
    const root = vscode.workspace.workspaceFolders[0].uri.fsPath;
    const document = await vscode.workspace.openTextDocument(vscode.Uri.file(path.join(root, 'agent.py')));
    await vscode.window.showTextDocument(document);
    assert.ok(document.getText().includes('class Agent'));
    await fs.writeFile(output, JSON.stringify({status:'passed', tools:result.status.tools_count, calculator:result.calculation.content, opened:document.fileName, model_called:false},null,2));
    await vscode.commands.executeCommand('agentWorkbench.restart');
  } catch (error) {
    if (output) await fs.writeFile(output, JSON.stringify({status:'failed',error:error.stack},null,2));
    throw error;
  }
}
module.exports = {run};
