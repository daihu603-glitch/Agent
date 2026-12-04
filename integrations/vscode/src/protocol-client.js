'use strict';

const { spawn } = require('node:child_process');
const { EventEmitter } = require('node:events');

const DEFAULT_LINE_LIMIT = 4 * 1024 * 1024;
const DEFAULT_REQUEST_LIMIT = 2 * 1024 * 1024;

/** Newline-delimited JSON transport; independent of the VSCode host. */
class ProtocolClient extends EventEmitter {
  constructor(command, args, options = {}) {
    super();
    this.pending = new Map();
    this.nextId = 1;
    this.closed = false;
    this.lineParts = [];
    this.lineBytes = 0;
    this.maxLineBytes = options.maxLineBytes ?? DEFAULT_LINE_LIMIT;
    this.maxRequestBytes = options.maxRequestBytes ?? DEFAULT_REQUEST_LIMIT;
    this.maxPending = options.maxPending ?? 128;
    this.timeoutMs = options.timeoutMs ?? 30000;
    this.writeQueue = Promise.resolve();
    this.child = spawn(command, args, {
      cwd: options.cwd,
      env: { ...process.env, ...options.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
      shell: false,
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe']
    });
    this.child.stdout.setEncoding('utf8');
    this.child.stderr.setEncoding('utf8');
    this.child.stdout.on('data', (chunk) => this.consume(chunk));
    this.child.stderr.on('data', (chunk) => this.emit('stderr', chunk));
    this.child.stdout.on('error', (error) => this.fail(error));
    this.child.stdin.on('error', (error) => this.fail(error));
    this.child.on('error', (error) => this.fail(error));
    this.child.on('exit', (code, signal) => {
      this.fail(new Error(this.lineBytes ? '后端输出了未结束的协议行' : `后端已退出（${signal || code || 0}）`));
    });
    this.child.stdout.on('end', () => {
      this.fail(new Error(this.lineBytes ? '后端输出了未结束的协议行' : '后端输出流已关闭'));
    });
  }

  request(method, params = {}, options = {}) {
    if (this.closed) return Promise.reject(new Error('后端连接已关闭'));
    if (typeof method !== 'string' || !method) return Promise.reject(new Error('无效的方法名'));
    if (this.pending.size >= this.maxPending) return Promise.reject(new Error('待处理请求过多'));
    if (options.signal?.aborted) return Promise.reject(new Error('请求已中止'));
    const id = String(this.nextId++);
    let line;
    try {
      line = `${JSON.stringify({ id, method, params })}\n`;
      if (Buffer.byteLength(line, 'utf8') > this.maxRequestBytes) {
        throw new Error('请求超过协议长度限制');
      }
    } catch (error) {
      return Promise.reject(error);
    }
    const promise = new Promise((resolve, reject) => {
      const entry = { resolve, reject, timer: undefined, cleanup: undefined };
      const timeout = options.timeoutMs ?? this.timeoutMs;
      if (timeout > 0) {
        entry.timer = setTimeout(() => this.rejectRequest(id, new Error(`请求超时：${method}`)), timeout);
        entry.timer.unref?.();
      }
      if (options.signal) {
        const onAbort = () => this.rejectRequest(id, new Error('请求已中止'));
        options.signal.addEventListener('abort', onAbort, { once: true });
        entry.cleanup = () => options.signal.removeEventListener('abort', onAbort);
      }
      this.pending.set(id, entry);
    });
    // Serialize complete writes, not complete responses: approval/cancel can overtake a running task.
    this.writeQueue = this.writeQueue.then(() => {
      if (this.closed || !this.pending.has(id)) return;
      return new Promise((resolve, reject) => {
        this.child.stdin.write(line, 'utf8', (error) => error ? reject(error) : resolve());
      });
    }).catch((error) => this.fail(error));
    return promise;
  }

  cancel() {
    return this.request('cancel', {});
  }

  consume(chunk) {
    if (this.closed) return;
    let start = 0;
    while (start < chunk.length) {
      const newline = chunk.indexOf('\n', start);
      const end = newline === -1 ? chunk.length : newline;
      const part = chunk.slice(start, end);
      this.lineBytes += Buffer.byteLength(part, 'utf8');
      if (this.lineBytes > this.maxLineBytes) {
        this.fail(new Error('后端输出超过协议行长度限制'));
        return;
      }
      this.lineParts.push(part);
      if (newline === -1) return;
      const line = this.lineParts.join('').replace(/\r$/, '');
      this.lineParts = [];
      this.lineBytes = 0;
      if (line.trim()) this.dispatch(line);
      if (this.closed) return;
      start = newline + 1;
    }
  }

  dispatch(line) {
    let message;
    try {
      message = JSON.parse(line);
      if (!message || typeof message !== 'object' || Array.isArray(message)) {
        throw new Error('Invalid protocol object');
      }
      if (typeof message.event === 'string' && !Object.hasOwn(message, 'id')) {
        this.emit('event', message);
        return;
      }
      const hasResult = Object.hasOwn(message, 'result');
      const hasError = Object.hasOwn(message, 'error');
      if (!['string', 'number'].includes(typeof message.id) || hasResult === hasError) {
        throw new Error('Invalid protocol response');
      }
      if (hasError && (!message.error || typeof message.error.message !== 'string')) {
        throw new Error('Invalid protocol error');
      }
    } catch {
      this.fail(new Error('后端输出无效的 JSON 协议行'));
      return;
    }
    const id = String(message.id);
    const entry = this.takeRequest(id);
    if (!entry) return; // A timed-out response must not resolve a newer request.
    if (message.error) entry.reject(new Error(message.error.message));
    else entry.resolve(message.result);
  }

  takeRequest(id) {
    const entry = this.pending.get(id);
    if (!entry) return undefined;
    this.pending.delete(id);
    clearTimeout(entry.timer);
    entry.cleanup?.();
    return entry;
  }

  rejectRequest(id, error) {
    this.takeRequest(id)?.reject(error);
  }

  fail(error) {
    if (this.closed) return;
    this.closed = true;
    this.lineParts = [];
    this.lineBytes = 0;
    for (const id of this.pending.keys()) this.rejectRequest(id, error);
    this.stopChild();
    this.emit('closed', error);
  }

  stopChild() {
    if (this.child.exitCode !== null || this.child.signalCode !== null) return;
    this.child.kill();
    const timer = setTimeout(() => {
      if (this.child.exitCode === null && this.child.signalCode === null) this.child.kill('SIGKILL');
    }, 1500);
    timer.unref?.();
    this.child.once('exit', () => clearTimeout(timer));
  }

  dispose() {
    this.fail(new Error('后端连接已停止'));
  }
}

module.exports = { ProtocolClient };
