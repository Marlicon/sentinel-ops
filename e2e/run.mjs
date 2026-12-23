#!/usr/bin/env node
/**
 * SentinelOps 浏览器 E2E 启动器。
 *
 * 启动：桩认证(项目一登录) + 桩 OpenAI 兼容模型 + 隔离真实 FastAPI 后端 + Vite 前端，
 * 在临时目录里准备经验治理库（含一次增量刷新产生的 draft），然后运行 Playwright Test。
 *
 * 隔离：
 * - 所有运行库（actions/conversations/run_state/checkpoint/auth/experience/reports）在 e2e/.tmp/run-*；
 * - 不改 data/experience/experience.sqlite、data/actions.db、data/conversations.sqlite；
 * - 模型与项目一认证只在本地回环桩；不消耗真实模型额度、不依赖真实项目一。
 *
 * 用法：
 *   cd e2e && npm install && npm test
 *   cd e2e && npm test -- --grep "E2" --headed
 */
import { spawn, spawnSync } from 'node:child_process';
import { createServer } from 'node:net';
import {
  cpSync, existsSync, mkdirSync, openSync, closeSync, readFileSync, writeFileSync,
} from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const E2E_DIR = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(E2E_DIR, '..');
const RUN_ROOT = path.join(E2E_DIR, '.tmp');
const PYTHON = process.env.PYTHON || 'python';
const IS_WIN = process.platform === 'win32';
const NPM = IS_WIN ? 'npm.cmd' : 'npm';

const ts = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
const RUN_DIR = path.join(RUN_ROOT, `run-${ts}`);
mkdirSync(RUN_DIR, { recursive: true });
const LOG_DIR = path.join(RUN_DIR, 'logs');
mkdirSync(LOG_DIR, { recursive: true });

const children = [];
const logs = new Map();

function log(msg) {
  process.stdout.write(`[e2e] ${msg}\n`);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = createServer();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
  });
}

function startProc(name, command, args, { cwd = ROOT, env = {}, shell = false } = {}) {
  const logPath = path.join(LOG_DIR, `${name}.log`);
  const fd = openSync(logPath, 'a');
  const child = spawn(command, args, {
    cwd,
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1', PYTHONUTF8: '1', ...env },
    stdio: ['ignore', fd, fd],
    shell,
    windowsHide: true,
  });
  // spawn 后父进程可以关闭自己的 fd；子进程已继承
  closeSync(fd);
  child.once('error', (err) => log(`[${name}] spawn error: ${err.message}`));
  children.push({ name, child, logPath });
  logs.set(name, logPath);
  return child;
}

function killTree(entry) {
  const { child } = entry;
  if (!child || child.exitCode !== null || child.killed) return;
  if (IS_WIN) {
    spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
  } else {
    try { child.kill('SIGTERM'); } catch { /* ignore */ }
  }
}

async function waitHttp(name, url, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let lastErr = '';
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(3000) });
      if (res.status < 500) return res;
      lastErr = `HTTP ${res.status}`;
    } catch (err) {
      lastErr = String(err?.message || err);
    }
    await sleep(350);
  }
  throw new Error(`等待 ${name} 就绪超时：${url}（${lastErr}）`);
}

function tail(file, lines = 30) {
  try {
    return readFileSync(file, 'utf8').split(/\r?\n/).slice(-lines).join('\n');
  } catch {
    return '(no log)';
  }
}

