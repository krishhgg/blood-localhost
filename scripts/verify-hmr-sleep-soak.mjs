#!/usr/bin/env node
/**
 * Real Browser Open-Tab HMR Sleep Soak Verification for Blood Localhost (PR #11).
 *
 * Installs/caches real `vite`, real `next@16.0.11` (`/_next/webpack-hmr`),
 * real `next@16.5.3` (`/_next/hmr`), `react`, `react-dom`, and `playwright-core`
 * into an untracked cache directory outside Git (`${TMPDIR:-/tmp}/bdev-hmr-soak-cache`),
 * launches a live `bdev` daemon + real headless Chromium, and exercises:
 *   1. Real Vite open-tab >=15s sleep soak -> 503 HMR refusals, 0 unintended wakes,
 *      real OS RSS drop, deliberate reload wake (`last_wake_ms`), and live HMR edit.
 *   2. Real Next.js 16.0 (`/_next/webpack-hmr`) open-tab >=15s sleep soak -> HMR WS
 *      classification (`hmr_ws >= 1`, `stateful_ws == 0`), exact CDP wire observation
 *      during sleep, wake, and live Fast Refresh edit.
 *   3. Real Next.js 16.5+ (`/_next/hmr`) open-tab >=15s sleep soak -> HMR WS
 *      classification (`hmr_ws >= 1`, `stateful_ws == 0`), exact CDP wire observation
 *      during sleep, wake, and live Fast Refresh edit.
 */

import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');

const CACHE_ROOT = process.env.BDEV_HMR_SOAK_CACHE_DIR
  || path.join(os.tmpdir(), 'bdev-hmr-soak-cache');
const SOAK_MS = Number(process.env.BDEV_HMR_SOAK_MS || '16000');

// Pinned exact versions for 100% reproducible real-browser soak verification.
const PLAYWRIGHT_CORE_VERSION = process.env.BDEV_SOAK_PLAYWRIGHT_VERSION || '1.66.1';
const VITE_VERSION = process.env.BDEV_SOAK_VITE_VERSION || '8.4.6';
const NEXT160_VERSION = process.env.BDEV_SOAK_NEXT160_VERSION || '16.0.11';
const NEXT165_VERSION = process.env.BDEV_SOAK_NEXT165_VERSION || '16.5.3';
const REACT_VERSION = process.env.BDEV_SOAK_REACT_VERSION || '19.2.0';

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function probeWsUpgrade(port, host, targetPath, protocol) {
  return new Promise((resolve, reject) => {
    const sock = net.createConnection({ host: '127.0.0.1', port });
    let data = '';
    const protoLine = protocol ? `Sec-WebSocket-Protocol: ${protocol}\r\n` : '';
    const req =
      `GET ${targetPath} HTTP/1.1\r\n` +
      `Host: ${host}:${port}\r\n` +
      `Origin: http://${host}:${port}\r\n` +
      `Upgrade: websocket\r\n` +
      `Connection: Upgrade\r\n` +
      `Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n` +
      `Sec-WebSocket-Version: 13\r\n` +
      protoLine +
      `\r\n`;
    sock.setTimeout(5000, () => {
      sock.destroy();
      resolve(data);
    });
    sock.on('connect', () => sock.write(req));
    sock.on('data', (chunk) => {
      data += chunk.toString('utf8');
      if (data.includes('\r\n\r\n') && !data.startsWith('HTTP/1.1 101 ')) {
        // Wait briefly for body or close.
      }
    });
    sock.on('end', () => resolve(data));
    sock.on('close', () => resolve(data));
    sock.on('error', reject);
  });
}

function runCmd(cmd, args, opts = {}) {
  const res = spawnSync(cmd, args, {
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
    ...opts,
  });
  if (res.error) {
    throw new Error(`Command failed to spawn: ${cmd} ${args.join(' ')}: ${res.error.message}`);
  }
  if (res.status !== 0 && !opts.allowFailure) {
    throw new Error(
      `Command exited ${res.status}: ${cmd} ${args.join(' ')}\nSTDOUT:\n${res.stdout}\nSTDERR:\n${res.stderr}`,
    );
  }
  return res;
}

function findBloodBin() {
  if (process.env.BLOOD_BIN && fs.existsSync(process.env.BLOOD_BIN)) {
    return process.env.BLOOD_BIN;
  }
  const homeBin = path.join(os.homedir(), '.blood', 'bin', 'blood');
  if (fs.existsSync(homeBin)) {
    return homeBin;
  }
  return 'blood';
}

