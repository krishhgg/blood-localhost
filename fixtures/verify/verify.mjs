// Runs the shared fixture contract against a real dev server and a real Chromium.
//   node verify.mjs vite-app
//   node verify.mjs next-app/16.5 --base-path /app --asset-prefix /cdn --evidence out.json
import assert from 'node:assert/strict'
import { access, readFile, writeFile } from 'node:fs/promises'
import { connect } from 'node:net'
import { networkInterfaces } from 'node:os'
import { join } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { parseArgs } from 'node:util'
import { chromium } from 'playwright'
import { freePort, startProcess, waitFor } from './processes.mjs'
import { createWorkspace, git, replaceInFile } from './workspace.mjs'

const HOT_EDIT = {
  'vite-app': 'src/hot-edit.jsx',
  'next-app/16.0': 'app/hot-edit.jsx',
  'next-app/16.5': 'app/hot-edit.jsx',
}

const { values: options, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    'base-path': { type: 'string', default: '' },
    'asset-prefix': { type: 'string', default: '' },
    channel: { type: 'string' },
    evidence: { type: 'string' },
  },
})
const [fixture] = positionals
if (!HOT_EDIT[fixture]) throw new Error(`usage: verify.mjs <${Object.keys(HOT_EDIT).join('|')}>`)
const basePath = options['base-path']
const assetPrefix = options['asset-prefix']

