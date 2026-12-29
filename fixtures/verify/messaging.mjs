// Checks that only apply to messaging-app: isolation, the service group, and the delete scenario.
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { connect } from 'node:net'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { isDeepStrictEqual, promisify } from 'node:util'
import { createClient } from '@redis/client'
import { childEnvironment } from './environment.mjs'
import { waitFor } from './processes.mjs'
import { keysIn, withPostgres, withRedis } from './services.mjs'
import { git, replaceInFile } from './workspace.mjs'

const run = promisify(execFile)
const reset = ({ dir, env }) => run('npm', ['run', 'reset'], { cwd: dir, env: childEnvironment(env) })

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

const stop = async ({ server }) => assert.deepEqual((await server.terminate()).survivors, [])
const jobsOf = ({ origin }) => getJson(`${origin}/api/jobs`)
const usageOf = ({ services }) => getJson(`${services.modelStub.url}/v1/usage`)
const deleteConversation = ({ origin }, id) => getJson(`${origin}/api/conversations/${id}`, { method: 'DELETE' })
const withoutId = ({ id, ...job }) => job

// Changes the only job of a stopped app.
async function setJob({ dir, env }, marker, values) {
  const text = 'update jobs set status = $1, attempts = $2, summary = null'
  if (env.DATABASE_URL) return withPostgres(env.DATABASE_URL, (client) => client.query(text, values))
  const db = new DatabaseSync(join(dir, '.fixture-data', `messaging-${marker}.sqlite`))
  try {
    // Plain `?`, because some Node.js 22 releases do not bind numbered parameters by position.
    db.prepare(text.replace(/\$\d+/g, '?')).run(...values)
  } finally {
    db.close()
  }
}

