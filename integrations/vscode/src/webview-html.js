'use strict';

const { randomBytes } = require('node:crypto');

function webviewHtml(vscode, context, webview) {
  const nonce = randomBytes(24).toString('hex');
  const escape = (value) => String(value).replace(/[&<>"']/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]));
  const asset = (name) => escape(webview.asWebviewUri(vscode.Uri.joinPath(context.extensionUri, 'media', name)));
  return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src ${escape(webview.cspSource)}; img-src ${escape(webview.cspSource)}; base-uri 'none'; form-action 'none';">
  <link rel="stylesheet" href="${asset('sidebar.css')}">
  <title>Agent 工作台</title>
</head>
<body>
  <header class="header">
    <div class="brand"><span class="brand-mark" aria-hidden="true">A</span><div><h1>Agent 工作台</h1><p class="muted">你的项目，随时协作</p></div></div>
    <button id="refresh" class="secondary compact" type="button">连接 / 刷新</button>
  </header>
  <p id="connection" class="connection" role="status" aria-live="polite">尚未连接</p>
  <p id="trust" class="notice" hidden>此工作区尚未受信任。请使用 VSCode 的工作区信任功能启用任务执行。</p>
  <p id="error" class="error" role="alert" hidden></p>
  <nav class="tabs" role="tablist" aria-label="工作台导航">
    <button id="tab-chat" role="tab" aria-selected="true" aria-controls="panel-chat" tabindex="0" data-tab="chat">对话</button>
    <button id="tab-tools" role="tab" aria-selected="false" aria-controls="panel-tools" tabindex="-1" data-tab="tools">工具</button>
    <button id="tab-skills" role="tab" aria-selected="false" aria-controls="panel-skills" tabindex="-1" data-tab="skills">技能</button>
    <button id="tab-sessions" role="tab" aria-selected="false" aria-controls="panel-sessions" tabindex="-1" data-tab="sessions">会话</button>
    <button id="tab-environment" role="tab" aria-selected="false" aria-controls="panel-environment" tabindex="-1" data-tab="environment">环境</button>
  </nav>
  <main>
    <section id="panel-chat" class="panel" role="tabpanel" aria-labelledby="tab-chat">
      <div class="section-heading"><h2>一起完成下一件事</h2><button id="new-session" class="secondary compact" type="button">新会话</button></div>
      <p id="session-label" class="muted small">新会话</p>
      <div id="messages" class="messages" role="log" aria-label="对话记录" aria-live="polite"></div>
      <form id="task-form" class="composer">
        <label for="task">任务描述</label>
        <textarea id="task" rows="5" maxlength="100000" placeholder="描述你要完成的任务…" required></textarea>
        <label><input id="automatic-tools" type="checkbox" checked>自动选择已安装能力（敏感操作逐次确认）</label><p id="tool-summary" class="muted small">手动白名单可在“工具”页设置。</p>
        <div class="actions"><button id="run" type="submit">发送任务</button><button id="cancel" class="secondary" type="button" disabled>取消任务</button><span class="muted small">Ctrl / ⌘ + Enter 发送</span></div>
      </form>
      <details id="result-card" class="card" hidden><summary>任务结果与用量</summary><pre id="result" tabindex="0"></pre></details>
      <details class="card" open><summary>执行步骤</summary><ol id="logs" class="logs" role="log" aria-live="polite"><li class="muted">尚无执行记录</li></ol></details>
      <form id="open-file-form" class="card">
        <label for="file-path">打开项目文件</label>
        <div class="input-action"><input id="file-path" type="text" maxlength="4096" placeholder="项目内相对路径或绝对路径" required><button class="secondary" type="submit">打开</button></div>
      </form>
    </section>
    <section id="panel-tools" class="panel" role="tabpanel" aria-labelledby="tab-tools" hidden>
      <h2>工具白名单</h2><p class="muted">任务仅能使用已勾选的工具。需要确认的操作会弹出 VSCode 原生窗口。</p>
      <label for="tool-filter">筛选工具</label><input id="tool-filter" type="search" placeholder="搜索名称或说明">
      <div class="actions spacing"><button id="select-all" class="secondary compact" type="button">选择筛选结果</button><button id="select-none" class="secondary compact" type="button">清空选择</button></div>
      <div id="tools" class="cards"></div>
      <form id="call-form" class="card">
        <h3>单独调用工具</h3><label for="call-name">已选工具</label><select id="call-name"><option value="">请先选择工具</option></select>
        <label for="call-arguments">参数（JSON 对象）</label><textarea id="call-arguments" rows="6" maxlength="100000" spellcheck="false">{}</textarea>
        <button id="call" type="submit">调用工具</button>
      </form>
      <pre id="call-result" class="card" tabindex="0" hidden></pre>
    </section>
    <section id="panel-skills" class="panel" role="tabpanel" aria-labelledby="tab-skills" hidden>
      <h2>发现技能</h2><p class="muted">从核心已配置的技能中检索。</p>
      <form id="skills-form" class="input-action"><label class="sr-only" for="skills-query">技能搜索</label><input id="skills-query" type="search" maxlength="1000" placeholder="输入技能或任务关键词"><button id="skills-search" type="submit">搜索</button></form>
      <p id="skills-warnings" class="notice" hidden></p><div id="skills" class="cards spacing"></div>
    </section>
    <section id="panel-sessions" class="panel" role="tabpanel" aria-labelledby="tab-sessions" hidden>
      <h2>继续之前的工作</h2><p class="muted">选择会话以查看历史并继续对话。</p><div id="sessions" class="cards"></div>
    </section>
    <section id="panel-environment" class="panel" role="tabpanel" aria-labelledby="tab-environment" hidden>
      <h2>环境与连接</h2><button class="secondary" type="button" data-setup="selfCheck">连接自检（不调用模型）</button><dl id="environment" class="environment card"></dl>
      <div class="setup-grid">
        <button class="secondary" type="button" data-setup="core">选择核心目录</button><button class="secondary" type="button" data-setup="python">设置 Python</button>
        <button class="secondary" type="button" data-setup="project">选择项目</button><button class="secondary" type="button" data-setup="imports">打开导入目录</button>
        <button class="secondary" type="button" data-setup="restart">重启后端</button><button class="secondary" type="button" data-setup="memory">管理记忆</button>
      </div>
      <p class="notice">模型密钥仅从 VSCode 启动环境继承。修改环境变量后，请重新启动 VSCode。</p>
      <div class="section-heading"><h3>项目记忆</h3><div class="actions"><button class="secondary compact" type="button" data-memory="list">已保存</button><button class="secondary compact" type="button" data-memory="pending">待审核</button></div></div>
      <div id="memories" class="cards"></div>
    </section>
  </main>
  <footer>本机运行 · 每次敏感操作独立确认</footer>
  <script nonce="${nonce}" src="${asset('sidebar.js')}"></script>
</body>
</html>`;
}

module.exports = { webviewHtml };