const results = []
async function check(name, body) {
  const detail = await body()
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

const env = { ...process.env, NEXT_TELEMETRY_DISABLED: '1', BASE_PATH: basePath, ASSET_PREFIX: assetPrefix }
delete env.PORT

async function start(worktree, portFrom) {
  const port = await freePort()
  const server =
    portFrom === 'PORT'
      ? startProcess('npm', ['run', 'dev'], { cwd: worktree.dir, env: { ...env, PORT: String(port) } })
      : startProcess('npm', ['run', 'dev', '--', '--port', String(port)], { cwd: worktree.dir, env })
  running.push(server)
  const origin = `http://127.0.0.1:${port}`
  try {
    await waitFor(`${origin}/healthz`, async () => (await fetch(`${origin}/healthz`)).status === 200)
  } catch (error) {
    throw new Error(`${worktree.branch} did not start:\n${server.output()}`, { cause: error })
  }
  return { ...worktree, server, port, origin, app: origin + basePath }
}

async function openPage(browser, app) {
  const page = await browser.newPage()
  const sockets = []
  const failures = []
  page.on('websocket', (socket) => sockets.push(new URL(socket.url()).pathname))
  page.on('pageerror', (error) => failures.push(String(error)))
  page.on('requestfailed', (request) => failures.push(`${request.url()} ${request.failure()?.errorText}`))
  page.on('response', (response) => {
    if (response.status() >= 400) failures.push(`${response.url()} ${response.status()}`)
  })
  await page.goto(app.app || '/')
  await page.locator('[data-testid=page][data-ready=true]').waitFor()
  return { page, sockets, failures }
}

const running = []
let workspace
let browser
try {
  const fixtureDir = join(import.meta.dirname, '..', fixture)
  workspace = await createWorkspace(fixtureDir, { branches: ['competing'], hotEditFile: HOT_EDIT[fixture] })
  browser = await chromium.launch({ channel: options.channel })
  const apps = await Promise.all([start(workspace.worktrees[0], 'PORT'), start(workspace.worktrees[1], 'flag')])

  await check('GET /healthz returns 200 with PORT and with the port flag', () => apps.map(({ port }) => port))

  await check('listens on 127.0.0.1 and no other address', async () => {
    const others = Object.values(networkInterfaces())
      .flat()
      .filter(({ address, scopeid }) => address !== '127.0.0.1' && !scopeid)
      .map(({ address }) => address)
    for (const { port } of apps) {
      assert.equal(await accepts('127.0.0.1', port), true)
      for (const address of others) assert.equal(await accepts(address, port), false, 'reachable off loopback')
    }
    return { otherAddressesTried: others.length }
  })

  const markers = []
  await check('GET /__bdev_marker names the right worktree', async () => {
    for (const app of apps) {
      const marker = await getJson(`${app.origin}/__bdev_marker`)
      markers.push(marker)
      assert.deepEqual(Object.keys(marker), [
        'branch', 'revision', 'marker', 'pid', 'database', 'redisNamespace', 'queue',
      ])
      assert.equal(marker.branch, app.branch)
      assert.equal(marker.revision, app.revision)
      assert.ok((await app.server.tree()).some(({ pid }) => pid === marker.pid), 'PID is outside the process tree')
    }
    assert.notEqual(markers[0].marker, markers[1].marker)
    return markers
  })

  await check('marker follows a branch rename without a restart', async () => {
    await git(apps[1].dir, 'branch', '--move', 'renamed')
    assert.equal((await getJson(`${apps[1].origin}/__bdev_marker`)).branch, 'renamed')
    await git(apps[1].dir, 'branch', '--move', 'competing')
  })

  await check('POST /api/writes counts each write once, per worktree', async () => {
    const url = `${apps[0].app}/api/writes`
    for (const expected of [1, 2]) assert.equal((await getJson(url, { method: 'POST' })).count, expected)
    assert.equal((await getJson(url)).count, 2)
    assert.equal((await getJson(`${apps[1].app}/api/writes`)).count, 0)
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

  await check('write button increments the same count', async () => {
    await pages[0].page.getByTestId('write').click()
    await pages[0].page.locator('[data-testid=writes]', { hasText: '3' }).waitFor()
    assert.equal((await getJson(`${apps[0].app}/api/writes`)).count, 3)
  })

  await check('an edit appears without a page load, in one worktree only', async () => {
    for (const { page } of pages) await page.evaluate(() => (window.keptAcrossEdit = true))
    const edited = `${apps[0].branch} edit-1`
    const began = performance.now()
    await replaceInFile(apps[0].hotEditPath, apps[0].text, edited)
    await pages[0].page.getByText(edited, { exact: true }).waitFor()
    const ms = Math.round(performance.now() - began)
    for (const { page } of pages) assert.equal(await page.evaluate(() => window.keptAcrossEdit), true)
    assert.equal(await pages[1].page.getByTestId('hot-edit').textContent(), apps[1].text)
    // Vite 8.4.6's file watcher drops a change that lands within 50 ms of the previous one.
    await sleep(250)
    await replaceInFile(apps[0].hotEditPath, edited, apps[0].text)
    await pages[0].page.getByText(apps[0].text, { exact: true }).waitFor()
    return { ms, hotReloadPath: [...new Set(pages[0].sockets)] }
  })

  await check('no failed requests or page errors', () => {
    assert.deepEqual(pages.flatMap(({ failures }) => failures), [])
  })

  await check('SIGTERM with a page open ends every process and frees the port', async () => {
    const stops = await Promise.all(apps.map(({ server }) => server.terminate()))
    for (const [i, { exit, survivors }] of stops.entries()) {
      assert.deepEqual(survivors, [])
      assert.ok(exit, 'did not exit')
      assert.ok(exit.signal === 'SIGTERM' || [0, 143].includes(exit.code), `exit ${JSON.stringify(exit)}`)
      assert.equal(await accepts('127.0.0.1', apps[i].port), false)
    }
    return stops.map(({ exit, processes, ms }) => ({ ...exit, processes, ms }))
  })

  await check('write count survives a restart', async () => {
    const again = await start(workspace.worktrees[0], 'PORT')
    assert.equal((await getJson(`${again.app}/api/writes`)).count, 3)
    assert.notEqual((await getJson(`${again.origin}/__bdev_marker`)).pid, markers[0].pid)
    assert.deepEqual((await again.server.terminate()).survivors, [])
  })

  await check('running the fixture leaves the checkout clean', async () => {
    for (const { dir } of workspace.worktrees) assert.equal(await git(dir, 'status', '--porcelain'), '')
  })
} catch (error) {
  process.exitCode = 1
  results.push({ name: 'failed', detail: String(error) })
  console.error('FAIL', error)
  for (const server of running) console.error(server.output())
} finally {
  await browser?.close()
  for (const server of running) server.kill()
  await workspace?.remove()
}

if (workspace) {
  assert.ok(await access(workspace.root).then(() => false, () => true), 'workspace was not removed')
}
if (options.evidence) {
  const lock = JSON.parse(await readFile(join(import.meta.dirname, '..', fixture, 'package-lock.json'), 'utf8'))
  const framework = fixture.startsWith('next') ? 'next' : 'vite'
  const evidence = {
    fixture,
    basePath,
    assetPrefix,
    versions: {
      node: process.version,
      [framework]: lock.packages[`node_modules/${framework}`].version,
      chromium: browser?.version(),
    },
    platform: `${process.platform} ${process.arch}`,
    passed: !process.exitCode,
    results,
  }
  await writeFile(options.evidence, `${JSON.stringify(evidence, null, 2)}\n`)
}