async function main() {
  log(`run dir: ${RUN_DIR}`);

  // 1) 隔离经验治理库：复制当前 active DB + 跑一次增量刷新，只应有 1 张 changed draft
  const expDb = path.join(RUN_DIR, 'experience.sqlite');
  const srcDb = path.join(ROOT, 'data', 'experience', 'experience.sqlite');
  if (!existsSync(srcDb)) {
    throw new Error(`缺少 ${srcDb}（经验治理库运行副本）；请先按 README 准备 data/experience。`);
  }
  cpSync(srcDb, expDb);
  const refresh = spawnSync(PYTHON, [
    '-X', 'utf8', path.join(ROOT, 'scripts', 'refresh_experience_cards.py'),
    '--db', expDb,
    '--incoming-events', path.join(E2E_DIR, 'fixtures', 'incoming_events.jsonl'),
    '--incoming-outcomes', path.join(E2E_DIR, 'fixtures', 'incoming_outcomes.jsonl'),
    '--staging-root', path.join(RUN_DIR, 'staging'),
    '--report', path.join(RUN_DIR, 'refresh_report.json'),
  ], { cwd: ROOT, encoding: 'utf8', env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1', PYTHONUTF8: '1' } });
  if (refresh.status !== 0) {
    throw new Error(`经验库增量刷新准备失败：\n${refresh.stdout || ''}\n${refresh.stderr || ''}`);
  }
  const refreshReport = JSON.parse(readFileSync(path.join(RUN_DIR, 'refresh_report.json'), 'utf8'));
  if (!Array.isArray(refreshReport.created) || refreshReport.created.length < 1) {
    throw new Error(`经验库增量刷新未产生 draft：${JSON.stringify(refreshReport.counts)}`);
  }
  log(`experience fixture ready: created=${refreshReport.created.length} unchanged=${refreshReport.unchanged.length} active=${refreshReport.counts?.active}`);

  // 2) 分配端口
  const [authPort, llmPort, backendPort, frontendPort] = await Promise.all([
    freePort(), freePort(), freePort(), freePort(),
  ]);
  const backendUrl = `http://127.0.0.1:${backendPort}`;
  const frontendUrl = `http://127.0.0.1:${frontendPort}`;
  const state = {
    runDir: RUN_DIR, backendUrl, frontendUrl, authPort, llmPort,
    experienceDb: expDb, refreshReport,
    createdAt: new Date().toISOString(),
  };
  writeFileSync(path.join(RUN_DIR, 'state.json'), JSON.stringify(state, null, 2));
  writeFileSync(path.join(RUN_ROOT, 'last-run.txt'), RUN_DIR + '\n');

  // 3) 启动桩服务
  startProc('mock_project_one', PYTHON, ['-X', 'utf8', path.join(E2E_DIR, 'mock_project_one.py'), '--port', String(authPort)]);
  await waitHttp('mock_project_one', `http://127.0.0.1:${authPort}/actuator/health`);

  startProc('mock_llm', PYTHON, [
    '-X', 'utf8', path.join(E2E_DIR, 'mock_llm.py'),
    '--port', String(llmPort), '--log', path.join(RUN_DIR, 'mock_llm_requests.jsonl'),
  ]);
  await waitHttp('mock_llm', `http://127.0.0.1:${llmPort}/health`);

  // 4) 启动隔离后端（真实 app + auth 开启 + 桩认证/桩模型）
  const backendEnv = {
    E2E_RUN_DIR: RUN_DIR,
    E2E_BACKEND_HOST: '127.0.0.1',
    E2E_BACKEND_PORT: String(backendPort),
    SENTINEL_DISABLE_DOTENV: '1',
    SENTINEL_MODE: 'lite',
    SENTINEL_DATA_SOURCE: 'snapshot',
    SENTINEL_AUTH_REQUIRED: 'true',
    SENTINEL_PROJECT_ONE_BASE_URL: `http://127.0.0.1:${authPort}`,
    SENTINEL_LLM_BASE_URL: `http://127.0.0.1:${llmPort}/v1`,
    SENTINEL_LLM_API_KEY: 'e2e-stub-key',
    SENTINEL_LLM_MODEL: 'e2e-stub',
    SENTINEL_LLM_USE_FOR_AGENT: 'true',
    SENTINEL_LLM_USE_FOR_ROUTER: 'true',
    SENTINEL_LLM_TEMPERATURE: '0',
    SENTINEL_LLM_MAX_TOKENS: '1200',
    SENTINEL_EXPERIENCE_DB_PATH: expDb,
    SENTINEL_EXPERIENCE_PACK_DIR: path.join(ROOT, 'data', 'baseline_v2'),
    SENTINEL_RATE_LIMIT_PER_MINUTE: '6000',
    SENTINEL_ENVIRONMENT: 'development',
    SENTINEL_LOG_LEVEL: 'WARNING',
    SENTINEL_OCR_ENABLED: 'false',
    SENTINEL_TASK_TIMEOUT_SECONDS: '90',
  };
  startProc('backend', PYTHON, ['-X', 'utf8', path.join(E2E_DIR, 'backend_server.py')], { env: backendEnv });
  await waitHttp('backend', `${backendUrl}/api/v1/health`, 60000);

  // 5) 启动前端 dev server，代理到隔离后端
  startProc(
    'frontend',
    NPM,
    ['run', 'dev', '--', '--host', '127.0.0.1', '--port', String(frontendPort), '--strictPort'],
    {
      cwd: path.join(ROOT, 'frontend'),
      env: { VITE_API_PROXY_TARGET: backendUrl },
      shell: IS_WIN,
    },
  );
  await waitHttp('frontend', `${frontendUrl}/login`, 60000);
  log(`servers ready: frontend=${frontendUrl} backend=${backendUrl} auth=${authPort} llm=${llmPort}`);

  // 6) 运行 Playwright Test（当前 node 可执行 + 包内 CLI；避免依赖全局）
  const cli = path.join(E2E_DIR, 'node_modules', '@playwright', 'test', 'cli.js');
  if (!existsSync(cli)) throw new Error(`未安装 @playwright/test：请先在 e2e 目录运行 npm install（缺少 ${cli}）`);
  const pwArgs = [cli, 'test', ...process.argv.slice(2)];
  const pwEnv = {
    ...process.env,
    E2E_RUN_DIR: RUN_DIR,
    E2E_BACKEND_URL: backendUrl,
    E2E_FRONTEND_URL: frontendUrl,
    E2E_EXPERIENCE_DB: expDb,
    E2E_BROWSER_CHANNEL: process.env.E2E_BROWSER_CHANNEL || (IS_WIN ? 'msedge' : ''),
    E2E_MOCK_LLM_LOG: path.join(RUN_DIR, 'mock_llm_requests.jsonl'),
    PYTHONDONTWRITEBYTECODE: '1',
  };
  const pw = spawn(process.execPath, pwArgs, { cwd: E2E_DIR, env: pwEnv, stdio: 'inherit', windowsHide: true });
  const exitCode = await new Promise((resolve) => {
    pw.once('error', (err) => { log(`Playwright 启动失败：${err.message}`); resolve(1); });
    pw.once('exit', (code) => resolve(code ?? 1));
  });

  if (exitCode !== 0) {
    log(`Playwright failed (exit=${exitCode}). Logs:`);
    for (const [name, file] of logs.entries()) {
      log(`--- ${name} ---\n${tail(file, 25)}`);
    }
  }
  return exitCode;
}

let code = 1;
try {
  code = await main();
} catch (err) {
  log(`ERROR: ${err?.stack || err}`);
  for (const [name, file] of logs.entries()) {
    log(`--- ${name} ---\n${tail(file, 30)}`);
  }
} finally {
  for (const entry of [...children].reverse()) killTree(entry);
  await sleep(600);
  process.exitCode = code;
}
