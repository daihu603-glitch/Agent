'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');
const { EventEmitter } = require('node:events');
const { ProtocolClient } = require('./protocol-client');
const { confirmOperation } = require('./native-actions');

async function findCore(extensionPath, configured) {
  if (configured && !path.isAbsolute(configured)) throw new Error('核心目录必须是绝对路径');
  const candidates = configured ? [configured] : [path.join(extensionPath, 'runtime'), path.resolve(extensionPath, '../..')];
  for (const candidate of candidates) {
    for (const root of [candidate, path.join(candidate, 'core')]) {
      try {
        if ((await fs.stat(path.join(root, 'ide_bridge.py'))).isFile()) return await fs.realpath(root);
      } catch (error) {
        if (!['ENOENT', 'ENOTDIR'].includes(error.code)) throw error;
      }
    }
  }
  throw new Error('找不到 ide_bridge.py。请执行“Agent: 选择核心目录”。');
}

class Backend extends EventEmitter {
  constructor(vscode, context, output) {
    super();
    this.vscode = vscode;
    this.context = context;
    this.output = output;
    this.client = undefined;
    this.starting = undefined;
    this.generation = 0;
    this.projectRoot = undefined;
    this.coreRoot = undefined;
    this.dataDir = path.join(context.globalStorageUri.fsPath, 'state');
    this.approvalQueue = Promise.resolve();
    this.approvals = new Set();
    this.disposed = false;
  }

  requireTrust() {
    if (!this.vscode.workspace.isTrusted) throw new Error('请先通过 VSCode 的工作区信任功能信任当前项目。');
    if (this.disposed) throw new Error('扩展已停止');
  }

  async chooseProject() {
    this.requireTrust();
    const selected = await this.vscode.window.showOpenDialog({
      canSelectFiles: false, canSelectFolders: true, canSelectMany: false,
      openLabel: '选择项目文件夹', title: '选择 Agent 操作的项目'
    });
    if (!selected?.[0]) return false;
    if (selected[0].scheme !== 'file') throw new Error('仅支持本机文件夹');
    const folders = this.vscode.workspace.workspaceFolders || [];
    if (!this.vscode.workspace.updateWorkspaceFolders(folders.length, 0, { uri: selected[0] })) {
      throw new Error('无法将项目加入 VSCode 工作区');
    }
    // Workspace changes may restart the extension host; the chosen folder is always a real workspace folder.
    return true;
  }

  async selectProject() {
    let folders = (this.vscode.workspace.workspaceFolders || []).filter((folder) => folder.uri.scheme === 'file');
    if (!folders.length) {
      if (!(await this.chooseProject())) throw new Error('尚未选择项目文件夹');
      folders = (this.vscode.workspace.workspaceFolders || []).filter((folder) => folder.uri.scheme === 'file');
      if (!folders.length) throw new Error('项目正在加入工作区，请稍后连接');
    }
    if (this.projectRoot && folders.some((folder) => folder.uri.fsPath === this.projectRoot)) return this.projectRoot;
    const active = this.vscode.window.activeTextEditor?.document.uri;
    const activeFolder = active && this.vscode.workspace.getWorkspaceFolder(active);
    let chosen = activeFolder && folders.find((folder) => folder.uri.toString() === activeFolder.uri.toString());
    if (!chosen && folders.length > 1) {
      chosen = await this.vscode.window.showQuickPick(folders.map((folder) => ({ label: folder.name, description: folder.uri.fsPath, folder })), {
        title: '选择 Agent 项目', placeHolder: '后端将只绑定到这个项目'
      });
      chosen = chosen?.folder;
      if (!chosen) throw new Error('未选择项目');
    }
    return (chosen || folders[0]).uri.fsPath;
  }

  async ensure() {
    this.requireTrust();
    if (this.client && !this.client.closed) return this.client;
    if (this.starting) return this.starting;
    const generation = this.generation;
    const starting = this.start(generation);
    this.starting = starting;
    try { return await starting; }
    finally { if (this.starting === starting) this.starting = undefined; }
  }

