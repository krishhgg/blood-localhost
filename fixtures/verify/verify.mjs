// Runs the shared fixture contract against a real dev server and a real Chromium.
//   node verify.mjs vite-app
//   node verify.mjs next-app/16.5 --base-path /app --asset-prefix /cdn --evidence out.json
//   node verify.mjs messaging-app --redis-url redis://127.0.0.1:6379 --postgres-url postgres://...
import assert from 'node:assert/strict'
import { access, readFile, writeFile } from 'node:fs/promises'
import { connect } from 'node:net'
import { homedir, networkInterfaces } from 'node:os'
import { join, resolve } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { parseArgs } from 'node:util'
import { chromium } from 'playwright'
import { runEach } from './cleanup.mjs'
import { childEnvironment } from './environment.mjs'
import { messagingChecks } from './messaging.mjs'
import { freePort, startProcess, waitFor } from './processes.mjs'
import { messagingServices } from './services.mjs'
import { createWorkspace, git, replaceInFile } from './workspace.mjs'

const FIXTURES = {
  'vite-app': { hotEdit: 'src/hot-edit.jsx', hotReload: () => '/' },
  'next-app/16.0': { hotEdit: 'app/hot-edit.jsx', hotReload: (prefix) => `${prefix}/_next/webpack-hmr` },
  'next-app/16.5': { hotEdit: 'app/hot-edit.jsx', hotReload: (prefix) => `${prefix}/_next/hmr` },
  'messaging-app': { hotEdit: 'packages/web/src/hot-edit.jsx', hotReload: () => '/' },
}

const { values: options, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    'base-path': { type: 'string', default: '' },
    'asset-prefix': { type: 'string', default: '' },
    channel: { type: 'string' },
    evidence: { type: 'string' },
    'postgres-url': { type: 'string' },
    'redis-url': { type: 'string' },
    'fixture-dir': { type: 'string' },
  },
})
const [fixture] = positionals
if (!FIXTURES[fixture]) throw new Error(`usage: verify.mjs <${Object.keys(FIXTURES).join('|')}>`)
const { hotEdit, hotReload } = FIXTURES[fixture]
const basePath = options['base-path']
const assetPrefix = options['asset-prefix']
const messaging = fixture === 'messaging-app'
const fixtureDir = resolve(options['fixture-dir'] ?? join(import.meta.dirname, '..', fixture))
// Never taken from the environment, where it could be anyone's.
if (messaging && !options['redis-url']) throw new Error('messaging-app needs --redis-url')

const results = []
let failed = 'setup'
async function check(name, body) {
  let detail
  try {
    detail = await body()
  } catch (error) {
    failed = name
    throw error
  }
  results.push({ name, ...(detail === undefined ? {} : { detail }) })
  console.log(`ok   ${name}${detail === undefined ? '' : ` ${JSON.stringify(detail)}`}`)
}

const getJson = async (url, init) => {
  const response = await fetch(url, init)
  assert.ok(response.ok, `${init?.method ?? 'GET'} ${url} returned ${response.status}`)
  return response.json()
}

const accepts = (host, port) =>
  new Promise((resolve) => {
    const socket = connect({ host, port, timeout: 2000 })
    const finish = (value) => () => (socket.destroy(), resolve(value))
    socket.on('connect', finish(true)).on('error', finish(false)).on('timeout', finish(false))
  })

const env = childEnvironment({ NEXT_TELEMETRY_DISABLED: '1', BASE_PATH: basePath, ASSET_PREFIX: assetPrefix })

async function start(worktree, portFrom, { env: extraEnv = {}, script = 'dev' } = {}) {
  const serverEnv = { ...env, ...worktree.env, ...extraEnv }
  const port = await freePort()
  if (interrupted) throw new Error('interrupted')
  const server =
    portFrom === 'PORT'
      ? startProcess('npm', ['run', script], { cwd: worktree.dir, env: { ...serverEnv, PORT: String(port) } })
      : startProcess('npm', ['run', script, '--', '--port', String(port)], { cwd: worktree.dir, env: serverEnv })
  running.push(server)
  const origin = `http://127.0.0.1:${port}`
  let exit
  server.exited.then((value) => (exit = value))
  try {
    const healthy = async () => (await fetch(`${origin}/healthz`)).status === 200
    await waitFor(`${origin}/healthz`, async () => exit || healthy())
    if (exit) throw new Error(`exited with ${JSON.stringify(exit)}`)
  } catch (error) {
    throw new Error(`${worktree.branch} did not start:\n${server.output()}`, { cause: error })
  }
  // Another checker running at the same time can be given the same free port.
  const { pid, services = {} } = await getJson(`${origin}/__bdev_marker`)
  assert.deepEqual(Object.keys(services), messaging ? ['api', 'worker', 'modelStub'] : [])
  const own = new Set((await server.owned()).map((entry) => entry.pid))
  for (const [name, service] of Object.entries({ web: { pid }, ...services })) {
    assert.ok(own.has(service.pid), `${name} is served by a process outside the group started for port ${port}`)
  }
  return { ...worktree, server, port, origin, services, app: origin + basePath }
}

