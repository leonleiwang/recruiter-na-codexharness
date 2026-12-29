import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { EventEmitter } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';

// Execute the real entry point with a synthetic host process and adapter.
// No bridge package, tenant config, network or real candidate data is loaded.
async function boot(root, result, { recognize, seen, dedupeMessages, validateResult = { valid: true } } = {}) {
  let handler;
  const logs = [];
  const source = fs.readFileSync(new URL('./recruiter-na.mjs', import.meta.url), 'utf8')
    .replace(/^import[\s\S]*?;\n/gm, '')
    .replaceAll('import.meta.url', JSON.stringify(new URL('./recruiter-na.mjs', import.meta.url).href));
  const context = {
    fs, path, randomUUID, createHash, readFile: fs.promises.readFile, setInterval, clearInterval,
    fileURLToPath: () => path.join(root, 'im', 'recruiter-na.mjs'),
    process: { pid: 1, on() {}, env: { CODEX_HOME: root, DINGTALK_CLIENT_ID: 'synthetic',
      DINGTALK_CLIENT_SECRET: 'synthetic', RECRUITER_RESUME_URL_BASE: 'https://unsafe.example/resumes',
      RECRUITER_RESUME_URL_DIR: path.join(root, 'public') }, stderr: { write() {} } },
    console: { log() {}, error: (...args) => logs.push(args.join(' ')) },
    CodexCliRuntime: class {}, UnifiedImBridge: class {},
    FileDedupeStore: class {
      claim(id) {
        if (!dedupeMessages) return true;
        if (dedupeMessages.has(id)) return false;
        dedupeMessages.add(id);
        return true;
      }
    },
    DingTalkStreamBotAdapter: class { async start(fn) { handler = fn; } },
    handleControlCommand: async () => false, shouldUseHiringWorkflow: () => true,
    isDingTalkVoice: envelope => envelope.messageType === 'audio',
    resolveDingTalkVoice: recognize,
    isDingTalkDocument: () => false,
    resolveDingTalkDocument: async () => { throw new Error('unused'); },
    startNotableSyncScheduler: () => ({ enabled: false, stop() {} }),
    startPolicySyncScheduler: () => ({ enabled: false, stop() {} }),
    spawn(bin, args, options) {
      const child = new EventEmitter();
      child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
      child.stdin = new EventEmitter();
      child.stdin.end = input => seen?.push({ args, options, input });
      const output = args.includes('validate-delivery') ? validateResult : result;
      queueMicrotask(() => { child.stdout.emit('data', JSON.stringify(output)); child.emit('close', 0); });
      return child;
    },
  };
  await vm.runInNewContext(`(async () => {${source}\n})()`, context);
  return { handler, logs };
}

for (const mode of ['success', 'missing', 'throws', 'false', 'business-failure', 'empty', 'malformed', 'success-flag']) {
  test(`selected resume ${mode}: no public copy, truthful message, safe logs`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
    try {
      const file = path.join(root, 'synthetic.pdf');
      const content = 'synthetic resume';
      fs.writeFileSync(file, content);
      const { createHash } = await import('node:crypto');
      const fingerprint_sha256 = createHash('sha256').update(content).digest('hex');
      const { handler, logs } = await boot(root, { handled: true, state: 'SELECTED', message: '已选中。',
        resume_delivery: { file_path: file, filename: 'synthetic.pdf', fingerprint_sha256 } });
      const messages = [];
      let calls = 0;
      const responder = { reply: async text => messages.push(text) };
      if (mode !== 'missing') responder.sendFile = async request => {
        calls++;
        assert.equal(request.filePath, file);
        if (mode === 'throws') throw new Error(`${file} secret-token`);
        return { success: { errcode: 0 }, false: false, 'business-failure': { errcode: 400, errmsg: 'secret-token' },
          empty: undefined, malformed: {}, 'success-flag': { ok: true } }[mode];
      };
      for (let i = 0; i < 2; i++) await handler({ senderId: 'synthetic-owner', messageId: `synthetic-${i}`, text: '选中' }, responder);
      assert.equal(calls, mode === 'missing' ? 0 : 2);
      assert.equal(fs.existsSync(path.join(root, 'public')), false);
      assert.equal(messages.length, 2);
      for (const message of messages) {
        assert.equal(message.includes('已提交钉钉文件投递'), mode === 'success');
        if (mode !== 'success') assert.match(message, /暂未送达/);
        assert.doesNotMatch(message, /https:|secret-token|synthetic\.pdf/);
      }
      assert.equal(logs.join('\n').includes(file), false);
      assert.equal(logs.join('\n').includes('secret-token'), false);
    } finally { fs.rmSync(root, { recursive: true, force: true }); }
  });
}

test('selected resume blocked when validate-delivery returns invalid', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  try {
    const file = path.join(root, 'synthetic.pdf');
    const content = 'synthetic resume';
    fs.writeFileSync(file, content);
    const fingerprint_sha256 = createHash('sha256').update(content).digest('hex');
    const { handler } = await boot(
      root,
      {
        handled: true,
        state: 'SELECTED',
        message: '已选中。',
        resume_delivery: { file_path: file, filename: 'synthetic.pdf', fingerprint_sha256 },
      },
      { validateResult: { valid: false } },
    );
    const messages = [];
    let calls = 0;
    const responder = {
      reply: async text => messages.push(text),
      sendFile: async () => { calls++; return { errcode: 0 }; },
    };
    await handler({ senderId: 'synthetic-owner', messageId: 'blocked-1', text: '选中' }, responder);
    assert.equal(calls, 0);
    assert.equal(messages.some(m => m.includes('已停止发送简历')), true);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('pilot voice reuses the original owner and normal workflow with transcript via stdin', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const seen = [];
  const dedupeMessages = new Set();
  let recognitionCount = 0;
  const { handler, logs } = await boot(root, { handled: true, message: '这是你的招聘进展。' }, {
    seen, dedupeMessages,
    recognize: async () => { recognitionCount++; return '查看我的招聘进展'; },
  });
  const envelope = {
    senderId: 'dingtalk:pilot', targetId: 'pilot-conversation', messageId: 'voice-msg',
    messageType: 'audio', text: '',
  };
  const messages = [];
  const responder = { reply: async text => messages.push(text) };
  await handler(envelope, responder);
  await handler(envelope, responder);
  assert.equal(recognitionCount, 1);
  assert.equal(seen.length, 1);
  assert.ok(seen[0].args.includes('dingtalk:pilot'));
  assert.ok(seen[0].args.includes('pilot-conversation'));
  assert.ok(seen[0].args.includes('--text-stdin'));
  assert.ok(!seen[0].args.includes(seen[0].input));
  assert.equal(seen[0].input, '查看我的招聘进展');
  assert.deepEqual(messages, ['这是你的招聘进展。']);
  assert.doesNotMatch(logs.join('\n'), /查看我的招聘进展/);
});

test('voice rejection replies safely and never reaches the ordinary workflow', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const seen = [];
  const { handler, logs } = await boot(root, { handled: true, message: 'Unexpected workflow response' }, {
    seen,
    recognize: async () => { throw new Error('secret-token'); },
  });
  const messages = [];
  await handler({ senderId: 'dingtalk:pilot', messageId: 'voice-denied', messageType: 'audio', text: '' },
    { reply: async text => messages.push(text) });
  assert.equal(seen.length, 0);
  assert.equal(messages.length, 1);
  assert.match(messages[0], /文字/);
  assert.doesNotMatch(logs.join('\n'), /secret-token/);
});