  async start(generation) {
    const config = this.vscode.workspace.getConfiguration('agentWorkbench');
    const python = config.get('pythonPath', 'python').trim();
    if (!python || /[\r\n\0]/.test(python)) throw new Error('Python 设置必须是可执行文件路径或命令名');
    const project = await this.selectProject();
    const core = await findCore(this.context.extensionPath, config.get('corePath', '').trim());
    await fs.mkdir(this.dataDir, { recursive: true });
    this.requireTrust();
    if (generation !== this.generation) throw new Error('连接启动已取消');
    this.projectRoot = path.resolve(project);
    this.coreRoot = core;
    const client = new ProtocolClient(python, [path.join(core, 'ide_bridge.py'), '--project', this.projectRoot, '--data-dir', this.dataDir], { cwd: core });
    this.client = client;
    this.approvals = new Set();
    this.output.appendLine(`启动后端：${core}\n项目：${this.projectRoot}\n运行目录：${this.dataDir}`);
    client.on('stderr', (text) => this.output.append(text));
    client.on('event', (message) => this.handleEvent(client, message));
    client.on('closed', (error) => {
      if (this.client !== client) return;
      this.client = undefined;
      this.output.appendLine(error.message);
      this.emit('connection', { connected: false, message: error.message });
    });
    try {
      const status = await client.request('status');
      if (client !== this.client || generation !== this.generation) throw new Error('连接已更新');
      this.emit('connection', { connected: true, message: '已连接' });
      this.emit('status', status);
      return client;
    } catch (error) {
      client.dispose();
      throw error;
    }
  }

  handleEvent(client, message) {
    if (client !== this.client || client.closed) return;
    if (message.event === 'approval') {
      const id = message.data?.approval_id;
      if (!['string', 'number'].includes(typeof id) || this.approvals.has(id)) return;
      if (this.approvals.size >= 1000) {
        client.dispose();
        return;
      }
      this.approvals.add(id);
      // Keep native dialogs serialized and bind the reply to the originating process.
      this.approvalQueue = this.approvalQueue.then(async () => {
        if (client !== this.client || client.closed) return;
        let allowed = false;
        try { allowed = await confirmOperation(this.vscode, message.data.operation); }
        catch (error) { this.output.appendLine(`审批失败：${error.message}`); }
        if (client !== this.client || client.closed) return;
        await client.request('approval', { approval_id: id, allowed });
      }).catch((error) => this.output.appendLine(`无法回复审批：${error.message}`));
      this.emit('event', { event: 'log', request_id: message.request_id, data: { text: '等待 VSCode 原生操作确认…' } });
      return;
    }
    this.emit('event', message);
  }

  async request(method, params = {}, options = {}) {
    const client = await this.ensure();
    this.requireTrust();
    return client.request(method, params, options);
  }

  async cancel() {
    this.requireTrust();
    if (!this.client || this.client.closed) return { status: 'idle' };
    return this.client.cancel();
  }

  stop() {
    this.generation++;
    const client = this.client;
    this.client = undefined;
    this.starting = undefined;
    client?.dispose();
    this.emit('connection', { connected: false, message: '后端已停止' });
  }

  async restart() {
    this.stop();
    return this.ensure();
  }

  async openImports() {
    this.requireTrust();
    const status = await this.request('status');
    const runtime = await fs.realpath(this.dataDir);
    const imports = path.join(runtime, 'imports');
    // Ignore backend-provided paths outside extension storage, including symbolic-link escapes.
    await fs.mkdir(imports, { recursive: true });
    const { isWithin } = require('./native-actions');
    const actual = await fs.realpath(imports);
    if (!isWithin(runtime, actual)) throw new Error('导入目录不能指向运行目录外部');
    if (status.imports_dir && path.resolve(status.imports_dir) !== path.resolve(imports)) {
      this.output.appendLine('后端导入目录与默认目录不同；打开扩展运行目录中的 imports。');
    }
    this.requireTrust();
    await this.vscode.commands.executeCommand('revealFileInOS', this.vscode.Uri.file(actual));
  }

  dispose() {
    this.disposed = true;
    this.stop();
    this.removeAllListeners();
  }
}

module.exports = { Backend, findCore };