// The messaging app also lists its other processes, which have their own PIDs and checks.
const identity = ({ services, ...marker }) => marker

async function assertStopped({ server, port }, options) {
  const { exit, survivors, processes, ms } = await server.terminate(options)
  assert.deepEqual(survivors, [], 'processes survived')
  assert.ok(exit, 'did not exit')
  assert.ok(exit.signal === 'SIGTERM' || [0, 143].includes(exit.code), `exit ${JSON.stringify(exit)}`)
  assert.equal(await accepts('127.0.0.1', port), false, `port ${port} is still open`)
  return { ...exit, processes, ms }
}

// Works for a browser and for a browser context.
async function openPage(opener, app, path = '') {
  const page = await opener.newPage()
  const sockets = []
  const requests = []
  const failures = []
  let requestFailed = false
  const fail = (text) => {
    requestFailed = true
    failures.push(text)
  }
  page.on('websocket', (socket) => sockets.push(new URL(socket.url())))
  page.on('request', (request) => requests.push(new URL(request.url()).pathname))
  page.on('pageerror', (error) => failures.push(String(error)))
  page.on('requestfailed', (request) => fail(`${request.url()} ${request.failure()?.errorText}`))
  page.on('response', (response) => {
    if (response.status() >= 400) fail(`${response.url()} ${response.status()}`)
  })
  await page.goto(app.app + path)
  // A failed request can leave the page waiting for ever, so it ends the wait.
  await waitFor(`${app.branch} page`, async () => {
    return requestFailed || (await page.locator('[data-testid=page][data-ready=true]').count())
  }).catch((error) => {
    throw new Error(`${error.message}: ${JSON.stringify(failures)}`)
  })
  if (requestFailed) throw new Error(`the page failed to load: ${JSON.stringify(failures)}`)
  return { page, sockets, requests, failures }
}

const running = []
let workspace
let browser
let services
let interrupted = false
const interruption = new AbortController()
let settingUp
let cleaning

// A setup step can create things until it ends, so an interrupted run waits for it and starts no other.
function setUp(step) {
  if (interrupted) throw new Error('interrupted')
  return (settingUp = step())
}

async function stopServer(server) {
  try {
    const left = await server.owned()
    if (!left.length) return
    if (!interrupted) {
      // Reported before the kill, so cleanup never hides a leak.
      console.error('still running at the end', left)
      process.exitCode = 1
    }
    await server.kill()
  } catch (error) {
    server.killGroup()
    throw error
  }
}

async function waitForSetup() {
  const [{ reason }] = await Promise.allSettled([settingUp])
  // Otherwise the end of the run reports it.
  if (interrupted && reason && reason !== interruption.signal.reason) console.error('the setup also failed:', reason)
}

// Runs once, whatever happened before, and one failure does not stop the rest.
const cleanUp = () => (cleaning ??= removeEverything())
async function removeEverything() {
  const notRemoved = [
    ...(await runEach([['the setup step', waitForSetup]])),
    ...(await runEach([
      ['the browser', async () => browser?.close()],
      ...running.map((server) => [`process group ${server.pid}`, () => stopServer(server)]),
    ])),
    ...(await runEach([...(services?.removals() ?? []), ['the temporary folder', async () => workspace?.remove()]])),
  ]
  if (workspace && (await access(workspace.root).then(() => true, () => false))) {
    console.error(`left behind: ${workspace.root}`)
    process.exitCode = 1
  }
  for (const failure of notRemoved) {
    console.error(`NOT REMOVED ${failure}`)
    process.exitCode = 1
  }
  return notRemoved
}

for (const [name, code] of [['SIGINT', 130], ['SIGTERM', 143]]) {
  process.on(name, async () => {
    if (interrupted) process.exit(code)
    interrupted = true
    interruption.abort(new Error('interrupted'))
    console.error('Cleaning up. Another Ctrl-C or SIGTERM exits without it.')
    await cleanUp()
    process.exit(code)
  })
}

