'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { once } = require('node:events');
const { ProtocolClient } = require('../src/protocol-client');

const fixture = path.join(__dirname, 'fixtures', 'bridge.cjs');
function clientFor(t, options = {}) {
  const client = new ProtocolClient(process.execPath, [fixture], { cwd: __dirname, ...options });
  t.after(() => client.dispose());
  return client;
}

test('correlates concurrent replies without corrupting large serialized writes', async (t) => {
  const client = clientFor(t);
  const requests = Array.from({ length: 20 }, (_, index) => client.request('defer', { index, delay: 20 - index, content: '中'.repeat(4000) }));
  const results = await Promise.all(requests);
  results.forEach((result, index) => {
    assert.equal(result.index, index);
    assert.equal(result.content, '中'.repeat(4000));
  });
  assert.equal(client.pending.size, 0);
});

test('decodes UTF-8 split inside a character and accepts CRLF', async (t) => {
  const client = clientFor(t);
  assert.deepEqual(await client.request('split'), { text: '中文测试' });
});

test('routes log events and stderr without confusing them with responses', async (t) => {
  const client = clientFor(t);
  const log = once(client, 'event');
  const stderr = once(client, 'stderr');
  assert.deepEqual(await client.request('log'), { ok: true });
  assert.equal((await log)[0].data.text, '步骤一');
  assert.match((await stderr)[0], /stderr 诊断/);
});

test('rejects remote errors and keeps connection available', async (t) => {
  const client = clientFor(t);
  await assert.rejects(client.request('error'), /拒绝请求/);
  assert.deepEqual(await client.request('echo', { ok: true }), { ok: true });
});

test('sends cooperative cancel while run is pending', async (t) => {
  const client = clientFor(t);
  const event = once(client, 'event');
  const run = client.request('run', { task: 'test' }, { timeoutMs: 0 });
  await event;
  assert.deepEqual(await client.cancel(), { status: 'cancelling' });
  assert.equal((await run).status, 'cancelled');
});

test('can answer approval before the original operation returns', async (t) => {
  const client = clientFor(t);
  const event = once(client, 'event');
  const operation = client.request('needsApproval');
  const [approval] = await event;
  assert.equal(approval.event, 'approval');
  assert.deepEqual(await client.request('approval', { approval_id: approval.data.approval_id, allowed: false }), { status: 'received' });
  assert.deepEqual(await operation, { allowed: false });
});

test('rejects every pending request on child exit', async (t) => {
  const client = clientFor(t);
  const pending = client.request('never');
  const exit = client.request('exit');
  const results = await Promise.allSettled([pending, exit]);
  assert.ok(results.every((result) => result.status === 'rejected'));
  assert.equal(client.closed, true);
  assert.equal(client.pending.size, 0);
  await assert.rejects(client.request('echo'), /已关闭/);
});

for (const [method, message] of [['malformed', /无效的 JSON/], ['oversized', /长度限制/], ['partial', /未结束/]]) {
  test(`rejects ${method} protocol output`, async (t) => {
    const client = clientFor(t, { maxLineBytes: 1024 });
    await assert.rejects(client.request(method), message);
    assert.equal(client.closed, true);
    assert.equal(client.pending.size, 0);
  });
}

test('timeout and local AbortSignal release pending entries', async (t) => {
  const client = clientFor(t);
  await assert.rejects(client.request('never', {}, { timeoutMs: 50 }), /超时/);
  const abort = new AbortController();
  const pending = client.request('never', {}, { signal: abort.signal });
  abort.abort();
  await assert.rejects(pending, /中止/);
  assert.equal(client.pending.size, 0);
  assert.deepEqual(await client.request('echo', { ok: true }), { ok: true });
});

test('enforces request size and pending limits before sending', async (t) => {
  const client = clientFor(t, { maxRequestBytes: 128, maxPending: 1 });
  await assert.rejects(client.request('echo', { text: 'x'.repeat(200) }), /长度限制/);
  const pending = client.request('never');
  await assert.rejects(client.request('echo'), /过多/);
  client.dispose();
  await assert.rejects(pending, /已停止/);
});

test('spawn failures reject requests and close the client', async (t) => {
  const client = new ProtocolClient(path.join(__dirname, 'does-not-exist'), [], { cwd: __dirname });
  t.after(() => client.dispose());
  await assert.rejects(client.request('echo'), /ENOENT/);
  assert.equal(client.closed, true);
});
