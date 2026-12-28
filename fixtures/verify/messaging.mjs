// Checks that only apply to messaging-app: isolation, the service group, and the delete scenario.
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { connect } from 'node:net'
import { promisify } from 'node:util'
import pg from 'pg'
import { waitFor } from './processes.mjs'
import { git, replaceInFile } from './workspace.mjs'

const run = promisify(execFile)
const reset = ({ dir, env }) => run('npm', ['run', 'reset'], { cwd: dir, env: { ...process.env, ...env } })

// SQLite and Redis names isolate themselves. PostgreSQL needs one database per worktree.
export async function messagingEnvironments(worktrees, postgresUrl) {
  const databases = []
  const admin = postgresUrl && new pg.Client({ connectionString: postgresUrl })
  if (admin) {
    await admin.connect()
    for (const worktree of worktrees) {
      const name = `fixture_${randomBytes(6).toString('hex')}`
      await admin.query(`create database ${name}`)
      databases.push(name)
      const url = new URL(postgresUrl)
      url.pathname = `/${name}`
      worktree.env = { DATABASE_URL: url.href }
    }
  }
  return {
    async remove() {
      await Promise.all(worktrees.map(reset)) // clears this run's Redis keys
      for (const name of databases) await admin.query(`drop database ${name} with (force)`)
      await admin?.end()
    },
  }
}

async function getJson(url, init) {
  const response = await fetch(url, init)
  assert.ok(response.ok, `${init?.method ?? 'GET'} ${url} returned ${response.status}`)
  return response.json()
}

const isClosed = (url) =>
  new Promise((resolve) => {
    const { hostname: host, port } = new URL(url)
    const socket = connect({ host, port })
    socket.on('connect', () => (socket.destroy(), resolve(false))).on('error', () => resolve(true))
  })

// What the seed leaves for user 1 after conversation 42 is gone.
const EXPECTED_JOB = {
  status: 'done',
  attempts: 2,
  summary: '6 messages remain.',
  input_tokens: 34,
  output_tokens: 3,
  cost_microusd: 34 * 3 + 3 * 15,
}