function findChromiumExecutable() {
  const candidates = [];
  if (process.env.BDEV_CHROME_BIN) {
    candidates.push(process.env.BDEV_CHROME_BIN);
  }
  const pwCacheDirs = [
    path.join(os.homedir(), 'Library', 'Caches', 'ms-playwright'),
    path.join(os.homedir(), '.cache', 'ms-playwright'),
  ];
  for (const dir of pwCacheDirs) {
    if (!fs.existsSync(dir)) continue;
    const entries = fs.readdirSync(dir).sort().reverse();
    for (const ent of entries) {
      if (ent.startsWith('chromium-')) {
        candidates.push(
          path.join(dir, ent, 'chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
          path.join(dir, ent, 'chrome-mac', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'),
          path.join(dir, ent, 'chrome-linux', 'chrome'),
        );
      }
      if (ent.startsWith('chromium_headless_shell-')) {
        candidates.push(
          path.join(dir, ent, 'chrome-headless-shell-mac-arm64', 'chrome-headless-shell'),
          path.join(dir, ent, 'chrome-linux', 'headless_shell'),
        );
      }
    }
  }
  candidates.push(
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/usr/bin/google-chrome',
  );
  for (const c of candidates) {
    if (c && fs.existsSync(c)) {
      return c;
    }
  }
  throw new Error(`No Chromium/Chrome executable found. Checked: ${candidates.join(', ')}`);
}

function ensureNpmCache(subName, pkgDeps) {
  const dir = path.join(CACHE_ROOT, subName);
  const stampPath = path.join(dir, '.bdev-install-stamp.json');
  const expectedStamp = JSON.stringify(pkgDeps);
  if (fs.existsSync(stampPath)) {
    try {
      if (fs.readFileSync(stampPath, 'utf8') === expectedStamp && fs.existsSync(path.join(dir, 'node_modules'))) {
        return dir;
      }
    } catch {
      // Reinstall if stamp is unreadable.
    }
  }
  fs.mkdirSync(dir, { recursive: true });
  const pkgJson = {
    name: `bdev-soak-${subName}`,
    private: true,
    version: '1.0.0',
    dependencies: pkgDeps,
  };
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify(pkgJson, null, 2) + '\n');
  console.log(`==> [cache] Installing ${subName} (${JSON.stringify(pkgDeps)}) in ${dir}`);
  runCmd('npm', ['install', '--no-audit', '--no-fund', '--loglevel=error'], {
    cwd: dir,
    env: { ...process.env, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: '1' },
  });
  fs.writeFileSync(stampPath, expectedStamp);
  return dir;
}

function initGitRepo(dir, branchName) {
  fs.mkdirSync(dir, { recursive: true });
  runCmd('git', ['init', '-q', '-b', branchName, dir]);
  runCmd('git', ['-C', dir, 'config', 'user.email', 'soak@blood-localhost.invalid']);
  runCmd('git', ['-C', dir, 'config', 'user.name', 'Blood Localhost Soak']);
  fs.writeFileSync(path.join(dir, '.gitignore'), 'node_modules/\n.next/\n');
  runCmd('git', ['-C', dir, 'add', '.']);
  runCmd('git', ['-C', dir, 'commit', '-q', '-m', 'init']);
}

function bdevJson(bdevBin, stateDir, args) {
  const ddIdx = args.indexOf('--');
  const fullArgs = ddIdx >= 0
    ? [...args.slice(0, ddIdx), '--state-dir', stateDir, '--json', ...args.slice(ddIdx)]
    : [...args, '--state-dir', stateDir, '--json'];
  const res = runCmd(bdevBin, fullArgs);
  return JSON.parse(res.stdout);
}

async function attachNetworkRecorder(browser, page) {
  const state = {
    wsCreated: [],
    wsHandshakes: [],
    wsClosed: [],
    wsFailed: [],
    httpRequests: [],
    httpResponses: [],
    consoleLogs: [],
    workerMethodsSeen: new Set(),
    reqById: new Map(),
    wsById: new Map(),
    sessions: [],
  };

  page.on('console', (msg) => {
    state.consoleLogs.push({ ts: Date.now(), type: msg.type(), text: msg.text() });
  });

  const wireSession = async (session, label) => {
    state.sessions.push(session);
    session.on('Network.webSocketCreated', (ev) => {
      const rec = { ts: Date.now(), target: label, requestId: ev.requestId, url: ev.url };
      state.wsCreated.push(rec);
      state.wsById.set(`${label}:${ev.requestId}`, rec);
    });
    session.on('Network.webSocketHandshakeResponseReceived', (ev) => {
      const ws = state.wsById.get(`${label}:${ev.requestId}`);
      state.wsHandshakes.push({
        ts: Date.now(),
        target: label,
        requestId: ev.requestId,
        url: ws ? ws.url : '',
        status: ev.response.status,
        statusText: ev.response.statusText,
        headers: ev.response.headers || {},
      });
    });
    session.on('Network.webSocketClosed', (ev) => {
      const ws = state.wsById.get(`${label}:${ev.requestId}`);
      state.wsClosed.push({
        ts: Date.now(),
        target: label,
        requestId: ev.requestId,
        url: ws ? ws.url : '',
      });
    });
    session.on('Network.loadingFailed', (ev) => {
      const ws = state.wsById.get(`${label}:${ev.requestId}`);
      if (ws || (ev.errorText && ev.errorText.includes('WebSocket'))) {
        state.wsFailed.push({
          ts: Date.now(),
          target: label,
          requestId: ev.requestId,
          url: ws ? ws.url : '',
          errorText: ev.errorText || '',
        });
      }
    });
    session.on('Network.requestWillBeSent', (ev) => {
      const rec = {
        ts: Date.now(),
        target: label,
        requestId: ev.requestId,
        method: ev.request.method,
        url: ev.request.url,
        headers: ev.request.headers || {},
        type: ev.type || '',
      };
      state.httpRequests.push(rec);
      state.reqById.set(`${label}:${ev.requestId}`, rec);
    });
    session.on('Network.responseReceived', (ev) => {
      const req = state.reqById.get(`${label}:${ev.requestId}`);
      state.httpResponses.push({
        ts: Date.now(),
        target: label,
        requestId: ev.requestId,
        url: ev.response.url,
        status: ev.response.status,
        type: ev.type || '',
        method: req ? req.method : '',
        reqHeaders: req ? req.headers : {},
        respHeaders: ev.response.headers || {},
      });
    });
    try {
      await session.send('Network.enable');
    } catch {
      // Some browser-level sessions don't support Network.enable directly.
    }
  };

  const pageCdp = await page.context().newCDPSession(page);
  await wireSession(pageCdp, 'page');

  // Also attach to Chromium's browser target to observe SharedWorker / Worker WebSockets
  // (e.g., Vite 8's SharedWorker `vite-ping` reconnect loop!).
  let browserCdp = null;
  try {
    browserCdp = await browser.newBrowserCDPSession();
    const attached = new Set();
    const attachTarget = async (targetInfo) => {
      if (!targetInfo || attached.has(targetInfo.targetId)) return;
      if (targetInfo.type !== 'shared_worker' && targetInfo.type !== 'worker' && targetInfo.type !== 'service_worker') {
        return;
      }
      attached.add(targetInfo.targetId);
      try {
        const { sessionId } = await browserCdp.send('Target.attachToTarget', {
          targetId: targetInfo.targetId,
          flatten: true,
        });
        // Note: in Playwright flattened child sessions arrive via browserCdp events or can be enabled via send.
        await browserCdp._connection?.sendMessageToServer?.(browserCdp._guid, 'Network.enable', {});
        // Fallback: listen to Target.receivedMessageFromTarget when flatten: false!
        void sessionId;
      } catch {
        // Ignore transient worker exits.
      }
    };
    // Use non-flattened Target.attachToTarget so `Target.receivedMessageFromTarget` delivers
    // every SharedWorker CDP Network event cleanly across all Playwright versions!
    const nonFlatAttached = new Map();
    const attachNonFlat = async (targetInfo) => {
      if (!targetInfo || nonFlatAttached.has(targetInfo.targetId)) return;
      if (targetInfo.type !== 'shared_worker' && targetInfo.type !== 'worker' && targetInfo.type !== 'service_worker') {
        return;
      }
      nonFlatAttached.set(targetInfo.targetId, targetInfo.type);
      try {
        const { sessionId } = await browserCdp.send('Target.attachToTarget', {
          targetId: targetInfo.targetId,
          flatten: false,
        });
        await browserCdp.send('Target.sendMessageToTarget', {
          sessionId,
          message: JSON.stringify({ id: 1, method: 'Network.enable', params: {} }),
        });
      } catch {
        // Worker may already have closed.
      }
    };
    browserCdp.on('Target.targetCreated', ({ targetInfo }) => {
      void attachNonFlat(targetInfo);
    });
    browserCdp.on('Target.receivedMessageFromTarget', ({ sessionId, message }) => {
      try {
        const msg = JSON.parse(message);
        if (!msg.method) return;
        state.workerMethodsSeen.add(msg.method);
        const label = `worker:${sessionId.slice(0, 8)}`;
        const ev = msg.params || {};
        if (msg.method === 'Network.webSocketCreated') {
          const rec = { ts: Date.now(), target: label, requestId: ev.requestId, url: ev.url };
          state.wsCreated.push(rec);
          state.wsById.set(`${label}:${ev.requestId}`, rec);
        } else if (msg.method === 'Network.webSocketHandshakeResponseReceived') {
          const ws = state.wsById.get(`${label}:${ev.requestId}`);
          state.wsHandshakes.push({
            ts: Date.now(),
            target: label,
            requestId: ev.requestId,
            url: ws ? ws.url : '',
            status: ev.response.status,
            statusText: ev.response.statusText,
            headers: ev.response.headers || {},
          });
        } else if (msg.method === 'Network.webSocketClosed') {
          const ws = state.wsById.get(`${label}:${ev.requestId}`);
          state.wsClosed.push({ ts: Date.now(), target: label, requestId: ev.requestId, url: ws ? ws.url : '' });
        } else if (msg.method === 'Network.loadingFailed' || msg.method === 'Network.webSocketFrameError') {
          const ws = state.wsById.get(`${label}:${ev.requestId}`);
          state.wsFailed.push({
            ts: Date.now(),
            target: label,
            requestId: ev.requestId,
            url: ws ? ws.url : '',
            errorText: ev.errorText || ev.errorMessage || '',
          });
        } else if (msg.method === 'Network.requestWillBeSent') {
          const rec = {
            ts: Date.now(),
            target: label,
            requestId: ev.requestId,
            method: ev.request.method,
            url: ev.request.url,
            headers: ev.request.headers || {},
            type: ev.type || '',
          };
          state.httpRequests.push(rec);
          state.reqById.set(`${label}:${ev.requestId}`, rec);
        } else if (msg.method === 'Network.responseReceived') {
          const req = state.reqById.get(`${label}:${ev.requestId}`);
          state.httpResponses.push({
            ts: Date.now(),
            target: label,
            requestId: ev.requestId,
            url: ev.response.url,
            status: ev.response.status,
            type: ev.type || '',
            method: req ? req.method : '',
            reqHeaders: req ? req.headers : {},
            respHeaders: ev.response.headers || {},
          });
        }
      } catch {
        // Ignore malformed CDP message.
      }
    });
    await browserCdp.send('Target.setDiscoverTargets', { discover: true });
    void attachTarget;
  } catch {
    // Browser CDP optional fallback.
  }

  state.close = async () => {
    try { await pageCdp.detach(); } catch {}
    if (browserCdp) {
      try { await browserCdp.detach(); } catch {}
    }
  };
  return state;
}

function snapshotRecorderCounts(rec) {
  return {
    wsCreated: rec.wsCreated.length,
    wsHandshakes: rec.wsHandshakes.length,
    wsClosed: rec.wsClosed.length,
    wsFailed: rec.wsFailed.length,
    httpRequests: rec.httpRequests.length,
    httpResponses: rec.httpResponses.length,
  };
}

function sliceRecorderSince(rec, mark) {
  return {
    wsCreated: rec.wsCreated.slice(mark.wsCreated),
    wsHandshakes: rec.wsHandshakes.slice(mark.wsHandshakes),
    wsClosed: rec.wsClosed.slice(mark.wsClosed),
    wsFailed: rec.wsFailed.slice(mark.wsFailed),
    httpRequests: rec.httpRequests.slice(mark.httpRequests),
    httpResponses: rec.httpResponses.slice(mark.httpResponses),
  };
}

async function waitUntil(fn, timeoutMs, intervalMs = 150, desc = 'condition') {
  const deadline = Date.now() + timeoutMs;
  let lastVal = null;
  while (Date.now() < deadline) {
    lastVal = await fn();
    if (lastVal) return lastVal;
    await sleep(intervalMs);
  }
  throw new Error(`Timed out after ${timeoutMs}ms waiting for ${desc} (last=${JSON.stringify(lastVal)})`);
}

async function runViteScenario({ bdevBin, stateDir, browser, workRoot, viteCacheDir }) {
  console.log('\n====================================================================');
  console.log('SCENARIO 1: REAL VITE OPEN-TAB HMR SLEEP SOAK');
  console.log('====================================================================');

  const appDir = path.join(workRoot, 'vite-app');
  fs.mkdirSync(path.join(appDir, 'src'), { recursive: true });
  fs.symlinkSync(path.join(viteCacheDir, 'node_modules'), path.join(appDir, 'node_modules'));

  fs.writeFileSync(
    path.join(appDir, 'package.json'),
    JSON.stringify({ name: 'vite-soak-app', private: true, type: 'module' }, null, 2) + '\n',
  );
  fs.writeFileSync(
    path.join(appDir, 'vite.config.mjs'),
    `export default { server: { allowedHosts: true } };\n`,
  );
  fs.writeFileSync(
    path.join(appDir, 'index.html'),
    `<!doctype html>
<html>
  <head><meta charset="utf-8"><title>Vite Soak</title></head>
  <body>
    <div id="hmr-marker">booting</div>
    <script type="module" src="/src/main.js"></script>
  </body>
</html>
`,
  );
  const mainJsPath = path.join(appDir, 'src', 'main.js');
  const renderMainJs = (label) => `window.__bdev_hmr_marker = window.__bdev_hmr_marker || Math.random().toString(36).slice(2);
window.__hmrUpdates = window.__hmrUpdates || 0;
const el = document.getElementById('hmr-marker');
if (el) el.textContent = ${JSON.stringify(label)};
if (import.meta.hot) {
  import.meta.hot.accept(() => {
    window.__hmrUpdates += 1;
  });
}
`;
  fs.writeFileSync(mainJsPath, renderMainJs('vite-v1'));
  initGitRepo(appDir, 'vite-soak');

  const viteBin = path.join(viteCacheDir, 'node_modules', '.bin', 'vite');
  const vitePkgVer = JSON.parse(
    fs.readFileSync(path.join(viteCacheDir, 'node_modules', 'vite', 'package.json'), 'utf8'),
  ).version;

  const runSnap = bdevJson(bdevBin, stateDir, [
    'run',
    '--cwd', appDir,
    '--name', 'vite-web',
    '--adapter', 'vite',
    '--ready-timeout-ms', '30000',
    '--', viteBin,
  ]);
  if (!runSnap.ready || runSnap.state !== 'ready') {
    throw new Error(`Vite failed to start ready: ${JSON.stringify(runSnap)}`);
  }
  const previewId = runSnap.preview_id;
  const previewUrl = runSnap.url;
  const budgetBefore = bdevJson(bdevBin, stateDir, ['budget']);
  console.log(`Vite ${vitePkgVer} ready at ${previewUrl} (preview=${previewId}, rss=${budgetBefore.physical_rss_bytes} bytes)`);

  const context = await browser.newContext();
  const page = await context.newPage();
  const rec = await attachNetworkRecorder(browser, page);

  try {
    await page.goto(previewUrl, { waitUntil: 'domcontentloaded', timeout: 20000 });
    await page.waitForFunction(
      () => document.getElementById('hmr-marker')?.textContent === 'vite-v1',
      { timeout: 15000 },
    );

    const readyWithWs = await waitUntil(
      () => {
        const s = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
        return (s.metrics.hmr_ws >= 1) ? s : null;
      },
      10000,
      150,
      'Vite HMR WebSocket metric >= 1',
    );
    if (readyWithWs.metrics.stateful_ws !== 0 || !readyWithWs.eviction.eligible) {
      throw new Error(`Vite HMR WS must not block eviction: ${JSON.stringify(readyWithWs)}`);
    }
    const wsOpenUrls = rec.wsCreated.map((w) => w.url);
    console.log(`Vite tab open: hmr_ws=${readyWithWs.metrics.hmr_ws}, stateful_ws=${readyWithWs.metrics.stateful_ws}, eligible=${readyWithWs.eviction.eligible}, ws_urls=${JSON.stringify(wsOpenUrls)}`);
    const vitePreviewHost = new URL(previewUrl).host;
    if (!wsOpenUrls.some((u) => u.startsWith(`ws://${vitePreviewHost}/`) && u.includes('token='))) {
      throw new Error(`Vite failed expected HMR WS URL assertion (expected ws://${vitePreviewHost}/?token=...): got ${JSON.stringify(wsOpenUrls)}`);
    }

    // Put Vite to sleep WITH THE REAL BROWSER TAB STILL OPEN!
    const inspectBeforeSleep = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    const markBeforeSleep = snapshotRecorderCounts(rec);
    const sleepSnap = bdevJson(bdevBin, stateDir, ['sleep', previewId, '--drain-ms', '150']);
    if (sleepSnap.state !== 'sleeping' || sleepSnap.process !== null) {
      throw new Error(`Vite did not transition cleanly to sleeping: ${JSON.stringify(sleepSnap)}`);
    }
    const budgetAsleep = bdevJson(bdevBin, stateDir, ['budget']);
    const rssDrop = budgetBefore.physical_rss_bytes - budgetAsleep.physical_rss_bytes;
    console.log(`Vite sleeping (process=null). Physical RSS dropped: ${budgetBefore.physical_rss_bytes} -> ${budgetAsleep.physical_rss_bytes} bytes (delta=${rssDrop})`);
    if (!(budgetBefore.physical_rss_bytes > 0 && budgetAsleep.physical_rss_bytes === 0 && rssDrop > 0)) {
      throw new Error(`Vite failed positive OS RSS drop assertion: before=${budgetBefore.physical_rss_bytes}, asleep=${budgetAsleep.physical_rss_bytes}`);
    }

    // Sustained >=15s open-tab soak!
    const soakStart = Date.now();
    let unintendedWakes = 0;
    const pollStates = [];
    while (Date.now() - soakStart < SOAK_MS) {
      await sleep(2000);
      const cur = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
      pollStates.push(cur.state);
      if (cur.state !== 'sleeping' || cur.process !== null) {
        unintendedWakes += 1;
      }
    }
    // Check daemon-side browser-originated 503 refusal & wake-spawn counters BEFORE any direct wire probe!
    const inspectAfterSoak = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    const browserRefusalsObserved = inspectAfterSoak.hmr_ws_refused_count - inspectBeforeSleep.hmr_ws_refused_count;
    const wakeSpawnsDuringSleep = inspectAfterSoak.wake_spawn_count - inspectBeforeSleep.wake_spawn_count;

    const duringSleep = sliceRecorderSince(rec, markBeforeSleep);
    const ws101DuringSleep = duringSleep.wsHandshakes.filter((h) => h.status === 101);
    const refusedHttp503 = duringSleep.httpResponses.filter((r) => r.status === 503);
    const unexpected200 = duringSleep.httpResponses.filter((r) => r.status >= 200 && r.status < 400);

    console.log(
      `Vite ${Math.round(SOAK_MS / 1000)}s soak complete: states=${JSON.stringify(pollStates)}, unintended_wakes=${unintendedWakes}, wake_spawns_during_sleep=${wakeSpawnsDuringSleep}, daemon_browser_503_refusals=${browserRefusalsObserved}, ws_attempts=${duringSleep.wsCreated.length}, ws_failed=${duringSleep.wsFailed.length}, ws_closed=${duringSleep.wsClosed.length}, ws_101=${ws101DuringSleep.length}, http_ping_503=${refusedHttp503.length}, unexpected_2xx=${unexpected200.length}`,
    );
    if (unintendedWakes > 0 || wakeSpawnsDuringSleep !== 0 || ws101DuringSleep.length > 0 || unexpected200.length > 0) {
      throw new Error(`Vite violated zero-unintended-wake invariant: unintended_wakes=${unintendedWakes}, wake_spawns=${wakeSpawnsDuringSleep}, ws_101=${ws101DuringSleep.length}, unexpected_2xx=${unexpected200.length}`);
    }
    if (duringSleep.wsCreated.length === 0 || browserRefusalsObserved <= 0) {
      throw new Error(`Vite failed positive browser-originated 503 refusal assertion: ws_attempts=${duringSleep.wsCreated.length}, daemon_browser_503_refusals=${browserRefusalsObserved}`);
    }

    // Also verify directly over HTTP/WS wire that Vite's exact `vite-ping` upgrade receives 503 HMR_REFUSED_WHILE_INACTIVE!
    const viteUrlObj = new URL(previewUrl);
    const directProbe = await probeWsUpgrade(
      Number(viteUrlObj.port),
      viteUrlObj.hostname,
      '/',
      'vite-ping',
    );
    if (!directProbe.startsWith('HTTP/1.1 503 ') || !directProbe.includes('HMR_REFUSED_WHILE_INACTIVE')) {
      throw new Error(`Expected 503 HMR_REFUSED_WHILE_INACTIVE on direct vite-ping probe while sleeping, got:\n${directProbe}`);
    }

    // Deliberate user page reload -> prove single-flight on-demand wake + measured last_wake_ms!
    const reloadStart = Date.now();
    await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 });
    await page.waitForFunction(
      () => document.getElementById('hmr-marker')?.textContent === 'vite-v1'
        && typeof window.__bdev_hmr_marker === 'string' && window.__bdev_hmr_marker.length > 0,
      { timeout: 15000 },
    );
    const reloadWallMs = Date.now() - reloadStart;

    const wokeSnap = await waitUntil(
      () => {
        const s = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
        return (s.state === 'ready' && s.metrics.hmr_ws >= 1) ? s : null;
      },
      15000,
      150,
      'Vite wake ready + HMR WS reconnected',
    );
    const inspectAfterReload = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    if (inspectAfterReload.wake_spawn_count !== inspectBeforeSleep.wake_spawn_count + 1) {
      throw new Error(`Vite expected exact +1 wake spawn on deliberate reload: before=${inspectBeforeSleep.wake_spawn_count}, after=${inspectAfterReload.wake_spawn_count}`);
    }
    if (wokeSnap.last_wake_ms === null || wokeSnap.last_wake_ms <= 0) {
      throw new Error(`Expected positive measured last_wake_ms on Vite wake: ${JSON.stringify(wokeSnap)}`);
    }
    if (wokeSnap.last_capture_at !== null) {
      throw new Error(`Expected last_capture_at == null until captured: ${JSON.stringify(wokeSnap)}`);
    }
    const markerBeforeEdit = await page.evaluate(() => window.__bdev_hmr_marker);
    if (!markerBeforeEdit) {
      throw new Error('Vite window.__bdev_hmr_marker was not initialized before disk edit');
    }

    // Edit source file on disk -> prove live HMR updates DOM WITHOUT full page reload!
    fs.writeFileSync(mainJsPath, renderMainJs('vite-v2-hmr'));
    await page.waitForFunction(
      () => document.getElementById('hmr-marker')?.textContent === 'vite-v2-hmr',
      { timeout: 15000 },
    );
    const markerAfterEdit = await page.evaluate(() => window.__bdev_hmr_marker);
    const hmrLiveNoReload = markerBeforeEdit === markerAfterEdit;
    console.log(
      `Vite deliberate reload woke cleanly: last_wake_ms=${wokeSnap.last_wake_ms}ms (wall=${reloadWallMs}ms), wake_spawn_delta=+1, HMR DOM updated to 'vite-v2-hmr' (preserved_page_context=${hmrLiveNoReload})`,
    );
    if (!hmrLiveNoReload) {
      throw new Error('Vite source edit caused full page reload instead of live HMR update (window.__bdev_hmr_marker changed)!');
    }

    return {
      framework: `vite@${vitePkgVer}`,
      preview_id: previewId,
      ws_urls: wsOpenUrls,
      rss_before_bytes: budgetBefore.physical_rss_bytes,
      rss_asleep_bytes: budgetAsleep.physical_rss_bytes,
      rss_drop_bytes: rssDrop,
      soak_ms: SOAK_MS,
      unintended_wakes: unintendedWakes,
      wake_spawns_during_sleep: wakeSpawnsDuringSleep,
      daemon_browser_503_refusals: browserRefusalsObserved,
      ws_attempts_during_sleep: duringSleep.wsCreated.length,
      ws_failed_during_sleep: duringSleep.wsFailed.length,
      ws_101_during_sleep: ws101DuringSleep.length,
      direct_probe_503: directProbe.startsWith('HTTP/1.1 503 ') && directProbe.includes('HMR_REFUSED_WHILE_INACTIVE'),
      last_wake_ms: wokeSnap.last_wake_ms,
      reload_wall_ms: reloadWallMs,
      hmr_dom_updated: true,
      hmr_preserved_page_context: hmrLiveNoReload,
    };
  } finally {
    await rec.close();
    await context.close();
    runCmd(bdevBin, ['stop', previewId, '--state-dir', stateDir], { allowFailure: true });
    for (const stale of ['app', '.next', '.git', 'next.config.mjs']) {
      fs.rmSync(path.join(appDir, stale), { recursive: true, force: true });
    }
  }
}

