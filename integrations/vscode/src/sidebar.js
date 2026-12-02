'use strict';

const { webviewHtml } = require('./webview-html');
const { openWorkspaceFile } = require('./native-actions');

const MAX_TEXT = 200000;
const text = (value) => typeof value === 'string' ? value.slice(0, MAX_TEXT) : JSON.stringify(value ?? '', null, 2).slice(0, MAX_TEXT);

class Sidebar {
  constructor(vscode, context, backend, output) {
    this.vscode = vscode;
    this.context = context;
    this.backend = backend;
    this.output = output;
    this.state = {
      connected: false, connection: '尚未连接', running: false, loading: false,
      status: {}, tools: [], selectedTools: [], skills: [], warnings: [], sessions: [],
      messages: [], logs: [], memories: [], sessionId: null, result: null, error: ''
    };
    this.version = 0;
    this.active = undefined;
    this.pendingLogs = [];
    this.onConnection = ({ connected, message }) => {
      this.state.connected = connected;
      this.state.connection = message;
      this.publish();
    };
    this.onStatus = (status) => { this.setStatus(status); this.publish(); };
    this.onEvent = (event) => {
      if (event.event === 'log' && typeof event.data?.text === 'string') this.addLog(event.data.text);
      if (event.event === 'state') this.addLog(`状态：${text(event.data)}`);
      if (event.event === 'skill_loaded') this.addLog(`自动加载技能：${text(event.data)}`);
      if (event.event === 'experience_candidate') this.addLog(`项目经验待审核：${text(event.data)}`);
      if (event.event === 'tool_start') this.addLog(`调用工具：${text(event.data)}`);
      if (event.event === 'tool_result') this.addLog(`工具结果：${text(event.data)}`);
      if (event.event === 'session' && event.data?.session_id) { this.state.sessionId = event.data.session_id; this.publish(); }
    };
    backend.on('connection', this.onConnection);
    backend.on('status', this.onStatus);
    backend.on('event', this.onEvent);
  }

  resolveWebviewView(view) {
    this.viewSubscriptions?.forEach((subscription) => subscription.dispose());
    this.view = view;
    view.webview.options = { enableScripts: true, localResourceRoots: [this.vscode.Uri.joinPath(this.context.extensionUri, 'media')] };
    view.webview.html = webviewHtml(this.vscode, this.context, view.webview);
    this.viewSubscriptions = [view.webview.onDidReceiveMessage((message) => {
      void this.handleMessage(message).catch((error) => this.showError(error));
    }), view.onDidDispose(() => { if (this.view === view) this.view = undefined; })];
  }

  setStatus(status) {
    // Only expose the documented non-secret status fields.
    this.state.status = Object.fromEntries(['provider', 'model', 'key_configured', 'tools_count', 'skills_count', 'project_root', 'data_dir', 'imports_dir'].map((key) => [key, status?.[key]]));
  }

  publish() {
    clearTimeout(this.logTimer);
    this.pendingLogs = [];
    this.post({ type: 'state', state: { ...this.state, trusted: this.vscode.workspace.isTrusted } });
  }

  post(message) {
    if (this.view) void this.view.webview.postMessage(message).then(undefined, () => {});
  }

  addLog(value) {
    const entry = { text: text(value).slice(0, 8000), time: new Date().toLocaleTimeString('zh-CN') };
    this.state.logs.push(entry);
    this.state.logs = this.state.logs.slice(-250);
    this.pendingLogs.push(entry);
    this.pendingLogs = this.pendingLogs.slice(-250);
    if (!this.logTimer) this.logTimer = setTimeout(() => {
      this.logTimer = undefined;
      this.post({ type: 'logs', entries: this.pendingLogs });
      this.pendingLogs = [];
    }, 80);
  }

  showError(error) {
    this.state.error = text(error.message || error);
    this.output.appendLine(this.state.error);
    this.publish();
  }

  showTab(tab) { this.post({ type: 'tab', tab }); }

  resetConversation() {
    this.version++;
    this.active = undefined;
    Object.assign(this.state, { running: false, loading: false, messages: [], logs: [], sessionId: null, result: null, error: '', tools: [], selectedTools: [], skills: [], sessions: [], memories: [], status: {} });
    this.publish();
  }

  async refresh() {
    if (this.state.loading || this.state.running) return;
    this.state.loading = true;
    this.state.error = '';
    this.publish();
    const version = this.version;
    try {
      const client = await this.backend.ensure();
      const results = await Promise.allSettled([
        client.request('status'), client.request('tools'), client.request('skills', { query: '', limit: 50 }), client.request('sessions')
      ]);
      if (version !== this.version) return;
      if (results[0].status === 'fulfilled') this.setStatus(results[0].value);
      if (results[1].status === 'fulfilled') {
        this.state.tools = (results[1].value.tools || []).slice(0, 2000);
        this.state.selectedTools = this.state.selectedTools.filter((name) => this.state.tools.some((tool) => tool.name === name));
      }
      if (results[2].status === 'fulfilled') {
        this.state.skills = (results[2].value.skills || []).slice(0, 100);
        this.state.warnings = results[2].value.warnings || [];
      }
      if (results[3].status === 'fulfilled') this.state.sessions = (results[3].value.sessions || []).slice(0, 500);
      this.state.error = results.filter((result) => result.status === 'rejected').map((result) => result.reason.message).join('\n');
    } finally {
      if (version === this.version) { this.state.loading = false; this.publish(); }
    }
  }

  validateTools(names) {
    if (!Array.isArray(names) || names.length > this.state.tools.length || names.some((name) => typeof name !== 'string' || !this.state.tools.some((tool) => tool.name === name))) {
      throw new Error('工具白名单包含未知工具，请刷新工具列表');
    }
    return [...new Set(names)];
  }