try {
  workspace = await setUp(() =>
    createWorkspace(fixtureDir, {
      branches: ['competing'],
      hotEditFile: hotEdit,
      signal: interruption.signal,
      onFolder: (folder) => (workspace = folder),
    }),
  )
  if (messaging) {
    services = messagingServices({ redisUrl: options['redis-url'], postgresUrl: options['postgres-url'] })
    await setUp(() => services.create(workspace.worktrees))
  }
  browser = await setUp(() => chromium.launch({ channel: options.channel, handleSIGINT: false, handleSIGTERM: false }))
  const apps = await Promise.all([start(workspace.worktrees[0], 'PORT'), start(workspace.worktrees[1], 'flag')])

  await check('GET /healthz returns 200 with PORT and with the port flag', () => apps.map(({ port }) => port))

  await check('listens on 127.0.0.1 and no other address', async () => {
    const interfaces = Object.values(networkInterfaces()).flat()
    const usable = interfaces.filter(({ address, scopeid }) => address !== '127.0.0.1' && !scopeid)
    assert.ok(usable.some(({ internal }) => !internal), 'this check needs a non-loopback address')
    const others = usable.map(({ address }) => address)
    let ports = 0
    for (const app of apps) {
      const origins = Object.entries({ web: { url: app.origin }, ...app.services })
      for (const [name, { url }] of origins) {
        const port = Number(new URL(url).port)
        assert.equal(await accepts('127.0.0.1', port), true)
        for (const address of others) {
          assert.equal(await accepts(address, port), false, `${name} is reachable off loopback`)
        }
        ports += 1
      }
    }
    return { ports, otherAddressesTried: others.length }
  })

  const markers = []
  await check('GET /__bdev_marker names the right worktree', async () => {
    for (const app of apps) {
      const marker = await getJson(`${app.origin}/__bdev_marker`)
      markers.push(marker)
      assert.deepEqual(Object.keys(identity(marker)), [
        'branch', 'revision', 'marker', 'pid', 'database', 'redisNamespace', 'queue',
      ])
      assert.equal(marker.branch, app.branch)
      assert.equal(marker.revision, app.revision)
      assert.match(marker.marker, /^wt-[0-9a-f]{12}$/)
      // The other fixtures use none of the three, so anything here is wrong and could be a credential.
      for (const key of messaging ? [] : ['database', 'redisNamespace', 'queue']) {
        assert.equal(marker[key], null, `${key} is set`)
      }
      for (const path of [workspace.root, homedir()]) assert.ok(!JSON.stringify(marker).includes(path), 'holds a path')
      assert.ok((await app.server.owned()).some(({ pid }) => pid === marker.pid), 'PID is outside the process tree')
    }
    assert.notEqual(markers[0].marker, markers[1].marker)
    return markers
  })

  await check('marker follows a branch rename without a restart', async () => {
    await git(apps[1].dir, 'branch', '--move', 'renamed')
    const renamed = await getJson(`${apps[1].origin}/__bdev_marker`)
    await git(apps[1].dir, 'branch', '--move', 'competing')
    assert.deepEqual(identity(renamed), { ...identity(markers[1]), branch: 'renamed' })
  })

  await check('marker follows a new commit without a restart', async () => {
    await git(apps[1].dir, 'commit', '--quiet', '--allow-empty', '--message', 'second')
    apps[1].revision = await git(apps[1].dir, 'rev-parse', 'HEAD')
    assert.notEqual(apps[1].revision, markers[1].revision)
    const committed = await getJson(`${apps[1].origin}/__bdev_marker`)
    assert.deepEqual(identity(committed), { ...identity(markers[1]), revision: apps[1].revision })
  })

  await check('POST /api/writes counts each write once, per worktree', async () => {
    const write = async ({ app }) => (await getJson(`${app}/api/writes`, { method: 'POST' })).count
    const counts = () => Promise.all(apps.map(async ({ app }) => (await getJson(`${app}/api/writes`)).count))
    for (const expected of [1, 2]) assert.equal(await write(apps[0]), expected)
    assert.deepEqual(await counts(), [2, 0])
    assert.equal(await write(apps[1]), 1)
    assert.deepEqual(await counts(), [2, 1])
  })

  const pages = await Promise.all(apps.map((app) => openPage(browser, app)))
  await check('page shows its own branch, revision, marker and source text', async () => {
    for (const [i, { page }] of pages.entries()) {
      assert.equal(await page.getByTestId('branch').textContent(), apps[i].branch)
      assert.equal(await page.getByTestId('revision').textContent(), apps[i].revision)
      assert.equal(await page.getByTestId('marker').textContent(), markers[i].marker)
      assert.equal(await page.getByTestId('hot-edit').textContent(), apps[i].text)
    }
  })

  await check('hot reload and assets use the right server and paths', () => {
    const prefix = assetPrefix || basePath
    for (const [i, { sockets, requests }] of pages.entries()) {
      const { host } = new URL(apps[i].origin)
      const expected = `ws://${host}${hotReload(prefix)}`
      const opened = sockets.map(({ protocol, host, pathname }) => `${protocol}//${host}${pathname}`)
      assert.deepEqual([...new Set(opened)], [expected])
      if (!fixture.startsWith('next')) continue
      const assets = requests.filter((path) => path.includes('/_next/'))
      assert.ok(assets.length, 'no Next.js assets were requested')
      for (const path of assets) assert.ok(path.startsWith(`${prefix}/_next/`), `asset at ${path}`)
    }
    return hotReload(prefix)
  })

  await check('write button increments the same count', async () => {
    await pages[0].page.getByTestId('write').click()
    await pages[0].page.locator('[data-testid=writes]', { hasText: '3' }).waitFor()
    assert.equal((await getJson(`${apps[0].app}/api/writes`)).count, 3)
  })

  await check('an edit appears without a page load, in one worktree only', async () => {
    for (const { page } of pages) await page.evaluate(() => (window.keptAcrossEdit = true))
    const ms = []
    for (const [i, app] of apps.entries()) {
      const { page } = pages[i]
      const other = 1 - i
      const edited = `${app.branch} edit-1`
      const began = performance.now()
      await replaceInFile(app.hotEditPath, app.text, edited)
      await page.getByText(edited, { exact: true }).waitFor()
      ms.push(Math.round(performance.now() - began))
      assert.equal(await pages[other].page.getByTestId('hot-edit').textContent(), apps[other].text)
      // Vite 8.4.6's file watcher drops a change that lands within 50 ms of the previous one.
      await sleep(250)
      await replaceInFile(app.hotEditPath, edited, app.text)
      await page.getByText(app.text, { exact: true }).waitFor()
      for (const { page } of pages) assert.equal(await page.evaluate(() => window.keptAcrossEdit), true)
    }
    return { ms }
  })

  await check('no failed requests or page errors', () => {
    assert.deepEqual(pages.flatMap(({ failures }) => failures), [])
  })

  await check('SIGTERM with a page open ends every process and frees the port', async () => {
    return Promise.all(apps.map((app) => assertStopped(app)))
  })

  await check('write count and marker survive a restart, and the second stop is clean too', async () => {
    const again = await start(workspace.worktrees[0], 'PORT')
    assert.equal((await getJson(`${again.app}/api/writes`)).count, 3)
    const marker = await getJson(`${again.origin}/__bdev_marker`)
    assert.notEqual(marker.pid, markers[0].pid)
    assert.deepEqual(identity(marker), { ...identity(markers[0]), pid: marker.pid })
    return assertStopped(again)
  })

  await check('dev:no-exec stops completely when its process group gets SIGTERM', async () => {
    const grouped = await start(workspace.worktrees[0], 'PORT', { script: 'dev:no-exec' })
    await assertStopped(grouped, { group: true })
    // Reported and not asserted, because it depends on the system shell.
    const rootOnly = await start(workspace.worktrees[0], 'PORT', { script: 'dev:no-exec' })
    const { survivors } = await rootOnly.server.terminate({ timeoutMs: 3000 })
    await rootOnly.server.kill()
    return { leftRunningWhenOnlyNpmIsSignalled: survivors.length }
  })

  if (messaging) {
    const redisUrl = options['redis-url']
    await messagingChecks({ check, start, openPage, browser, worktrees: workspace.worktrees, markers, redisUrl })
  }

  await check('running the fixture leaves the checkout clean', async () => {
    for (const { dir } of workspace.worktrees) assert.equal(await git(dir, 'status', '--porcelain'), '')
  })
} catch (error) {
  if (interrupted) await new Promise(() => {}) // the signal handler ends the process
  process.exitCode = 1
  results.push({ name: 'failed', check: failed, detail: String(error) })
  console.error(`FAIL ${failed}`)
  console.error(error)
  for (const server of running) console.error(server.output())
}

const notRemoved = await cleanUp()
if (options.evidence) {
  const lock = JSON.parse(await readFile(join(fixtureDir, 'package-lock.json'), 'utf8'))
  const framework = fixture.startsWith('next') ? 'next' : 'vite'
  const evidence = {
    fixture,
    ...(messaging ? { database: options['postgres-url'] ? 'postgres' : 'sqlite' } : { basePath, assetPrefix }),
    versions: {
      node: process.version,
      [framework]: lock.packages[`node_modules/${framework}`].version,
      chromium: browser?.version(),
    },
    platform: `${process.platform} ${process.arch}`,
    passed: !process.exitCode,
    results,
    notRemoved,
  }
  await writeFile(options.evidence, `${JSON.stringify(evidence, null, 2)}\n`)
}
// A step that ran out of time can still hold the process open.
if (notRemoved.length) process.exit()