async function runNextScenario({
  label,
  serviceName,
  branchName,
  bdevBin,
  stateDir,
  browser,
  workRoot,
  nextCacheDir,
  expectedWsPathFragment,
}) {
  console.log('\n====================================================================');
  console.log(`SCENARIO: REAL ${label.toUpperCase()} OPEN-TAB HMR SLEEP SOAK`);
  console.log('====================================================================');

  // Run directly inside `nextCacheDir` so `node_modules` is a real in-root directory
  // (Turbopack rejects symlinked `node_modules` pointing outside the project root).
  const appDir = nextCacheDir;
  for (const stale of ['app', '.next', '.git', 'next.config.mjs']) {
    fs.rmSync(path.join(appDir, stale), { recursive: true, force: true });
  }
  fs.mkdirSync(path.join(appDir, 'app'), { recursive: true });

  fs.writeFileSync(
    path.join(appDir, 'next.config.mjs'),
    `const nextConfig = {};\nexport default nextConfig;\n`,
  );
  fs.writeFileSync(
    path.join(appDir, 'app', 'layout.js'),
    `export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
`,
  );
  const pageJsPath = path.join(appDir, 'app', 'page.js');
  const renderPageJs = (marker) => `'use client';
import { useEffect, useState } from 'react';

export default function HomePage() {
  const [mounted, setMounted] = useState(false);
  useEffect(() => {
    if (!window.__bdev_hmr_marker) {
      window.__bdev_hmr_marker = Math.random().toString(36).slice(2);
    }
    setMounted(true);
  }, []);
  return (
    <main>
      <div id="hmr-marker">${marker}</div>
      <div id="mounted-flag">{mounted ? 'yes' : 'no'}</div>
    </main>
  );
}
`;
  fs.writeFileSync(pageJsPath, renderPageJs(`${serviceName}-v1`));
  initGitRepo(appDir, branchName);

  const nextBin = path.join(nextCacheDir, 'node_modules', '.bin', 'next');
  const nextPkgVer = JSON.parse(
    fs.readFileSync(path.join(nextCacheDir, 'node_modules', 'next', 'package.json'), 'utf8'),
  ).version;

  const runSnap = bdevJson(bdevBin, stateDir, [
    'run',
    '--cwd', appDir,
    '--name', serviceName,
    '--adapter', 'next',
    '--ready-timeout-ms', '45000',
    '--', nextBin, 'dev',
  ]);
  if (!runSnap.ready || runSnap.state !== 'ready') {
    throw new Error(`${label} failed to start ready: ${JSON.stringify(runSnap)}`);
  }
  const previewId = runSnap.preview_id;
  const previewUrl = runSnap.url;
  const budgetBefore = bdevJson(bdevBin, stateDir, ['budget']);
  console.log(`Next.js ${nextPkgVer} ready at ${previewUrl} (preview=${previewId}, rss=${budgetBefore.physical_rss_bytes} bytes)`);

  const context = await browser.newContext();
  const page = await context.newPage();
  const rec = await attachNetworkRecorder(browser, page);

  try {
    await page.goto(previewUrl, { waitUntil: 'domcontentloaded', timeout: 45000 });
    await page.waitForFunction(
      (expected) => document.getElementById('hmr-marker')?.textContent === expected
        && document.getElementById('mounted-flag')?.textContent === 'yes',
      `${serviceName}-v1`,
      { timeout: 30000 },
    );

    const readyWithWs = await waitUntil(
      () => {
        const s = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
        return (s.metrics.hmr_ws >= 1) ? s : null;
      },
      15000,
      200,
      `${label} HMR WebSocket metric >= 1`,
    );
    const wsOpenUrls = rec.wsCreated.map((w) => w.url);
    console.log(
      `${label} tab open: hmr_ws=${readyWithWs.metrics.hmr_ws}, stateful_ws=${readyWithWs.metrics.stateful_ws}, eligible=${readyWithWs.eviction.eligible}, ws_urls=${JSON.stringify(wsOpenUrls)}`,
    );
    if (readyWithWs.metrics.stateful_ws !== 0 || !readyWithWs.eviction.eligible) {
      throw new Error(`${label} HMR WS must not block eviction: ${JSON.stringify(readyWithWs)}`);
    }
    if (!wsOpenUrls.some((u) => u.includes(expectedWsPathFragment))) {
      throw new Error(`${label} failed exact HMR WS path assertion: expected fragment '${expectedWsPathFragment}', observed ${JSON.stringify(wsOpenUrls)}`);
    }

    // Sleep Next.js WITH THE REAL CHROMIUM TAB OPEN!
    const inspectBeforeSleep = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    const markBeforeSleep = snapshotRecorderCounts(rec);
    const sleepSnap = bdevJson(bdevBin, stateDir, ['sleep', previewId, '--drain-ms', '150']);
    if (sleepSnap.state !== 'sleeping' || sleepSnap.process !== null) {
      throw new Error(`${label} did not transition cleanly to sleeping: ${JSON.stringify(sleepSnap)}`);
    }
    const budgetAsleep = bdevJson(bdevBin, stateDir, ['budget']);
    const rssDrop = budgetBefore.physical_rss_bytes - budgetAsleep.physical_rss_bytes;
    console.log(`${label} sleeping (process=null). Physical RSS dropped: ${budgetBefore.physical_rss_bytes} -> ${budgetAsleep.physical_rss_bytes} bytes (delta=${rssDrop})`);
    if (!(budgetBefore.physical_rss_bytes > 0 && budgetAsleep.physical_rss_bytes === 0 && rssDrop > 0)) {
      throw new Error(`${label} failed positive OS RSS drop assertion: before=${budgetBefore.physical_rss_bytes}, asleep=${budgetAsleep.physical_rss_bytes}`);
    }

    // Sustained >=15s open-tab soak, honestly recording EVERY WS & HTTP request Chromium sends!
    const soakStart = Date.now();
    const pollStates = [];
    let wakesObservedDuringSoak = 0;
    while (Date.now() - soakStart < SOAK_MS) {
      await sleep(2000);
      const cur = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
      pollStates.push(cur.state);
      if (cur.state !== 'sleeping' || cur.process !== null) {
        wakesObservedDuringSoak += 1;
      }
    }

    // Check daemon-side browser-originated 503 refusal & wake-spawn counters BEFORE direct wire probe!
    const inspectAfterSoak = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    const browserRefusalsObserved = inspectAfterSoak.hmr_ws_refused_count - inspectBeforeSleep.hmr_ws_refused_count;
    const wakeSpawnsDuringSleep = inspectAfterSoak.wake_spawn_count - inspectBeforeSleep.wake_spawn_count;

    const duringSleep = sliceRecorderSince(rec, markBeforeSleep);
    const refusedWs503 = duringSleep.wsHandshakes.filter((h) => h.status === 503);
    const ws101DuringSleep = duringSleep.wsHandshakes.filter((h) => h.status === 101);
    const httpDuringSleep = duringSleep.httpRequests.map((r) => ({
      method: r.method,
      url: r.url,
      type: r.type,
      accept: r.headers.Accept || r.headers.accept || '',
      secFetchMode: r.headers['Sec-Fetch-Mode'] || r.headers['sec-fetch-mode'] || '',
      secFetchDest: r.headers['Sec-Fetch-Dest'] || r.headers['sec-fetch-dest'] || '',
      referer: r.headers.Referer || r.headers.referer || '',
    }));
    const httpRespSummary = duringSleep.httpResponses.map((r) => ({
      url: r.url,
      status: r.status,
      type: r.type,
    }));

    console.log(
      `${label} ${Math.round(SOAK_MS / 1000)}s soak observation:\n` +
      `  poll_states=${JSON.stringify(pollStates)}\n` +
      `  wakes_during_soak=${wakesObservedDuringSoak}\n` +
      `  wake_spawns_during_sleep=${wakeSpawnsDuringSleep}\n` +
      `  daemon_browser_503_refusals=${browserRefusalsObserved}\n` +
      `  ws_attempts=${duringSleep.wsCreated.length} (${JSON.stringify(duringSleep.wsCreated.map((w) => w.url).slice(0, 5))})\n` +
      `  ws_503_refusals_cdp=${refusedWs503.length}\n` +
      `  http_requests_during_sleep=${JSON.stringify(httpDuringSleep.slice(0, 10))}\n` +
      `  http_responses_during_sleep=${JSON.stringify(httpRespSummary.slice(0, 10))}`,
    );

    if (wakesObservedDuringSoak !== 0 || wakeSpawnsDuringSleep !== 0 || ws101DuringSleep.length > 0) {
      throw new Error(`${label} violated zero-unintended-wake invariant: wakes=${wakesObservedDuringSoak}, wake_spawns=${wakeSpawnsDuringSleep}, ws_101=${ws101DuringSleep.length}`);
    }
    if (duringSleep.wsCreated.length === 0 || browserRefusalsObserved <= 0) {
      throw new Error(`${label} failed positive browser-originated 503 refusal assertion: ws_attempts=${duringSleep.wsCreated.length}, daemon_browser_503_refusals=${browserRefusalsObserved}`);
    }
    const nextUrlObj = new URL(previewUrl);
    const directNextProbe = await probeWsUpgrade(
      Number(nextUrlObj.port),
      nextUrlObj.hostname,
      expectedWsPathFragment,
      null,
    );
    console.log(`${label} direct WS probe (${expectedWsPathFragment}) after soak first-line: ${directNextProbe.split('\r\n')[0]}`);
    if (!directNextProbe.startsWith('HTTP/1.1 503 ') || !directNextProbe.includes('HMR_REFUSED_WHILE_INACTIVE')) {
      throw new Error(`${label}: expected 503 HMR_REFUSED_WHILE_INACTIVE on direct WS probe while sleeping, got:\n${directNextProbe}`);
    }

    // Trigger deliberate navigation/reload -> prove single-flight on-demand wake + exact +1 wake spawn!
    const stateBeforeReload = bdevJson(bdevBin, stateDir, ['resolve', previewId]).state;
    if (stateBeforeReload !== 'sleeping') {
      throw new Error(`${label}: expected state_before_reload === 'sleeping', got '${stateBeforeReload}'`);
    }
    const reloadStart = Date.now();
    await page.reload({ waitUntil: 'domcontentloaded', timeout: 45000 });
    await page.waitForFunction(
      (expected) => document.getElementById('hmr-marker')?.textContent === expected
        && document.getElementById('mounted-flag')?.textContent === 'yes'
        && typeof window.__bdev_hmr_marker === 'string' && window.__bdev_hmr_marker.length > 0,
      `${serviceName}-v1`,
      { timeout: 30000 },
    );
    const reloadWallMs = Date.now() - reloadStart;

    const wokeSnap = await waitUntil(
      () => {
        const s = bdevJson(bdevBin, stateDir, ['resolve', previewId]);
        return (s.state === 'ready' && s.metrics.hmr_ws >= 1) ? s : null;
      },
      20000,
      200,
      `${label} wake ready + HMR WS reconnected`,
    );
    const inspectAfterReload = bdevJson(bdevBin, stateDir, ['inspect', previewId]);
    if (inspectAfterReload.wake_spawn_count !== inspectBeforeSleep.wake_spawn_count + 1) {
      throw new Error(`${label} expected exact +1 wake spawn on deliberate reload: before=${inspectBeforeSleep.wake_spawn_count}, after=${inspectAfterReload.wake_spawn_count}`);
    }
    if (wokeSnap.last_wake_ms === null || wokeSnap.last_wake_ms <= 0) {
      throw new Error(`${label}: expected positive measured last_wake_ms after wake: ${JSON.stringify(wokeSnap)}`);
    }

    const markerBeforeEdit = await page.evaluate(() => window.__bdev_hmr_marker);
    if (!markerBeforeEdit) {
      throw new Error(`${label}: window.__bdev_hmr_marker was not initialized before disk edit`);
    }
    // Edit app/page.js on disk -> prove Fast Refresh updates live DOM WITHOUT reloading page JS context!
    fs.writeFileSync(pageJsPath, renderPageJs(`${serviceName}-v2-fast-refresh`));
    await page.waitForFunction(
      (expected) => document.getElementById('hmr-marker')?.textContent === expected,
      `${serviceName}-v2-fast-refresh`,
      { timeout: 20000 },
    );
    const markerAfterEdit = await page.evaluate(() => window.__bdev_hmr_marker);
    const fastRefreshPreserved = markerBeforeEdit === markerAfterEdit;
    console.log(
      `${label} reload + Fast Refresh complete: state_before_reload=${stateBeforeReload}, last_wake_ms=${wokeSnap.last_wake_ms}ms (wall=${reloadWallMs}ms), wake_spawn_delta=+1, fast_refresh_dom_updated=true, preserved_page_context=${fastRefreshPreserved}`,
    );
    if (!fastRefreshPreserved) {
      throw new Error(`${label}: Fast Refresh edit caused full page reload (window.__bdev_hmr_marker changed)!`);
    }

    return {
      framework: `next@${nextPkgVer}`,
      label,
      preview_id: previewId,
      ws_urls: wsOpenUrls,
      expected_ws_fragment: expectedWsPathFragment,
      rss_before_bytes: budgetBefore.physical_rss_bytes,
      rss_asleep_bytes: budgetAsleep.physical_rss_bytes,
      rss_drop_bytes: rssDrop,
      soak_ms: SOAK_MS,
      poll_states: pollStates,
      wakes_during_soak: wakesObservedDuringSoak,
      wake_spawns_during_sleep: wakeSpawnsDuringSleep,
      daemon_browser_503_refusals: browserRefusalsObserved,
      ws_attempts_during_sleep: duringSleep.wsCreated.length,
      ws_failed_during_sleep: duringSleep.wsFailed.length,
      direct_probe_503: directNextProbe.startsWith('HTTP/1.1 503 ') && directNextProbe.includes('HMR_REFUSED_WHILE_INACTIVE'),
      http_requests_during_sleep: httpDuringSleep,
      http_responses_during_sleep: httpRespSummary,
      state_before_deliberate_reload: stateBeforeReload,
      last_wake_ms: wokeSnap.last_wake_ms,
      reload_wall_ms: reloadWallMs,
      fast_refresh_dom_updated: true,
      fast_refresh_preserved_page_context: fastRefreshPreserved,
    };
  } finally {
    await rec.close();
    await context.close();
    runCmd(bdevBin, ['stop', previewId, '--state-dir', stateDir], { allowFailure: true });
    for (const stale of ['app', '.next', '.git', 'next.config.mjs']) {
      fs.rmSync(path.join(appDir, stale), { recursive: true, force: true });
    }
  }
}