export async function messagingChecks({ check, start, browser, worktrees, markers }) {
  const [main, competing] = worktrees
  const sidebar = (page) => page.locator('[data-testid^=conversation-]').allTextContents()
  const has42 = (page) => page.getByTestId('conversation-42').count().then(Boolean)
  const ready = (page) => page.locator('[data-testid=page][data-ready=true]').waitFor()

  await check('worktrees use different databases, Redis namespaces and queues', () => {
    for (const key of ['database', 'redisNamespace', 'queue']) assert.notEqual(markers[0][key], markers[1][key])
    const text = JSON.stringify(markers)
    for (const { env } of worktrees) {
      const password = env?.DATABASE_URL && new URL(env.DATABASE_URL).password
      if (password) assert.equal(text.includes(password), false, 'marker contains a credential')
    }
    assert.equal(/redis:\/\/|postgres:\/\//.test(text), false, 'marker contains a connection string')
  })

  // Opens conversation 42, deletes it, and reports what the sidebar shows before and after a refresh.
  async function deleteScenario(worktree, env) {
    await reset(worktree)
    const app = await start(worktree, 'PORT', { env })
    const context = await browser.newContext()
    const page = await context.newPage()
    await page.goto(`${app.origin}/conversations/42`)
    await ready(page)
    assert.equal(await has42(page), true)
    const [response] = await Promise.all([
      page.waitForResponse((candidate) => candidate.request().method() === 'DELETE'),
      page.getByTestId('delete').click(),
    ])
    assert.equal(response.status(), 200)
    // The page closes the conversation in the same update that shows the new list.
    await page.getByTestId('conversation').waitFor({ state: 'detached' })
    const afterDelete = await has42(page)
    await page.goto(app.origin)
    await ready(page)
    const afterRefresh = await has42(page)
    // The row is really gone in every mode. Only the cached list is wrong.
    assert.equal((await fetch(`${app.origin}/api/conversations/42`)).status, 404)
    const [job] = await waitFor('the summary job', async () => {
      const jobs = await getJson(`${app.origin}/api/jobs`)
      return jobs[0]?.status === 'done' && jobs
    })
    return { app, context, page, afterDelete, afterRefresh, job }
  }
  const finish = async ({ app, context }) => {
    await context.close()
    assert.deepEqual((await app.server.terminate()).survivors, [])
  }

  await check('bug: delete returns 200 and the sidebar still shows conversation 42', async () => {
    const result = await deleteScenario(main, {})
    assert.deepEqual([result.afterDelete, result.afterRefresh], [true, true])
    assert.equal(result.job.attempts, 1)
    await finish(result)
  })

  await check('cosmetic fix: hidden in the tab, back after a refresh', async () => {
    const result = await deleteScenario(main, { DELETE_MODE: 'cosmetic' })
    assert.deepEqual([result.afterDelete, result.afterRefresh], [false, true])
    await finish(result)
  })

  await check('correct fix, committed on a branch: gone, and still gone after a refresh', async () => {
    const config = `${competing.dir}/fixture.config.json`
    await replaceInFile(config, '"bug"', '"fixed"')
    await git(competing.dir, 'commit', '--quiet', '--all', '--message', 'fix delete')
    const result = await deleteScenario(competing, { MODEL_FAIL_FIRST: '1' })
    assert.deepEqual([result.afterDelete, result.afterRefresh], [false, false])

    // The first model call failed, so the worker retried. The cost is the published price.
    const { job, app } = result
    const { id, ...measured } = job
    assert.deepEqual(measured, EXPECTED_JOB)

    // Accounts are separate, and one browser session does not change another.
    await Promise.all([
      result.page.waitForURL(`${app.origin}/`),
      result.page.waitForEvent('load'),
      result.page.getByRole('combobox').selectOption('2'),
    ])
    await ready(result.page)
    assert.deepEqual(await sidebar(result.page), ['Invoice questions', 'Team photo'])
    const other = await browser.newContext()
    const page = await other.newPage()
    await page.goto(app.origin)
    await ready(page)
    assert.deepEqual(await sidebar(page), ['Launch checklist', 'Office plants', 'Lunch on Friday'])
    await other.close()
    await finish(result)
    return measured
  })

  await check('web, API and worker are separate processes on the same data', async () => {
    const app = await start(main, 'PORT')
    const marker = await getJson(`${app.origin}/__bdev_marker`)
    const services = Object.values(marker.services)
    assert.equal(new Set([marker.pid, ...services.map(({ pid }) => pid)]).size, 3)
    const tree = await app.server.owned()
    for (const service of services) {
      assert.equal((await fetch(`${service.url}/healthz`)).status, 200)
      assert.ok(tree.some(({ pid }) => pid === service.pid), `${JSON.stringify(service)} is not in ${JSON.stringify(tree)}`)
      for (const key of ['branch', 'revision', 'marker', 'database', 'redisNamespace', 'queue']) {
        assert.equal(service[key], marker[key])
      }
    }
    const { survivors } = await app.server.terminate()
    assert.deepEqual(survivors, [])
    for (const { url } of services) assert.equal(await isClosed(url), true)
  })

  await check('services exit when the launcher is killed outright', async () => {
    const app = await start(main, 'PORT')
    const tree = await app.server.owned()
    const launcher = tree.find(({ command }) => command.endsWith('dev.mjs'))
    process.kill(launcher.pid, 'SIGKILL')
    const { survivors } = await app.server.terminate()
    assert.deepEqual(survivors, [])
    return { processes: tree.length }
  })

  await check('a job survives a killed worker', async () => {
    await reset(main)
    // Stop the worker's process, queue a job, kill it, and let the next start finish the job.
    const first = await start(main, 'PORT')
    const { services } = await getJson(`${first.origin}/__bdev_marker`)
    process.kill(services.worker.pid, 'SIGSTOP')
    await getJson(`${first.origin}/api/conversations/42`, { method: 'DELETE' })
    process.kill(services.worker.pid, 'SIGKILL')
    assert.deepEqual((await first.server.terminate()).survivors, [])
    const second = await start(main, 'PORT')
    await waitFor('the recovered job', async () => (await getJson(`${second.origin}/api/jobs`))[0].status === 'done')
    assert.deepEqual((await second.server.terminate()).survivors, [])
  })
}
