'use strict';

const readline = require('node:readline');
const lines = readline.createInterface({ input: process.stdin });
let running;
let approvedRun;
const reply = (id, result) => process.stdout.write(`${JSON.stringify({ id, result })}\n`);
lines.on('line', (line) => {
  const { id, method, params } = JSON.parse(line);
  if (method === 'echo') reply(id, params);
  else if (method === 'defer') setTimeout(() => reply(id, params), params.delay || 10);
  else if (method === 'error') process.stdout.write(`${JSON.stringify({ id, error: { message: '拒绝请求' } })}\n`);
  else if (method === 'log') {
    process.stderr.write('stderr 诊断\n');
    process.stdout.write(`${JSON.stringify({ event: 'log', request_id: id, data: { text: '步骤一' } })}\n`);
    reply(id, { ok: true });
  } else if (method === 'split') {
    const bytes = Buffer.from(`${JSON.stringify({ id, result: { text: '中文测试' } })}\r\n`);
    const position = bytes.indexOf(Buffer.from('中文')) + 1;
    process.stdout.write(bytes.subarray(0, position));
    setTimeout(() => process.stdout.write(bytes.subarray(position)), 10);
  } else if (method === 'run') {
    running = id;
    process.stdout.write(`${JSON.stringify({ event: 'state', request_id: id, data: { status: 'running' } })}\n`);
  } else if (method === 'cancel') {
    reply(id, { status: 'cancelling' });
    if (running) { reply(running, { text: '', status: 'cancelled', session_id: 's1' }); running = undefined; }
  } else if (method === 'needsApproval') {
    approvedRun = id;
    process.stdout.write(`${JSON.stringify({ event: 'approval', request_id: id, data: { approval_id: 'a1', operation: { tool: 'write', arguments: { path: 'a' }, artifact_sha256: 'abc' } } })}\n`);
  } else if (method === 'approval') {
    reply(id, { status: 'received' });
    reply(approvedRun, { allowed: params.allowed });
  } else if (method === 'exit') process.exit(7);
  else if (method === 'malformed') process.stdout.write('{not json}\n');
  else if (method === 'oversized') process.stdout.write('x'.repeat(2048));
  else if (method === 'partial') { process.stdout.write('{"id":', () => process.exit(0)); }
  else if (method === 'never') { /* Leave the request pending until cancellation or disposal. */ }
});
