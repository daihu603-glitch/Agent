'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');

function isWithin(root, target) {
  const relative = path.relative(root, target);
  return relative === '' || (!path.isAbsolute(relative) && relative !== '..' && !relative.startsWith(`..${path.sep}`));
}

async function workspaceFile(filePath, roots, projectRoot) {
  if (typeof filePath !== 'string' || !filePath || filePath.includes('\0')) throw new Error('无效的文件路径');
  const absolute = path.isAbsolute(filePath) ? filePath : path.resolve(projectRoot, filePath);
  const target = await fs.realpath(absolute);
  const allowedRoots = await Promise.all(roots.map((root) => fs.realpath(root)));
  if (!allowedRoots.some((root) => isWithin(root, target))) throw new Error('只能打开当前工作区内的文件');
  if (!(await fs.stat(target)).isFile()) throw new Error('所选路径不是文件');
  return target;
}

/** Only host-native UI can produce an approval decision. Never export this to the webview. */
async function confirmOperation(vscode, operation) {
  if (!vscode.workspace.isTrusted) return false;
  if (!operation || typeof operation.tool !== 'string' || !operation.tool ||
      !operation.arguments || typeof operation.arguments !== 'object' || Array.isArray(operation.arguments)) return false;
  const detail = `工具：${operation.tool}\n\n参数：\n${JSON.stringify(operation.arguments, null, 2)}\n\n制品 SHA-256：${operation.artifact_sha256 ? JSON.stringify(operation.artifact_sha256, null, 2) : '无'}\n\n仅批准以上操作一次；关闭窗口视为拒绝。`;
  if (detail.length > 32000) {
    await vscode.window.showErrorMessage('操作参数过长，无法完整展示，已拒绝审批。');
    return false;
  }
  const choice = await vscode.window.showWarningMessage('Agent 请求执行需要确认的操作', {
    modal: true, detail
  }, '允许本次', '拒绝');
  return choice === '允许本次' && vscode.workspace.isTrusted;
}

async function openWorkspaceFile(vscode, filePath, projectRoot) {
  if (!vscode.workspace.isTrusted) throw new Error('请先信任工作区');
  const roots = (vscode.workspace.workspaceFolders || []).filter((folder) => folder.uri.scheme === 'file').map((folder) => folder.uri.fsPath);
  const target = await workspaceFile(filePath, roots, projectRoot);
  if (!vscode.workspace.isTrusted) throw new Error('工作区信任状态已改变');
  await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(vscode.Uri.file(target)));
}

module.exports = { confirmOperation, openWorkspaceFile, workspaceFile, isWithin };
