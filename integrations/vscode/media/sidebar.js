'use strict';

(() => {
  const vscode = acquireVsCodeApi();
  const $ = (id) => document.getElementById(id);
  const persisted = vscode.getState() || {};
  let state = { tools: [], selectedTools: [], messages: [], logs: [], skills: [], sessions: [], memories: [] };
  let tab = ['chat', 'tools', 'skills', 'sessions', 'environment'].includes(persisted.tab) ? persisted.tab : 'chat';
  const send = (type, fields = {}) => vscode.postMessage({ type, ...fields });
  const string = (value) => typeof value === 'string' ? value : JSON.stringify(value ?? '', null, 2);
  const node = (tag, content, className) => {
    const element = document.createElement(tag);
    if (content !== undefined) element.textContent = string(content);
    if (className) element.className = className;
    return element;
  };
  const remember = () => vscode.setState({ tab, draft: $('task').value.slice(0, 100000), query: $('skills-query').value });

  function switchTab(name, focus = false) {
    if (!['chat', 'tools', 'skills', 'sessions', 'environment'].includes(name)) return;
    tab = name;
    document.querySelectorAll('[role="tab"]').forEach((button) => {
      const selected = button.dataset.tab === name;
      button.setAttribute('aria-selected', String(selected));
      button.tabIndex = selected ? 0 : -1;
      $(`panel-${button.dataset.tab}`).hidden = !selected;
      if (selected && focus) button.focus();
    });
    remember();
  }

  document.querySelectorAll('[role="tab"]').forEach((button, index, buttons) => {
    button.addEventListener('click', () => switchTab(button.dataset.tab));
    button.addEventListener('keydown', (event) => {
      let next;
      if (event.key === 'ArrowRight') next = (index + 1) % buttons.length;
      if (event.key === 'ArrowLeft') next = (index + buttons.length - 1) % buttons.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = buttons.length - 1;
      if (next === undefined) return;
      event.preventDefault();
      switchTab(buttons[next].dataset.tab, true);
    });
  });

  const card = (heading, description) => {
    const element = node('article', undefined, 'card');
    element.append(node('h3', heading), node('p', description, 'muted'));
    return element;
  };

  function renderTools() {
    const query = $('tool-filter').value.toLocaleLowerCase();
    const fragment = document.createDocumentFragment();
    state.tools.filter((tool) => `${tool.name} ${tool.description}`.toLocaleLowerCase().includes(query)).forEach((tool) => {
      const element = node('article', undefined, 'card');
      const label = node('label', undefined, 'tool-label');
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = state.selectedTools.includes(tool.name);
      checkbox.disabled = state.running || !state.trusted || state.loading;
      checkbox.addEventListener('change', () => {
        const names = new Set(state.selectedTools);
        if (checkbox.checked) names.add(tool.name); else names.delete(tool.name);
        state.selectedTools = [...names];
        send('selectTools', { names: state.selectedTools });
      });
      label.append(checkbox, node('span', tool.name));
      const details = node('details');
      details.append(node('summary', '参数结构'), node('pre', tool.input_schema || {}));
      element.append(label, node('p', tool.description || '暂无说明', 'tool-description'), details);
      fragment.append(element);
    });
    $('tools').replaceChildren(fragment);
    const selectedName = $('call-name').value;
    const options = state.selectedTools.map((name) => {
      const option = node('option', name);
      option.value = name;
      return option;
    });
    if (!options.length) { const option = node('option', '请先选择工具'); option.value = ''; options.push(option); }
    $('call-name').replaceChildren(...options);
    if (state.selectedTools.includes(selectedName)) $('call-name').value = selectedName;
  }

  function renderLogs(entries, replace = false) {
    if (replace || $('logs').querySelector('.muted')) $('logs').replaceChildren();
    const fragment = document.createDocumentFragment();
    entries.forEach((entry) => {
      const li = node('li');
      li.append(node('span', entry.time, 'log-time'), document.createTextNode(string(entry.text)));
      fragment.append(li);
    });
    $('logs').append(fragment);
    while ($('logs').children.length > 250) $('logs').firstElementChild.remove();
    if (!$('logs').children.length) $('logs').append(node('li', '尚无执行记录', 'muted'));
    $('logs').scrollTop = $('logs').scrollHeight;
  }

  function render() {
    const busy = state.running || state.loading;
    const disabled = busy || !state.trusted;
    $('connection').textContent = state.loading ? '正在连接与加载…' : state.running ? '正在执行任务…' : state.connection;
    $('connection').classList.toggle('connected', Boolean(state.connected));
    $('trust').hidden = Boolean(state.trusted);
    $('error').hidden = !state.error;
    $('error').textContent = state.error || '';
    $('refresh').disabled = busy || !state.trusted;
    $('run').disabled = disabled;
    $('task').disabled = state.running;
    $('automatic-tools').disabled = busy;
    $('cancel').disabled = !state.running;
    $('new-session').disabled = busy;
    $('skills-search').disabled = disabled;
    $('select-all').disabled = disabled;
    $('select-none').disabled = disabled;
    $('call').disabled = disabled || !state.selectedTools.length;
    $('call-name').disabled = disabled;
    $('call-arguments').disabled = state.running;
    $('tool-summary').textContent = `已选 ${state.selectedTools.length} 个工具。可在“工具”页设置白名单。`;
    $('session-label').textContent = state.sessionId ? `当前会话：${state.sessionId}` : '新会话 · 发送任务后自动创建';
    document.querySelectorAll('[data-setup], [data-memory], #open-file-form button').forEach((button) => {
      button.disabled = !state.trusted || busy;
    });
    const messages = document.createDocumentFragment();
    state.messages.forEach((message) => {
      const element = node('article', undefined, `message ${message.role === 'user' ? 'user' : 'assistant'}`);
      element.append(node('p', message.role === 'user' ? '你' : message.role === 'assistant' ? 'Agent' : message.role, 'message-label'), node('div', message.content, 'message-content'));
      messages.append(element);
    });
    if (!state.messages.length) messages.append(node('p', '从一个明确的目标开始。选择工具，然后描述任务。', 'muted'));
    $('messages').replaceChildren(messages);
    $('messages').scrollTop = $('messages').scrollHeight;
    $('result-card').hidden = !state.result;
    $('result').textContent = state.result ? string(state.result) : '';
    $('call-result').hidden = !state.result;
    $('call-result').textContent = state.result ? string(state.result) : '';
    renderLogs(state.logs, true);
    renderTools();
    const skills = state.skills.map((skill) => card(skill.name || skill.title || skill.id || '技能', skill.description || skill.summary || string(skill)));
    $('skills').replaceChildren(...skills);
    $('skills-warnings').hidden = !state.warnings?.length;
    $('skills-warnings').textContent = (state.warnings || []).map(string).join('\n');
    $('sessions').replaceChildren(...state.sessions.map((session) => {
      const id = string(session.session_id ?? session.id ?? '');
      const element = card(session.title || session.name || id || '会话', session.updated_at || session.created_at || '');
      const button = node('button', '加载会话', 'secondary');
      button.type = 'button'; button.disabled = disabled || !id;
      button.addEventListener('click', () => send('loadSession', { id }));
      element.append(button);
      return element;
    }));
    const status = state.status || {};
    const environment = document.createDocumentFragment();
    const fields = [
      ['模型服务', status.provider], ['模型', status.model], ['环境密钥', status.key_configured ? '已配置' : '未配置'],
      ['工具数量', status.tools_count], ['技能数量', status.skills_count], ['项目目录', status.project_root],
      ['运行目录', status.data_dir], ['导入目录', status.imports_dir]
    ];
    fields.forEach(([label, value]) => environment.append(node('dt', label), node('dd', value === undefined || value === '' ? '—' : value)));
    $('environment').replaceChildren(environment);
    $('memories').replaceChildren(...state.memories.map((memory) => card(memory.title || memory.id || '记忆', memory.content || memory.text || string(memory))));
  }

  $('refresh').addEventListener('click', () => send('refresh'));
  $('new-session').addEventListener('click', () => send('newSession'));
  $('cancel').addEventListener('click', () => send('cancel'));
  $('task-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if (!state.running && !state.loading && state.trusted && $('task').value.trim()) {
      send('run', { task: $('task').value, automatic: $('automatic-tools').checked });
      $('task').value = '';
      remember();
    }
  });
  $('task').addEventListener('input', remember);
  $('task').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); $('task-form').requestSubmit(); }
  });
  $('tool-filter').addEventListener('input', renderTools);
  $('select-all').addEventListener('click', () => {
    const query = $('tool-filter').value.toLocaleLowerCase();
    send('selectTools', { names: [...new Set([...state.selectedTools, ...state.tools.filter((tool) => `${tool.name} ${tool.description}`.toLocaleLowerCase().includes(query)).map((tool) => tool.name)])] });
  });
  $('select-none').addEventListener('click', () => send('selectTools', { names: [] }));
  $('call-form').addEventListener('submit', (event) => {
    event.preventDefault(); send('call', { name: $('call-name').value, arguments: $('call-arguments').value });
  });
  $('skills-form').addEventListener('submit', (event) => {
    event.preventDefault(); remember(); send('searchSkills', { query: $('skills-query').value });
  });
  $('open-file-form').addEventListener('submit', (event) => {
    event.preventDefault(); send('openFile', { path: $('file-path').value });
  });
  document.querySelectorAll('[data-setup]').forEach((button) => button.addEventListener('click', () => send('setup', { action: button.dataset.setup })));
  document.querySelectorAll('[data-memory]').forEach((button) => button.addEventListener('click', () => send('memory', { action: button.dataset.memory })));
  window.addEventListener('message', (event) => {
    const message = event.data;
    if (message.type === 'state') { state = message.state; render(); }
    if (message.type === 'logs') renderLogs(message.entries);
    if (message.type === 'tab') switchTab(message.tab);
  });
  $('task').value = typeof persisted.draft === 'string' ? persisted.draft.slice(0, 100000) : '';
  $('skills-query').value = typeof persisted.query === 'string' ? persisted.query.slice(0, 1000) : '';
  switchTab(tab);
  send('ready');
})();