async function main() {
  const workRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'bdev-hmr-soak-run-'));
  const stateDir = path.join(workRoot, 'state');
  let bdevBin = process.env.BDEV_BIN || path.join(workRoot, 'bdev');
  let browser = null;
  let daemonStarted = false;

  const cleanup = async () => {
    if (browser) {
      try { await browser.close(); } catch {}
      browser = null;
    }
    if (daemonStarted && fs.existsSync(bdevBin)) {
      try { runCmd(bdevBin, ['daemon', 'stop', '--state-dir', stateDir], { allowFailure: true }); } catch {}
      daemonStarted = false;
    }
    try { fs.rmSync(workRoot, { recursive: true, force: true }); } catch {}
  };

  process.on('SIGINT', async () => { await cleanup(); process.exit(130); });
  process.on('SIGTERM', async () => { await cleanup(); process.exit(143); });

  try {
    const chromePath = findChromiumExecutable();
    console.log(`Using Chromium executable: ${chromePath}`);
    console.log(`External npm cache root:   ${CACHE_ROOT}`);

    if (!process.env.BDEV_BIN) {
      const bloodBin = findBloodBin();
      console.log(`Building bdev into ${bdevBin}...`);
      runCmd(bloodBin, ['build', '-o', bdevBin], { cwd: REPO_ROOT });
    }

    // Install/cache pinned playwright-core, vite, next@16.0.11, next@16.5.3 OUTSIDE Git!
    const pwCacheDir = ensureNpmCache('playwright', { 'playwright-core': PLAYWRIGHT_CORE_VERSION });
    const viteCacheDir = ensureNpmCache('vite', { vite: VITE_VERSION });
    const next160CacheDir = ensureNpmCache('next-16-0', {
      next: NEXT160_VERSION,
      react: REACT_VERSION,
      'react-dom': REACT_VERSION,
    });
    const next165CacheDir = ensureNpmCache('next-16-5', {
      next: NEXT165_VERSION,
      react: REACT_VERSION,
      'react-dom': REACT_VERSION,
    });

    const requireFromCache = createRequire(path.join(pwCacheDir, 'package.json'));
    const { chromium } = requireFromCache('playwright-core');

    // Start isolated live daemon!
    const daemonInfo = bdevJson(bdevBin, stateDir, ['daemon', 'start', '--background']);
    daemonStarted = true;
    console.log(`Started bdev daemon id=${daemonInfo.daemon_id} ui=${daemonInfo.ui_url}`);

    browser = await chromium.launch({
      executablePath: chromePath,
      headless: true,
      args: [
        '--no-sandbox',
        '--disable-gpu',
        '--host-resolver-rules=MAP *.localhost 127.0.0.1, MAP localhost 127.0.0.1',
      ],
    });

    const summary = {
      soak_ms: SOAK_MS,
      chromium: chromePath,
      vite: await runViteScenario({ bdevBin, stateDir, browser, workRoot, viteCacheDir }),
      next_16_0: await runNextScenario({
        label: 'Next.js 16.0',
        serviceName: 'next160',
        branchName: 'next-16-0-soak',
        bdevBin,
        stateDir,
        browser,
        workRoot,
        nextCacheDir: next160CacheDir,
        expectedWsPathFragment: '/_next/webpack-hmr',
      }),
      next_16_5: await runNextScenario({
        label: 'Next.js 16.5+',
        serviceName: 'next165',
        branchName: 'next-16-5-soak',
        bdevBin,
        stateDir,
        browser,
        workRoot,
        nextCacheDir: next165CacheDir,
        expectedWsPathFragment: '/_next/hmr',
      }),
    };

    console.log('\n====================================================================');
    console.log('REAL BROWSER HMR SLEEP SOAK SUMMARY (JSON)');
    console.log('====================================================================');
    console.log(JSON.stringify(summary, null, 2));

    if (summary.vite.unintended_wakes !== 0 || summary.next_16_0.wakes_during_soak !== 0 || summary.next_16_5.wakes_during_soak !== 0) {
      throw new Error(
        `Unintended wakes observed during open-tab sleep soak: vite=${summary.vite.unintended_wakes}, next16.0=${summary.next_16_0.wakes_during_soak}, next16.5+=${summary.next_16_5.wakes_during_soak}`,
      );
    }
  } finally {
    await cleanup();
  }
}

main().catch((err) => {
  console.error('SOAK FAILED:', err);
  process.exit(1);
});
