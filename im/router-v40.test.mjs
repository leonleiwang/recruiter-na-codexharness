import assert from 'node:assert/strict';
import test from 'node:test';
import { handleControlCommand, shouldUseHiringWorkflow } from './router.mjs';

test('all ordinary hiring-manager messages go through the owner-scoped workflow', () => {
  assert.equal(shouldUseHiringWorkflow('我要招一个医学联络官'), true);
  assert.equal(shouldUseHiringWorkflow('查看我的招聘进展'), true);
  assert.equal(shouldUseHiringWorkflow('岗位画像库有多少个？'), true);
});

test('/help and 帮助 return concise quick-start guide locally', async () => {
  const replies = [];
  assert.equal(await handleControlCommand({ text: '/help', messageId: 'h1' }, { reply: async x => replies.push(x) }), true);
  assert.equal(await handleControlCommand({ text: '帮助', messageId: 'h2' }, { reply: async x => replies.push(x) }), true);
  assert.equal(replies.length, 2);
  assert.match(replies[0], /快速上手指引/);
  assert.match(replies[0], /取消当前工单/);
});