// How many entries a line of MONITOR shows being put into a list. One command can add several.
//   1700000000.123456 [0 127.0.0.1:51234] "LPUSH" "list" "first" "second"
// Other commands that can add entries, such as LMOVE and LINSERT, are not counted.
export function entriesPushed(line, database, list) {
  assert.ok(Number.isInteger(database), `${database} is not the number of a Redis database`)
  // The client is an address, `lua`, or the path of a socket, which can hold spaces.
  const [, number, command] = /^[\d.]+ \[(\d+) [^"]+\] (".*")$/.exec(line) ?? []
  if (Number(number) !== database) return 0
  const [name, key, ...entries] = [...command.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map(([, word]) => word)
  return /^[lr]pushx?$/i.test(name) && key === list ? entries.length : 0
}

// Runs `body` and requires that exactly `expected` entries were put into the queue meanwhile. The
// worker skips a second entry for an attempt, so nothing else would show one. Redis reports every
// command of every client to MONITOR.
export async function withPushes(redisUrl, namespace, expected, body) {
  const queue = `${namespace}:jobs`
  const last = `${namespace}:last-look`
  const client = createClient({ url: redisUrl, socket: { connectTimeout: 5000, reconnectStrategy: false } })
  let lost
  client.on('error', (error) => (lost ??= error))
  const tooLong = setTimeout(() => client.destroy(), 10_000)
  const seen = []
  try {
    await client.connect()
    await client.monitor((line) => seen.push(String(line)))
    clearTimeout(tooLong)
    const result = await body()
    // Everything before this command has been reported once the command itself is.
    await withRedis(redisUrl, (other) => other.exists(last))
    const reported = () => seen.some((line) => line.includes(`"${last}"`))
    await waitFor('the report of Redis', () => reported() || !client.isReady)
    if (!reported()) throw new Error('lost the connection that watches the queue', { cause: lost })
    const database = client.options.database ?? 0
    const pushes = seen.filter((line) => entriesPushed(line, database, queue))
    const entries = pushes.reduce((sum, line) => sum + entriesPushed(line, database, queue), 0)
    assert.equal(entries, expected, `entries put into the queue:\n${pushes.join('\n')}`)
    return result
  } finally {
    clearTimeout(tooLong)
    if (client.isOpen) client.destroy()
  }
}

// What the seed leaves for user 1 after conversation 42 is gone, at the published price.
const COST = 34 * 3 + 3 * 15
const finishedJob = (attempts) => ({
  status: 'done',
  attempts,
  summary: '6 messages remain.',
  input_tokens: 34,
  output_tokens: 3,
  cost_microusd: COST,
})

export async function messagingChecks({ check, start, openPage, browser, worktrees, markers, redisUrl }) {
  const [main, competing] = worktrees
  const redis = (use) => withRedis(redisUrl, use)
  const sidebar = (page) => page.locator('[data-testid^=conversation-]').allTextContents()
  const has42 = (page) => page.getByTestId('conversation-42').count().then(Boolean)
  const ready = (page) => page.locator('[data-testid=page][data-ready=true]').waitFor()

  const queueLengths = ({ env }) =>
    redis(async (client) => {
      const queue = `${env.REDIS_NAMESPACE}:jobs`
      // In one step, because a retry can move the job between two separate reads.
      const [waiting, taken] = await client.multi().lLen(queue).lLen(`${queue}:processing`).exec()
      return { waiting, taken }
    })
  // A job is in one of the two lists until it is finished, and a retry moves it in one step.
  const idle = (app) =>
    waitFor('an empty queue', async () => isDeepStrictEqual(await queueLengths(app), { waiting: 0, taken: 0 }))

  async function assertOneJob(app, attempts) {
    await idle(app)
    assert.deepEqual((await jobsOf(app)).map(withoutId), [finishedJob(attempts)], 'not exactly one finished job')
    const usage = { calls: attempts, failed: attempts - 1, cost_microusd: COST }
    assert.deepEqual(await usageOf(app), usage, 'model calls or cost')
    return usage
  }

  await check('worktrees use the database, Redis namespace and queue they were given', async () => {
    for (const [i, { env }] of worktrees.entries()) {
      assert.equal(markers[i].redisNamespace, env.REDIS_NAMESPACE)
      assert.equal(markers[i].queue, `${env.REDIS_NAMESPACE}:jobs`)
      if (env.DATABASE_URL) {
        const { pathname, password } = new URL(env.DATABASE_URL)
        assert.equal(markers[i].database, `postgres:${pathname.slice(1)}`)
        if (password) assert.equal(JSON.stringify(markers).includes(password), false, 'marker contains a credential')
      }
    }
    assert.notEqual(markers[0].database, markers[1].database)
    assert.equal(/redis:\/\/|postgres(ql)?:\/\//.test(JSON.stringify(markers)), false, 'marker contains a connection string')
  })

  await check('names differ per worktree when none are given', async () => {
    const script = `
      import { readSettings } from '@fixture/shared/settings.mjs'
      const { sqlitePath, redisNamespace, queue } = await readSettings()
      console.log(JSON.stringify([sqlitePath, redisNamespace, queue]))`
    const env = childEnvironment({ REDIS_URL: redisUrl })
    const names = await Promise.all(
      worktrees.map(async ({ dir }) => {
        const { stdout } = await run('node', ['--input-type=module', '--eval', script], { cwd: `${dir}/packages/api`, env })
        return JSON.parse(stdout)
      }),
    )
    for (const [i, name] of names[0].entries()) assert.notEqual(name, names[1][i])
  })

  // Everything a worktree could notice. Redis comes first, because reading the sidebar fills the cache.
  async function observe(app) {
    const stored = await redis(async (client) => {
      const entries = {}
      for (const key of await keysIn(client, app.env.REDIS_NAMESPACE)) {
        entries[key] = (await client.type(key)) === 'list' ? await client.lRange(key, 0, -1) : await client.get(key)
      }
      return entries
    })
    const response = await fetch(`${app.origin}/api/conversations`)
    return {
      stored,
      cache: response.headers.get('x-cache'),
      sidebar: await response.json(),
      jobs: await jobsOf(app),
      usage: await usageOf(app),
    }
  }

  await check('deletes and jobs in one running worktree change nothing in the other', async () => {
    await Promise.all(worktrees.map(reset))
    const env = { DELETE_MODE: 'fixed' }
    const apps = await Promise.all([start(main, 'PORT', { env }), start(competing, 'PORT', { env })])
    const warm = async (app) => {
      await observe(app)
      const state = await observe(app)
      assert.equal(state.cache, 'hit')
      assert.ok(state.stored[`${app.env.REDIS_NAMESPACE}:sidebar:1`], 'the sidebar is not cached in its own namespace')
      return state
    }
    for (const app of apps) assert.equal((await observe(app)).cache, 'miss', 'the cache was filled by someone else')

    const deleted = apps.map(() => [])
    for (const [i, acting] of apps.entries()) {
      const other = apps[1 - i]
      const before = await warm(other)
      await warm(acting)
      // Two in a row, because workers that share a queue by mistake take turns.
      for (const id of [42, 43]) {
        deleted[i].push((await deleteConversation(acting, id)).jobId)
        await waitFor('the job, or a change in the other worktree', async () => {
          const done = (await jobsOf(acting)).filter(({ status }) => status === 'done').map((job) => job.id)
          return deleted[i].every((job) => done.includes(job)) || !isDeepStrictEqual(await observe(other), before)
        })
        assert.deepEqual(await observe(other), before, `${other.branch} changed after a delete in ${acting.branch}`)
      }
      assert.deepEqual((await observe(acting)).sidebar.map(({ id }) => id), [40, 41])
    }

    // And both at the same moment.
    await Promise.all(apps.map(async (app, i) => deleted[i].push((await deleteConversation(app, 40)).jobId)))
    for (const [i, app] of apps.entries()) {
      await waitFor('the jobs of both worktrees', async () => {
        const done = (await jobsOf(app)).filter(({ status }) => status === 'done').map(({ id }) => id)
        return deleted[i].every((job) => done.includes(job))
      })
      assert.deepEqual((await observe(app)).sidebar.map(({ id }) => id), [41])
    }
    await Promise.all(apps.map(stop))
    return { deletesPerWorktree: 3 }
  })

  // Opens conversation 42, deletes it, and reports what the sidebar shows before and after a refresh.
  async function deleteScenario(worktree, env, attempts = 1) {
    await reset(worktree)
    return withPushes(redisUrl, worktree.env.REDIS_NAMESPACE, attempts, () => deleteAndRefresh(worktree, env, attempts))
  }
  async function deleteAndRefresh(worktree, env, attempts) {
    const app = await start(worktree, 'PORT', { env })
    const context = await browser.newContext()
    const { page, failures } = await openPage(context, app, '/conversations/42')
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
    const usage = await assertOneJob(app, attempts)
    return { app, context, page, failures, afterDelete, afterRefresh, usage }
  }
  const finish = async ({ app, context, failures }) => {
    assert.deepEqual(failures, [])
    await context.close()
    await stop(app)
  }

  await check('bug: delete returns 200, the sidebar still shows conversation 42, and one job runs', async () => {
    const result = await deleteScenario(main, {})
    assert.deepEqual([result.afterDelete, result.afterRefresh], [true, true])
    await finish(result)
    return result.usage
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
    // The first model call fails, so the worker has to retry.
    const result = await deleteScenario(competing, { MODEL_FAIL_FIRST: '1' }, 2)
    assert.deepEqual([result.afterDelete, result.afterRefresh], [false, false])

    // Accounts are separate, and one browser session does not change another.
    const { app } = result
    await Promise.all([
      result.page.waitForURL(`${app.origin}/`),
      result.page.waitForEvent('load'),
      result.page.getByRole('combobox').selectOption('2'),
    ])
    await ready(result.page)
    assert.deepEqual(await sidebar(result.page), ['Invoice questions', 'Team photo'])
    const other = await browser.newContext()
    const { page } = await openPage(other, app)
    assert.deepEqual(await sidebar(page), ['Launch checklist', 'Office plants', 'Lunch on Friday'])
    await other.close()
    await finish(result)
    return result.usage
  })

  await check('the four services are separate processes on the same data', async () => {
    const app = await start(main, 'PORT')
    const { services, ...web } = await getJson(`${app.origin}/__bdev_marker`)
    assert.equal(new Set([web, ...Object.values(services)].map(({ pid }) => pid)).size, 4)
    for (const [name, service] of Object.entries(services)) {
      assert.equal((await fetch(`${service.url}/healthz`)).status, 200)
      const data = name === 'modelStub' ? [] : ['database', 'redisNamespace', 'queue']
      for (const key of ['branch', 'revision', 'marker', ...data]) assert.equal(service[key], web[key], `${name} ${key}`)
    }
    await stop(app)
    for (const { url } of Object.values(services)) assert.equal(await isClosed(url), true)
  })

  await check('every process exits when the launcher is killed outright', async () => {
    const app = await start(main, 'PORT')
    const tree = await app.server.owned()
    const launchers = tree.filter(({ command }) => command.endsWith('dev.mjs'))
    assert.equal(launchers.length, 1)
    await app.server.signal(launchers[0].pid, 'SIGKILL')
    // No SIGTERM here, because it would hide a process that does not notice.
    await waitFor('every process to exit', async () => !(await app.server.owned()).length, 10_000)
    return { processes: tree.length }
  })

  await check('a job that a killed worker had taken runs exactly once after a restart', async () => {
    await reset(main)
    const first = await start(main, 'PORT')
    const { pid } = first.services.worker
    await first.server.signal(pid, 'SIGSTOP')
    await deleteConversation(first, 42)
    // Redis hands the job to the stopped worker, which can do nothing with it.
    await waitFor('the worker to take the job', async () => (await queueLengths(first)).taken)
    assert.deepEqual(await queueLengths(first), { waiting: 0, taken: 1 }, 'one delete queued more than one entry')
    assert.equal((await usageOf(first)).calls, 0)
    await first.server.signal(pid, 'SIGKILL')
    await stop(first)
    const second = await start(main, 'PORT')
    const usage = await assertOneJob(second, 1)
    await stop(second)
    return usage
  })

  await check('a finished job that a killed worker left in Redis does not run again', async () => {
    await reset(main)
    const first = await start(main, 'PORT')
    await deleteConversation(first, 42)
    await assertOneJob(first, 1)
    const jobs = await jobsOf(first)
    await stop(first)
    const entry = JSON.stringify({ id: jobs[0].id, userId: 1, attempt: 1 })
    await redis((client) => client.lPush(`${main.env.REDIS_NAMESPACE}:jobs:processing`, entry))
    const second = await start(main, 'PORT')
    await idle(second)
    assert.deepEqual(await jobsOf(second), jobs)
    // The stub counts from zero again after a restart.
    const usage = await usageOf(second)
    assert.deepEqual(usage, { calls: 0, failed: 0, cost_microusd: 0 }, 'the model was called again')
    await stop(second)
    return usage
  })

  await check('a late entry of an earlier attempt does not queue the retry again', async () => {
    await reset(main)
    const first = await start(main, 'PORT')
    await deleteConversation(first, 42)
    await assertOneJob(first, 1)
    const [{ id }] = await jobsOf(first)
    await stop(first)
    // As if two attempts had failed: the third is queued, and an entry of the first turns up again.
    await setJob(main, markers[0].marker, ['retrying', 2])
    const entry = (attempt) => JSON.stringify({ id, userId: 1, attempt })
    await redis((client) => client.lPush(`${main.env.REDIS_NAMESPACE}:jobs`, entry(3)))
    await redis((client) => client.lPush(`${main.env.REDIS_NAMESPACE}:jobs:processing`, entry(1)))
    return withPushes(redisUrl, main.env.REDIS_NAMESPACE, 0, async () => {
      const second = await start(main, 'PORT')
      await idle(second)
      assert.deepEqual((await jobsOf(second)).map(withoutId), [finishedJob(3)])
      const usage = await usageOf(second)
      assert.deepEqual(usage, { calls: 1, failed: 0, cost_microusd: COST }, 'model calls or cost')
      await stop(second)
      return usage
    })
  })
}
