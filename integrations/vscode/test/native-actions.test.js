'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { confirmOperation, workspaceFile, isWithin } = require('../src/native-actions');

const operation = { tool: 'write_file', arguments: { path: 'task.txt', content: '<script>hello</script>' }, artifact_sha256: 'abc123' };

test('approval requires native modal and displays exact tool, arguments, and artifact', async () => {
  let called = 0;
  const vscode = { workspace: { isTrusted: true }, window: {
    showWarningMessage: async (message, options, ...items) => {
      called++;
      assert.equal(options.modal, true);
      assert.deepEqual(items, ['允许本次', '拒绝']);
      assert.match(options.detail, /write_file/);
      assert.match(options.detail, /<script>hello<\/script>/);
      assert.match(options.detail, /abc123/);
      return '允许本次';
    }
  } };
  assert.equal(await confirmOperation(vscode, operation), true);
  assert.equal(called, 1);
});

for (const choice of ['拒绝', undefined, '允许']) {
  test(`non-approval choice ${String(choice)} denies operation`, async () => {
    const vscode = { workspace: { isTrusted: true }, window: { showWarningMessage: async () => choice } };
    assert.equal(await confirmOperation(vscode, operation), false);
  });
}

test('untrusted workspace and malformed operations cannot trigger approval', async () => {
  const vscode = { workspace: { isTrusted: false }, window: { showWarningMessage: () => { throw new Error('must not be called'); } } };
  assert.equal(await confirmOperation(vscode, operation), false);
  vscode.workspace.isTrusted = true;
  assert.equal(await confirmOperation(vscode, { tool: '', arguments: [] }), false);
});

test('trust is rechecked after native confirmation', async () => {
  const vscode = { workspace: { isTrusted: true }, window: { showWarningMessage: async () => {
    vscode.workspace.isTrusted = false;
    return '允许本次';
  } } };
  assert.equal(await confirmOperation(vscode, operation), false);
});

test('oversized operation is denied instead of approving truncated content', async () => {
  let called = 0;
  const vscode = { workspace: { isTrusted: true }, window: {
    showErrorMessage: async () => { called++; },
    showWarningMessage: () => { throw new Error('must not be called'); }
  } };
  assert.equal(await confirmOperation(vscode, { ...operation, arguments: { text: 'x'.repeat(33000) } }), false);
  assert.equal(called, 1);
});

test('workspace containment uses path segments rather than string prefixes', () => {
  const root = path.resolve('project');
  assert.equal(isWithin(root, path.join(root, 'file.txt')), true);
  assert.equal(isWithin(root, root), true);
  assert.equal(isWithin(root, `${root}-other`), false);
  assert.equal(isWithin(root, path.dirname(root)), false);
});

test('workspace file resolver rejects traversal, sibling prefixes, directories and link escapes', async (t) => {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'agent-vscode-'));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const root = path.join(temp, 'project');
  const outside = path.join(temp, 'project-other');
  await fs.mkdir(root);
  await fs.mkdir(outside);
  await fs.writeFile(path.join(root, 'safe.txt'), 'ok');
  await fs.writeFile(path.join(outside, 'secret.txt'), 'outside');
  assert.equal(await workspaceFile('safe.txt', [root], root), await fs.realpath(path.join(root, 'safe.txt')));
  await assert.rejects(workspaceFile('../project-other/secret.txt', [root], root), /工作区/);
  await assert.rejects(workspaceFile(path.join(outside, 'secret.txt'), [root], root), /工作区/);
  await assert.rejects(workspaceFile(root, [root], root), /不是文件/);
  await assert.rejects(workspaceFile('safe.txt', [], root), /工作区/);
  await fs.symlink(outside, path.join(root, 'escape'), process.platform === 'win32' ? 'junction' : 'dir');
  await assert.rejects(workspaceFile('escape/secret.txt', [root], root), /工作区/);
});