  async perform(kind, params) {
    if (this.state.running || this.state.loading) throw new Error('请等待当前操作完成');
    this.backend.requireTrust();
    const active = { cancelled: false, version: this.version };
    this.active = active;
    this.state.running = true;
    this.state.error = '';
    this.state.result = null;
    this.state.logs = [];
    if (kind === 'run') {
      this.state.messages.push({ role: 'user', content: params.task });
      this.state.messages = this.state.messages.slice(-100);
    }
    this.publish();
    try {
      const client = await this.backend.ensure();
      if (active.cancelled || active.version !== this.version) return;
      this.backend.requireTrust();
      const result = await client.request(kind, params, { timeoutMs: 0 });
      if (active.version !== this.version) return;
      this.state.result = result;
      if (kind === 'run') {
        this.state.sessionId = result.session_id || null;
        this.state.messages.push({ role: 'assistant', content: text(result.text) });
        this.state.messages = this.state.messages.slice(-100);
      }
      this.addLog(`任务结束：${result.status || (result.success ? 'success' : '完成')}`);
      const sessions = await client.request('sessions').catch(() => undefined);
      if (sessions && active.version === this.version) this.state.sessions = (sessions.sessions || []).slice(0, 500);
    } finally {
      if (active.version === this.version) {
        this.active = undefined;
        this.state.running = false;
        this.publish();
      }
    }
  }

  async readData(method, params, apply) {
    if (this.state.running || this.state.loading) throw new Error('请等待当前操作完成');
    const version = this.version;
    this.state.loading = true;
    this.state.error = '';
    this.publish();
    try {
      const result = await this.backend.request(method, params);
      if (version === this.version) apply(result);
    } finally {
      if (version === this.version) { this.state.loading = false; this.publish(); }
    }
  }

  async handleMessage(message) {
    if (!message || typeof message.type !== 'string') return;
    if (message.type === 'ready') { this.publish(); return; }
    if (message.type === 'setup') {
      const commands = { core: 'chooseCore', python: 'choosePython', imports: 'openImports', restart: 'restart', project: 'chooseProject', memory: 'memory', selfCheck: 'selfCheck' };
      if (Object.hasOwn(commands, message.action)) await this.vscode.commands.executeCommand(`agentWorkbench.${commands[message.action]}`);
      return;
    }
    if (message.type === 'refresh') { await this.refresh(); return; }
    if (message.type === 'cancel') {
      if (this.active) this.active.cancelled = true;
      const result = await this.backend.cancel();
      this.addLog(`已请求取消：${result.status || '等待任务安全停止'}`);
      return;
    }
    if (message.type === 'openFile') {
      await openWorkspaceFile(this.vscode, message.path, this.backend.projectRoot);
      return;
    }
    if (message.type === 'selectTools') {
      if (this.state.running) return;
      this.state.selectedTools = this.validateTools(message.names);
      this.publish();
      return;
    }
    if (message.type === 'run') {
      if (typeof message.task !== 'string' || !message.task.trim() || message.task.length > 100000) throw new Error('任务不能为空，且不能超过 100000 字符');
      const params = { task: message.task.trim() };
      if (message.automatic !== true) params.allowed_tools = [...this.state.selectedTools];
      if (this.state.sessionId) params.session_id = this.state.sessionId;
      await this.perform('run', params);
      return;
    }
    if (message.type === 'call') {
      if (typeof message.name !== 'string' || !this.state.selectedTools.includes(message.name)) throw new Error('请先将工具加入白名单');
      if (typeof message.arguments !== 'string' || message.arguments.length > 100000) throw new Error('工具参数过长');
      let args;
      try { args = JSON.parse(message.arguments); } catch { throw new Error('工具参数必须是有效 JSON'); }
      if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('工具参数必须是 JSON 对象');
      await this.perform('call', { name: message.name, arguments: args });
      return;
    }
    if (message.type === 'searchSkills') {
      if (typeof message.query !== 'string' || message.query.length > 1000) throw new Error('技能查询过长');
      await this.readData('skills', { query: message.query, limit: 50 }, (result) => {
        this.state.skills = (result.skills || []).slice(0, 100);
        this.state.warnings = result.warnings || [];
      });
      return;
    }
    if (message.type === 'loadSession') {
      if (typeof message.id !== 'string' || !message.id || message.id.length > 500) throw new Error('无效的会话 ID');
      await this.readData('history', { session_id: message.id }, (result) => {
        this.state.sessionId = message.id;
        this.state.messages = (result.messages || []).slice(-100).map((item) => ({ role: text(item.role), content: text(item.content ?? item.text) }));
        this.state.result = null;
        this.state.logs = [];
        this.showTab('chat');
      });
      return;
    }
    if (message.type === 'newSession') {
      if (this.state.running || this.state.loading) return;
      Object.assign(this.state, { sessionId: null, messages: [], result: null, logs: [], error: '' });
      this.publish();
      return;
    }
    if (message.type === 'memory') {
      // Memory approval/deletion is deliberately unavailable to webview messages.
      if (!['list', 'pending'].includes(message.action)) return;
      await this.readData('memory', { action: message.action }, (result) => { this.state.memories = (result.memories || []).slice(0, 100); });
    }
    // Unknown messages, especially approval/confirmOperation, cannot invoke backend methods.
  }

  dispose() {
    clearTimeout(this.logTimer);
    this.viewSubscriptions?.forEach((subscription) => subscription.dispose());
    this.backend.off('connection', this.onConnection);
    this.backend.off('status', this.onStatus);
    this.backend.off('event', this.onEvent);
    this.view = undefined;
  }
}

module.exports = { Sidebar };
