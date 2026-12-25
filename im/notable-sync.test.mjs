import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import path from 'node:path';
import { startNotableSyncScheduler, startPolicySyncScheduler } from './notable-sync.mjs';

function makeFakeChild() {
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.killedWith = null;
  child.kill = (sig) => { child.killedWith = sig; };
  return child;
}

test('notable sync scheduler is disabled when DINGTALK_NOTABLE_BASE_ID is missing', () => {
  let spawnCount = 0;
  const handle = startNotableSyncScheduler({
    root: '/app',
    pythonBin: 'python',
    env: {},
    spawnFn: () => { spawnCount += 1; return makeFakeChild(); },
    logger: { log() {}, error() {} },
  });
  assert.equal(handle.enabled, false);
  assert.equal(spawnCount, 0);
  handle.stop();
});

test('notable sync scheduler spawns python -m rn.notable_sync --once, skips overlap, and stops cleanly', async () => {
  const calls = [];
  const logs = [];
  const errors = [];
  const handle = startNotableSyncScheduler({
    root: '/app',
    pythonBin: '/app/.venv/bin/python',
    env: {
      DINGTALK_NOTABLE_BASE_ID: 'base-test',
      DINGTALK_NOTABLE_OPERATOR_STAFF_ID: 'staff-test',
      RN_INTAKE_HOST: '127.0.0.1',
      RN_NOTABLE_SYNC_INITIAL_DELAY_MS: '5',
      RN_NOTABLE_SYNC_INTERVAL_SECONDS: '60',
    },
    spawnFn: (bin, args, opts) => {
      const child = makeFakeChild();
      calls.push({ bin, args, opts, child });
      return child;
    },
    logger: {
      log: (msg) => logs.push(msg),
      error: (msg) => errors.push(msg),
    },
  });

  assert.equal(handle.enabled, true);
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].bin, '/app/.venv/bin/python');
  assert.deepEqual(calls[0].args, ['-m', 'rn.notable_sync', '--once']);
  assert.equal(calls[0].opts.cwd, '/app');
  assert.equal(calls[0].opts.env.PYTHONPATH, path.join('/app', 'runtime'));

  calls[0].child.stdout.emit('data', '{"dry_run":false}');
  calls[0].child.emit('close', 0);
  assert.ok(logs.some((m) => m.includes('[notable-sync] ok {"dry_run":false}')));
  assert.equal(errors.length, 0);

  handle.stop();
});

test('notable sync scheduler logs failure without throwing and kills active child on stop', async () => {
  const calls = [];
  const errors = [];
  const handle = startNotableSyncScheduler({
    root: '/app',
    pythonBin: 'python',
    env: {
      DINGTALK_NOTABLE_BASE_ID: 'base-test',
      DINGTALK_NOTABLE_OPERATOR_STAFF_ID: 'staff-test',
      RN_INTAKE_HOST: '127.0.0.1',
      RN_NOTABLE_SYNC_INITIAL_DELAY_MS: '5',
      RN_NOTABLE_SYNC_INTERVAL_SECONDS: '60',
    },
    spawnFn: () => {
      const child = makeFakeChild();
      calls.push(child);
      return child;
    },
    logger: {
      log() {},
      error: (msg) => errors.push(msg),
    },
  });

  await new Promise((r) => setTimeout(r, 40));
  assert.equal(calls.length, 1);
  handle.stop();
  assert.equal(calls[0].killedWith, 'SIGTERM');

  calls[0].stderr.emit('data', '[notable-sync] error=NotableApiError:DINGTALK_USER_GET_ERRCODE_60011');
  calls[0].emit('close', 1);
  assert.ok(errors.some((m) => m.includes('DINGTALK_USER_GET_ERRCODE_60011')));
});

test('notable sync scheduler enables with DINGTALK_NOTABLE_MCP_URL without operator ids', async () => {
  const calls = [];
  const handle = startNotableSyncScheduler({
    root: '/app',
    pythonBin: 'python',
    env: {
      DINGTALK_NOTABLE_BASE_ID: 'base-mcp',
      DINGTALK_NOTABLE_MCP_URL: 'https://mcp-gw.dingtalk.com/server/fake?key=fake',
      RN_INTAKE_HOST: '127.0.0.1',
      RN_NOTABLE_SYNC_INITIAL_DELAY_MS: '5',
      RN_NOTABLE_SYNC_INTERVAL_SECONDS: '60',
    },
    spawnFn: (bin, args) => {
      const child = makeFakeChild();
      calls.push({ bin, args, child });
      return child;
    },
    logger: { log() {}, error() {} },
  });

  assert.equal(handle.enabled, true);
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].args, ['-m', 'rn.notable_sync', '--once']);
  handle.stop();
});

test('policy sync scheduler enables without RN_INTAKE_HOST and spawns --policy-only --once', async () => {
  const calls = [];
  const logs = [];
  const handle = startPolicySyncScheduler({
    root: '/app',
    pythonBin: '/app/.venv/bin/python',
    env: {
      DINGTALK_NOTABLE_BASE_ID: 'base-policy',
      DINGTALK_NOTABLE_MCP_URL: 'https://mcp-gw.dingtalk.com/server/fake?key=fake',
      RN_POLICY_SYNC_INITIAL_DELAY_MS: '5',
      RN_POLICY_SYNC_INTERVAL_SECONDS: '30',
    },
    spawnFn: (bin, args, opts) => {
      const child = makeFakeChild();
      calls.push({ bin, args, opts, child });
      return child;
    },
    logger: { log: (m) => logs.push(m), error() {} },
  });

  assert.equal(handle.enabled, true);
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].args, ['-m', 'rn.notable_sync', '--policy-only', '--once']);
  calls[0].child.stdout.emit('data', '{"created":7}');
  calls[0].child.emit('close', 0);
  assert.ok(logs.some((m) => m.includes('[policy-sync] ok {"created":7}')));
  handle.stop();
});

test('policy sync scheduler is disabled when DINGTALK_NOTABLE_BASE_ID or credentials missing', () => {
  let spawned = 0;
  const h1 = startPolicySyncScheduler({
    root: '/app',
    pythonBin: 'python',
    env: {},
    spawnFn: () => { spawned += 1; return makeFakeChild(); },
    logger: { log() {}, error() {} },
  });
  const h2 = startPolicySyncScheduler({
    root: '/app',
    pythonBin: 'python',
    env: { DINGTALK_NOTABLE_BASE_ID: 'base-only' },
    spawnFn: () => { spawned += 1; return makeFakeChild(); },
    logger: { log() {}, error() {} },
  });
  assert.equal(h1.enabled, false);
  assert.equal(h2.enabled, false);
  assert.equal(spawned, 0);
});
