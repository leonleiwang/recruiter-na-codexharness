import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { EventEmitter } from 'node:events';
import { randomUUID } from 'node:crypto';
import { deliverWorkflowReply, presentationDiagnostic, startWorkflowProgress, WORKFLOW_ERROR } from './presentation.mjs';

// Execute the real entry point with a synthetic host process and adapter.
// No bridge package, tenant config, network or real candidate data is loaded.
async function boot(root, result) {
  let handler;
  const logs = [];
  const record = (...args) => logs.push(args.join(' '));
  const logger = { log: record, error: record };
  const source = fs.readFileSync(new URL('./recruiter-na.mjs', import.meta.url), 'utf8')
    .replace(/^import[\s\S]*?;\n/gm, '')
    .replaceAll('import.meta.url', JSON.stringify(new URL('./recruiter-na.mjs', import.meta.url).href));
  const context = {
    fs, path, randomUUID, setInterval, clearInterval,
    deliverWorkflowReply: (...args) => deliverWorkflowReply(...args, logger),
    startWorkflowProgress: progress => startWorkflowProgress(progress, logger),
    presentationDiagnostic, WORKFLOW_ERROR,
    fileURLToPath: () => path.join(root, 'im', 'recruiter-na.mjs'),
    process: { pid: 1, on() {}, env: { CODEX_HOME: root, DINGTALK_CLIENT_ID: 'synthetic',
      DINGTALK_CLIENT_SECRET: 'synthetic', RECRUITER_RESUME_URL_BASE: 'https://unsafe.example/resumes',
      RECRUITER_RESUME_URL_DIR: path.join(root, 'public') }, stderr: { write() {} } },
    console: logger,
    CodexCliRuntime: class {}, UnifiedImBridge: class {},
    FileDedupeStore: class { claim() { return true; } },
    DingTalkStreamBotAdapter: class { async start(fn) { handler = fn; } },
    handleControlCommand: async () => false, shouldUseHiringWorkflow: () => true,
    spawn() {
      const child = new EventEmitter();
      child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
      queueMicrotask(() => { child.stdout.emit('data', JSON.stringify(result)); child.emit('close', 0); });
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
      fs.writeFileSync(file, 'synthetic resume');
      const { handler, logs } = await boot(root, { handled: true, state: 'SELECTED', message: '已选中。',
        resume_delivery: { file_path: file, filename: 'synthetic.pdf' } });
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
        if (mode !== 'success') assert.match(message, /投递暂未得到确认/);
        assert.doesNotMatch(message, /https:|secret-token|synthetic\.pdf/);
      }
      assert.equal(logs.join('\n').includes(file), false);
      assert.equal(logs.join('\n').includes('secret-token'), false);
    } finally { fs.rmSync(root, { recursive: true, force: true }); }
  });
}

test('malformed presentation content is replaced with a safe reply and never serialized', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { handler, logs } = await boot(root, {
    handled: true,
    message: { candidate_id: 'synthetic-private-reference' },
    follow_up_message: { internal_rule: 'synthetic-rule' },
    presentation: { kind: 'synthetic-token', version: 'synthetic-version' },
  });
  const messages = [];
  await handler({ senderId: 'synthetic-owner', messageId: 'malformed', text: '进展' }, {
    reply: async text => messages.push(text),
  });
  assert.deepEqual(messages, ['处理招聘需求时出现问题，请稍后重试。']);
  assert.doesNotMatch(logs.join('\n'), /synthetic-private-reference|synthetic-rule|synthetic-token|synthetic-version/);
});

for (const mode of ['card-finish', 'card-declines', 'card-finish-throws', 'card-start-throws']) {
  test(`${mode}: send the final text once and preserve the follow-up`, async t => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    const { handler } = await boot(root, { handled: true, message: '需求已更新。', follow_up_message: '请补充到岗日期。' });
    const sent = [];
    const progress = {
      active: false,
      async start() {
        if (mode === 'card-start-throws') throw new Error('card unavailable');
        this.active = true;
        return true;
      },
      async finish(text) {
        if (mode === 'card-finish-throws') throw new Error('card unavailable');
        if (mode === 'card-declines') return false;
        sent.push({ channel: 'card', text });
        return true;
      },
    };
    await handler({ senderId: 'synthetic-owner', messageId: mode, text: '有进展吗' }, {
      progress, reply: async text => sent.push({ channel: 'session', text }),
    });
    assert.deepEqual(sent, [
      { channel: mode === 'card-finish' ? 'card' : 'session', text: '需求已更新。' },
      { channel: 'session', text: '请补充到岗日期。' },
    ]);
  });
}

test('a failed follow-up leaves the finalized card intact', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { handler, logs } = await boot(root, { handled: true, message: '需求已更新。', follow_up_message: '请补充日期。' });
  const sent = [];
  await handler({ senderId: 'synthetic-owner', messageId: 'follow-up', text: '有进展吗' }, {
    progress: {
      active: true, start: async () => true,
      finish: async text => { sent.push(text); return true; },
      fail: async text => { sent.push(text); },
    },
    reply: async () => { throw new Error('private-webhook-token'); },
  });
  assert.deepEqual(sent, ['需求已更新。']);
  assert.doesNotMatch(logs.join('\n'), /private-webhook-token/);
});

test('valid presentation metadata is logged without adding content to the reply', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { handler, logs } = await boot(root, {
    handled: true, message: '需求已更新。',
    presentation: { kind: 'recruitment_progress', version: '1.0.0', evidence: 'synthetic-private-note' },
  });
  const messages = [];
  await handler({ senderId: 'synthetic-owner', messageId: 'tagged', text: '进展' }, {
    reply: async text => messages.push(text),
  });
  assert.deepEqual(messages, ['需求已更新。']);
  assert.match(logs.join('\n'), /presentation_kind=recruitment_progress presentation_version=1\.0\.0/);
  assert.doesNotMatch(logs.join('\n'), /synthetic-private-note/);
});

for (const mode of ['card', 'session', 'invalid-plain-text']) {
  test(`uses the appropriate final text for ${mode} with the same submission notice`, async t => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    const file = path.join(root, 'synthetic.pdf');
    const { handler } = await boot(root, {
      handled: true,
      message: '**已选中**示例候选人。',
      plain_text: mode === 'invalid-plain-text' ? { internal_rule: 'synthetic-rule' } : '已选中示例候选人。',
      resume_delivery: { file_path: file, filename: 'synthetic.pdf' },
    });
    const messages = [];
    await handler({ senderId: 'synthetic-owner', messageId: mode, text: '选第1个' }, {
      progress: {
        active: true, start: async () => true,
        finish: async text => {
          if (mode !== 'card') return false;
          messages.push({ channel: 'card', text });
          return true;
        },
      },
      sendFile: async () => ({ errcode: 0 }),
      reply: async text => messages.push({ channel: 'session', text }),
    });
    assert.deepEqual(messages, [{
      channel: mode === 'card' ? 'card' : 'session',
      text: `${mode === 'session' ? '已选中' : '**已选中**'}示例候选人。 已提交钉钉文件投递。`,
    }]);
  });
}

test('a rejected text webhook does not log the reply as submitted', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-synthetic-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { handler, logs } = await boot(root, { handled: true, message: '需求已更新。' });
  await handler({ senderId: 'synthetic-owner', messageId: 'rejected-text', text: '进展' }, {
    reply: async () => ({ errcode: 310000, errmsg: 'private-webhook-detail' }),
  });
  assert.match(logs.join('\n'), /final session reply failed/);
  assert.doesNotMatch(logs.join('\n'), /source=hiring-workflow|private-webhook-detail/);
});
