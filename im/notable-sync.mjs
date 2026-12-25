import path from 'node:path';
import process from 'node:process';
import { spawn } from 'node:child_process';

/**
 * Start a non-blocking periodic one-way sync: recruiterdev MySQL -> DingTalk Notable.
 * Failures are logged to stderr and never crash the main IM bridge.
 */
export function startNotableSyncScheduler({
  root,
  pythonBin,
  env = process.env,
  spawnFn = spawn,
  logger = console,
}) {
  const baseId = String(env.DINGTALK_NOTABLE_BASE_ID || '').trim();
  if (!baseId) {
    return { enabled: false, stop() {} };
  }

  const mcpUrl = String(env.DINGTALK_NOTABLE_MCP_URL || '').trim();
  const operatorId = String(env.DINGTALK_NOTABLE_OPERATOR_ID || '').trim();
  const operatorStaffId = String(env.DINGTALK_NOTABLE_OPERATOR_STAFF_ID || '').trim();
  const intakeHost = String(env.RN_INTAKE_HOST || '').trim();
  if ((!mcpUrl && !operatorId && !operatorStaffId) || !intakeHost) {
    logger.log?.('[notable-sync] disabled: missing mcp/operator or RN_INTAKE_HOST');
    return { enabled: false, stop() {} };
  }

  const parsedInterval = parseInt(String(env.RN_NOTABLE_SYNC_INTERVAL_SECONDS || '3600'), 10);
  const intervalSeconds = Math.max(60, Number.isFinite(parsedInterval) ? parsedInterval : 3600);
  const parsedDelay = parseInt(String(env.RN_NOTABLE_SYNC_INITIAL_DELAY_MS || '5000'), 10);
  const initialDelayMs = Math.max(0, Number.isFinite(parsedDelay) ? parsedDelay : 5000);

  let stopped = false;
  let inFlight = false;
  let activeChild = null;
  let initialTimer = null;
  let intervalTimer = null;

  const runOnce = () => {
    if (stopped || inFlight) return;
    inFlight = true;
    let out = '';
    let err = '';
    let child;
    try {
      child = spawnFn(pythonBin, ['-m', 'rn.notable_sync', '--once'], {
        cwd: root,
        env: {
          ...env,
          PYTHONPATH: path.join(root, 'runtime'),
          PYTHONUTF8: '1',
          PYTHONIOENCODING: 'utf-8',
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (error) {
      inFlight = false;
      logger.error?.(`[notable-sync] failed spawn=${error?.message || error}`);
      return;
    }

    activeChild = child;
    child.stdout?.on('data', chunk => { out += chunk; });
    child.stderr?.on('data', chunk => { err += chunk; });

    let finished = false;
    const finish = (code, spawnErr) => {
      if (finished) return;
      finished = true;
      activeChild = null;
      inFlight = false;
      if (spawnErr) {
        logger.error?.(`[notable-sync] failed spawn=${spawnErr.message || spawnErr}`);
        return;
      }
      if (code === 0) {
        logger.log?.(`[notable-sync] ok ${out.trim()}`);
      } else {
        const detail = err.trim() || out.trim() || `exit=${code}`;
        logger.error?.(`[notable-sync] failed exit=${code} ${detail}`);
      }
    };

    child.on('error', error => finish(null, error));
    child.on('close', code => finish(code, null));
  };

  initialTimer = setTimeout(() => {
    initialTimer = null;
    runOnce();
  }, initialDelayMs);
  initialTimer.unref?.();

  intervalTimer = setInterval(runOnce, intervalSeconds * 1000);
  intervalTimer.unref?.();

  logger.log?.(`[notable-sync] enabled interval=${intervalSeconds}s initialDelayMs=${initialDelayMs}`);

  return {
    enabled: true,
    stop() {
      stopped = true;
      if (initialTimer) {
        clearTimeout(initialTimer);
        initialTimer = null;
      }
      if (intervalTimer) {
        clearInterval(intervalTimer);
        intervalTimer = null;
      }
      if (activeChild) {
        try { activeChild.kill('SIGTERM'); } catch {}
        activeChild = null;
      }
    },
  };
}

/**
 * Start a lightweight periodic bidirectional sync for 岗位Policy表 only.
 * Does NOT require MySQL (RN_INTAKE_HOST). Default interval: 120s.
 */
export function startPolicySyncScheduler({
  root,
  pythonBin,
  env = process.env,
  spawnFn = spawn,
  logger = console,
}) {
  const baseId = String(env.DINGTALK_NOTABLE_BASE_ID || '').trim();
  if (!baseId) {
    return { enabled: false, stop() {} };
  }

  const mcpUrl = String(env.DINGTALK_NOTABLE_MCP_URL || '').trim();
  const operatorId = String(env.DINGTALK_NOTABLE_OPERATOR_ID || '').trim();
  const operatorStaffId = String(env.DINGTALK_NOTABLE_OPERATOR_STAFF_ID || '').trim();
  if (!mcpUrl && !operatorId && !operatorStaffId) {
    logger.log?.('[policy-sync] disabled: missing mcp/operator');
    return { enabled: false, stop() {} };
  }

  const parsedInterval = parseInt(String(env.RN_POLICY_SYNC_INTERVAL_SECONDS || '120'), 10);
  const intervalSeconds = Math.max(30, Number.isFinite(parsedInterval) ? parsedInterval : 120);
  const parsedDelay = parseInt(String(env.RN_POLICY_SYNC_INITIAL_DELAY_MS || '8000'), 10);
  const initialDelayMs = Math.max(0, Number.isFinite(parsedDelay) ? parsedDelay : 8000);

  let stopped = false;
  let inFlight = false;
  let activeChild = null;
  let initialTimer = null;
  let intervalTimer = null;

  const runOnce = () => {
    if (stopped || inFlight) return;
    inFlight = true;
    let out = '';
    let err = '';
    let child;
    try {
      child = spawnFn(pythonBin, ['-m', 'rn.notable_sync', '--policy-only', '--once'], {
        cwd: root,
        env: {
          ...env,
          PYTHONPATH: path.join(root, 'runtime'),
          PYTHONUTF8: '1',
          PYTHONIOENCODING: 'utf-8',
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (error) {
      inFlight = false;
      logger.error?.(`[policy-sync] failed spawn=${error?.message || error}`);
      return;
    }

    activeChild = child;
    child.stdout?.on('data', chunk => { out += chunk; });
    child.stderr?.on('data', chunk => { err += chunk; });

    let finished = false;
    const finish = (code, spawnErr) => {
      if (finished) return;
      finished = true;
      activeChild = null;
      inFlight = false;
      if (spawnErr) {
        logger.error?.(`[policy-sync] failed spawn=${spawnErr.message || spawnErr}`);
        return;
      }
      if (code === 0) {
        logger.log?.(`[policy-sync] ok ${out.trim()}`);
      } else {
        const detail = err.trim() || out.trim() || `exit=${code}`;
        logger.error?.(`[policy-sync] failed exit=${code} ${detail}`);
      }
    };

    child.on('error', error => finish(null, error));
    child.on('close', code => finish(code, null));
  };

  initialTimer = setTimeout(() => {
    initialTimer = null;
    runOnce();
  }, initialDelayMs);
  initialTimer.unref?.();

  intervalTimer = setInterval(runOnce, intervalSeconds * 1000);
  intervalTimer.unref?.();

  logger.log?.(`[policy-sync] enabled interval=${intervalSeconds}s initialDelayMs=${initialDelayMs}`);

  return {
    enabled: true,
    stop() {
      stopped = true;
      if (initialTimer) {
        clearTimeout(initialTimer);
        initialTimer = null;
      }
      if (intervalTimer) {
        clearInterval(intervalTimer);
        intervalTimer = null;
      }
      if (activeChild) {
        try { activeChild.kill('SIGTERM'); } catch {}
        activeChild = null;
      }
    },
  };
}
