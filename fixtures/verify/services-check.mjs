// Checks against real servers that a run only removes what it created, and removes all of that.
//   CHECK_REDIS_URL=redis://... CHECK_POSTGRES_URL=postgres://... node --test services-check.mjs
// Use disposable servers that nothing else is using at the same time.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises'
import { connect, createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { after, before, test } from 'node:test'
import { childEnvironment } from './environment.mjs'
import { parseProcesses, waitFor } from './processes.mjs'
import { keysIn, messagingServices, randomName, withPostgres, withRedis } from './services.mjs'
import { withPushes } from './messaging.mjs'
import { createWorkspace } from './workspace.mjs'

const { CHECK_REDIS_URL: redisUrl, CHECK_POSTGRES_URL: postgresUrl, CHECK_CHANNEL: channel } = process.env
if (!redisUrl || !postgresUrl) throw new Error('CHECK_REDIS_URL and CHECK_POSTGRES_URL are required')

const keep = randomName().replace('fixture', 'keep')
const databaseUrl = (name) => Object.assign(new URL(postgresUrl), { pathname: `/${name}` }).href
const keepUrl = databaseUrl(keep)
const worktrees = () => [{ branch: 'main' }, { branch: 'competing' }]
let dir
let workspace

// Someone's real data, in tables and keys with the same names as the fixture's.
const TABLES = ['create table users (id integer primary key, name text)', "insert into users values (1, 'keep me')"]
const marked = (...owners) => [
  ...TABLES,
  'create table fixture_owner (owner text)',
  ...owners.map((owner) => `insert into fixture_owner values ('${owner}')`),
]
const DATABASES = {
  [keep]: TABLES,
  [`${keep}_empty_mark`]: marked(),
  [`${keep}_other_mark`]: marked('someone-else'),
  [`${keep}_two_marks`]: marked(keep, 'someone-else'),
}
const NAMESPACES = {
  [keep]: undefined,
  [`${keep}-empty-mark`]: '',
  [`${keep}-other-mark`]: 'someone-else',
}
const sqliteFile = (name) => join(dir, `${name}.sqlite`)

before(async () => {
  dir = await mkdtemp(join(tmpdir(), 'bdev-fixture-services-'))
  workspace = await createWorkspace(join(import.meta.dirname, '..', 'messaging-app'), {
    branches: [],
    hotEditFile: 'packages/web/src/hot-edit.jsx',
  })
  for (const [name, statements] of Object.entries(DATABASES)) {
    await withPostgres(postgresUrl, (client) => client.query(`create database ${name}`))
    await withPostgres(databaseUrl(name), async (client) => {
      for (const sql of statements) await client.query(sql)
    })
    const sqlite = new DatabaseSync(sqliteFile(name))
    for (const sql of statements) sqlite.exec(sql)
    sqlite.close()
  }
  await withRedis(redisUrl, async (client) => {
    for (const [name, mark] of Object.entries(NAMESPACES)) {
      if (mark !== undefined) await client.set(`${name}:owner`, mark)
      await client.set(`${name}:sidebar:1`, 'keep me')
      await client.lPush(`${name}:jobs`, ['keep me', 'and me'])
    }
  })
})

after(async () => {
  await workspace?.remove()
  for (const name of Object.keys(DATABASES)) {
    await withPostgres(postgresUrl, (client) => client.query(`drop database if exists ${name} with (force)`))
  }
  await withRedis(redisUrl, async (client) => {
    const keys = await client.keys(`${keep}*`)
    if (keys.length) await client.del(keys)
  })
  await rm(dir, { recursive: true, force: true })
})

// All that existed before a test, and every fixture database and key on the servers.
async function everything() {
  const databases = await withPostgres(postgresUrl, async (client) => {
    return (await client.query('select datname from pg_database order by 1')).rows.map(({ datname }) => datname)
  })
  const rows = {}
  for (const name of Object.keys(DATABASES)) {
    await withPostgres(databaseUrl(name), async (client) => {
      const tables = await client.query("select tablename from pg_tables where schemaname = 'public' order by 1")
      for (const { tablename } of tables.rows) {
        rows[`${name}.${tablename}`] = (await client.query(`select * from ${tablename}`)).rows
      }
    })
  }
  const files = {}
  for (const name of (await readdir(dir)).sort()) files[name] = (await readFile(join(dir, name))).toString('base64')
  const redis = await withRedis(redisUrl, async (client) => {
    const entries = {}
    for (const key of [...(await client.keys(`${keep}*`)), ...(await client.keys('fixture_*'))].sort()) {
      entries[key] = (await client.type(key)) === 'list' ? await client.lRange(key, 0, -1) : await client.get(key)
    }
    return entries
  })
  return { databases, rows, files, redis }
}

async function unchanged(body) {
  const before = await everything()
  await body()
  assert.deepEqual(await everything(), before)
}

async function run(command, args, options) {
  // After the limit it gets SIGTERM, on which verify.mjs still cleans up.
  const child = spawn(command, args, { ...options, stdio: ['ignore', 'pipe', 'pipe'], timeout: 300_000 })
  let output = ''
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
  const [code] = await once(child, 'close')
  return { code, output }
}

const hostile = () => ({
  DATABASE_URL: keepUrl,
  SQLITE_PATH: sqliteFile(keep),
  REDIS_URL: redisUrl,
  REDIS_NAMESPACE: keep,
  QUEUE_NAME: `${keep}:jobs`,
  FIXTURE_RUN: keep,
  DELETE_MODE: 'fixed',
  MODEL_FAIL_FIRST: '1',
  API_URL: 'http://127.0.0.1:9',
  WORKER_URL: 'http://127.0.0.1:9',
  MODEL_URL: 'http://127.0.0.1:9',
  PORT: '9',
  API_PORT: '9',
  WORKER_PORT: '9',
  MODEL_PORT: '9',
  PGSSLMODE: 'require',
  PGOPTIONS: '-c default_transaction_read_only=on',
})

async function verify(args, env) {
  const tmp = await mkdtemp(join(tmpdir(), 'bdev-fixture-run-'))
  try {
    const browser = channel ? ['--channel', channel] : []
    const result = await run('node', ['verify.mjs', 'messaging-app', ...browser, ...args], {
      cwd: import.meta.dirname,
      env: { ...process.env, ...env, FIXTURE_TMPDIR: tmp },
    })
    return { ...result, left: await readdir(tmp) }
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
}

for (const [database, args] of [['SQLite', []], ['PostgreSQL', ['--postgres-url', postgresUrl]]]) {
  test(`a full ${database} run leaves existing data alone when the shell points at it`, () =>
    unchanged(async () => {
      const { code, output, left } = await verify(['--redis-url', redisUrl, ...args], hostile())
      assert.equal(code, 0, output)
      assert.deepEqual(left, [])
    }))
}

test('an address in the shell is not used', () =>
  unchanged(async () => {
    const { code, output } = await verify([], hostile())
    assert.equal(code, 1)
    assert.match(output, /needs --redis-url/)
  }))

const PROGRAMS = { api: 'packages/api/server.mjs', worker: 'packages/worker/server.mjs', reset: 'packages/api/reset.mjs' }

// Runs one program of the app directly, without the launcher. A server that starts is stopped again.
async function runProgram(program, env) {
  const child = spawn('node', [PROGRAMS[program]], {
    cwd: workspace.worktrees[0].dir,
    env: childEnvironment({ FIXTURE_RUN: keep, REDIS_URL: redisUrl, MODEL_URL: 'http://127.0.0.1:9', ...env }),
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  const closed = once(child, 'close')
  let output = ''
  let started = false
  const tooLong = setTimeout(() => child.kill('SIGKILL'), 20_000)
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => {
      output += chunk
      if (started || !/^(api|worker) http/m.test(output)) return
      started = true
      setTimeout(() => child.kill('SIGTERM'), 300) // long enough to take a job it should not take
      setTimeout(() => child.kill('SIGKILL'), 3000).unref()
    })
  }
  const [code] = await closed
  clearTimeout(tooLong)
  return { code, output, started }
}

// Accepts connections, passes everything on, and calls `onData` with each request first.
async function redisProxy(onData = () => {}, path) {
  const { hostname, port } = new URL(redisUrl)
  const sockets = new Set()
  const proxy = createServer((socket) => {
    const upstream = connect({ host: hostname, port: Number(port || 6379) })
    for (const end of [socket, upstream]) sockets.add(end.on('error', () => {}))
    socket.on('data', async (chunk) => {
      socket.pause()
      await onData(chunk)
      upstream.write(chunk)
      socket.resume()
    })
    socket.on('close', () => upstream.destroy())
    upstream.pipe(socket)
  }).listen(path ? { path } : { port: 0, host: '127.0.0.1' })
  await once(proxy, 'listening')
  const url = path ? `unix://${encodeURI(path)}` : Object.assign(new URL(redisUrl), { hostname: '127.0.0.1', port: String(proxy.address().port) }).href
  const drop = () => {
    for (const socket of sockets) socket.destroy()
  }
  return { url, drop, close: () => (drop(), proxy.close()) }
}

// Someone else marks the namespace between the check that it is empty and our own mark.
const raceFor = (namespace) =>
  redisProxy(async (chunk) => {
    if (!chunk.includes('\r\nNX\r\n')) return
    await withRedis(redisUrl, (client) => client.set(`${namespace}:owner`, 'someone-else'))
  })

test('the queue check counts through a socket too, and fails at once if it loses its connection', async () => {
  const proxy = await redisProxy(undefined, join(dir, 'my redis.sock'))
  const namespace = `${keep}-pushes`
  const urls = [proxy.url, `${proxy.url}?db=2`]
  try {
    for (const url of urls) {
      const push = () => withRedis(url, (client) => client.lPush(`${namespace}:jobs`, ['one', 'two']))
      await withPushes(url, namespace, 2, push)
      await assert.rejects(withPushes(url, namespace, 0, push), /entries put into the queue/)
    }
    const began = performance.now()
    await assert.rejects(withPushes(proxy.url, namespace, 0, async () => proxy.drop()), /lost the connection/)
    assert.ok(performance.now() - began < 10_000)
  } finally {
    // Also after a failure, and in both databases. The cleanup at the end looks at one only.
    await Promise.allSettled(urls.map((url) => withRedis(url, (client) => client.del(`${namespace}:jobs`))))
    proxy.close()
  }
})

test('api, worker and reset, started directly, refuse data they did not create', async () => {
  const own = { SQLITE_PATH: sqliteFile(`${keep}-own`), REDIS_NAMESPACE: `${keep}-own` }
  // First that they do run on their own data, so that a refusal below is about the data.
  for (const program of ['api', 'worker', 'api']) {
    const { started, output } = await runProgram(program, own)
    assert.ok(started, output)
  }
  const reset = await runProgram('reset', own)
  assert.equal(reset.code, 0, reset.output)

  // A server gets names that do not exist yet, which it must not create. A reset gets its own data.
  const fresh = { SQLITE_PATH: sqliteFile(`${keep}-new`), REDIS_NAMESPACE: `${keep}-new` }
  const cases = [
    ['queue outside the namespace', { QUEUE_NAME: `${keep}:jobs` }, /QUEUE_NAME must start with/],
    ['queue that only shares the first letters', { QUEUE_NAME: `${keep}-newer:jobs` }, /QUEUE_NAME must start with/],
    ...Object.keys(DATABASES).flatMap((name) => [
      [`PostgreSQL ${name}`, { DATABASE_URL: databaseUrl(name) }, new RegExp(`postgres:${name}\\b.* did not create`)],
      [`SQLite ${name}`, { SQLITE_PATH: sqliteFile(name) }, new RegExp(`sqlite:${name}\\b.* did not create`)],
    ]),
    ...Object.keys(NAMESPACES).map((name) => [
      `Redis ${name}`, { REDIS_NAMESPACE: name }, new RegExp(`Redis namespace ${name}\\b.* did not create`),
    ]),
  ]
  const runs = cases.flatMap(([name, env, message]) =>
    Object.keys(PROGRAMS).map((program) => [
      `${program}, ${name}`, program, { ...(program === 'reset' ? own : fresh), ...env }, message,
    ]),
  )
  runs.push(
    ['reset, missing SQLite file', 'reset', { ...own, SQLITE_PATH: fresh.SQLITE_PATH }, /sqlite:.* did not create/],
    ['reset, other owner', 'reset', { ...own, FIXTURE_RUN: 'someone-else' }, /someone-else did not create/],
    ['reset, no Redis address', 'reset', { ...own, REDIS_URL: '' }, /REDIS_URL is required/],
  )
  const accepted = []
  await unchanged(async () => {
    const next = runs.values()
    const lane = async () => {
      for (const [name, program, env, message] of next) {
        const { code, output, started } = await runProgram(program, env)
        if (started || code !== 1 || !message.test(output)) accepted.push(`${name}: exit ${code}, started ${started}`)
      }
    }
    await Promise.all(Array.from({ length: 8 }, lane))
    assert.deepEqual(accepted, [])
  })
})

test('a reset leaves a namespace alone whose name continues with :sidebar', async () => {
  const own = { SQLITE_PATH: sqliteFile(`${keep}-short`), REDIS_NAMESPACE: `${keep}-short` }
  const { started, output } = await runProgram('api', own)
  assert.ok(started, output)
  const nested = `${own.REDIS_NAMESPACE}:sidebar`
  await withRedis(redisUrl, async (client) => {
    await client.set(`${nested}:owner`, 'someone-else')
    await client.set(`${nested}:sidebar:1`, 'keep me')
    await client.lPush(`${nested}:jobs`, 'keep me')
    await client.lPush(`${nested}:jobs:processing`, 'keep me')
  })
  const before = await everything()
  await withRedis(redisUrl, (client) => client.set(`${own.REDIS_NAMESPACE}:sidebar:1`, 'our own cache'))
  const { code, output: report } = await runProgram('reset', own)
  assert.equal(code, 0, report)
  // Our own cache is gone and everything else is the same. Resetting rewrites our database file.
  const { files, ...after } = await everything()
  assert.deepEqual(after, { databases: before.databases, rows: before.rows, redis: before.redis })
})

test('api and worker refuse a namespace that someone else marks first', async () => {
  for (const program of ['api', 'worker']) {
    const namespace = `${keep}-race-${program}`
    const proxy = await raceFor(namespace)
    const before = await everything()
    try {
      const env = { REDIS_URL: proxy.url, REDIS_NAMESPACE: namespace, SQLITE_PATH: sqliteFile(namespace) }
      const { code, output, started } = await runProgram(program, env)
      assert.deepEqual([code, started], [1, false], output)
      assert.match(output, /did not create/)
    } finally {
      proxy.close()
    }
    before.redis[`${namespace}:owner`] = 'someone-else'
    assert.deepEqual(await everything(), before)
  }
})

// Runs the worker to the end at the worst moment of an API start, and the other way round. `moment` is
// a Redis command. All checks come before NX, so by then the second process still expects empty data.
async function startDuring(moment, program, env, otherEnv = {}) {
  const other = program === 'api' ? 'worker' : 'api'
  let result
  const proxy = await redisProxy(async (chunk) => {
    if (!chunk.includes(`\r\n${moment}\r\n`)) return
    result ??= await runProgram(other, { ...env, ...otherEnv })
  })
  try {
    const { code, started, output } = await runProgram(program, { ...env, REDIS_URL: proxy.url })
    assert.ok(result?.started, `the ${other} did not start first: ${result?.output}`)
    return { code, started, output }
  } finally {
    proxy.close()
  }
}

// Settings for data that does not exist yet, except that a PostgreSQL database has to be there.
async function withDatabase(kind, name, use) {
  const env = { REDIS_NAMESPACE: name, SQLITE_PATH: sqliteFile(name) }
  if (kind === 'sqlite') return use(env)
  await withPostgres(postgresUrl, (client) => client.query(`create database ${name}`))
  try {
    await use({ ...env, DATABASE_URL: databaseUrl(name) })
  } finally {
    await withPostgres(postgresUrl, (client) => client.query(`drop database if exists ${name} with (force)`))
  }
}

test('api and worker started by hand at the same moment on empty data both run', async () => {
  const failed = []
  for (const kind of ['sqlite', 'postgres']) {
    for (const program of ['api', 'worker']) {
      for (const moment of ['SCAN', 'NX']) {
        const name = `${keep}_twins_${kind}_${program}_${moment.toLowerCase()}`
        await withDatabase(kind, name, async (env) => {
          const { started, output } = await startDuring(moment, program, env)
          if (!started) failed.push(`${name}: ${/Error: .*|error: .*/.exec(output)?.[0]}`)
        })
      }
    }
  }
  assert.deepEqual(failed, [])
})

test('api and worker refuse a database that someone else fills first', async () => {
  for (const kind of ['sqlite', 'postgres']) {
    for (const program of ['api', 'worker']) {
      const name = `${keep}_filled_${kind}_${program}`
      await withDatabase(kind, name, async (env) => {
        const someoneElse = { FIXTURE_RUN: 'someone-else', REDIS_NAMESPACE: `${name}_other` }
        const { code, started, output } = await startDuring('NX', program, env, someoneElse)
        assert.deepEqual([code, started], [1, false], output)
        assert.match(output, new RegExp(`${kind}:${name}\\b.* did not create`))
      })
    }
  }
})

test('a run refuses a namespace that already holds keys, and does not delete them', async () => {
  const services = messagingServices({ redisUrl, run: `${keep}-used` })
  await withRedis(redisUrl, (client) => client.set(`${keep}-used:main:jobs`, 'keep me'))
  await unchanged(async () => {
    await assert.rejects(services.create(worktrees()), /already holds keys/)
    assert.deepEqual(services.removals(), [])
    assert.deepEqual(await services.remove(), [])
  })
})

test('a run refuses a namespace that someone else marks first', async () => {
  const run = `${keep}-lost`
  const proxy = await raceFor(`${run}:main`)
  const before = await everything()
  try {
    const services = messagingServices({ redisUrl: proxy.url, run })
    await assert.rejects(services.create(worktrees()), /already marked/)
    assert.deepEqual(services.removals(), [])
    assert.deepEqual(await services.remove(), [])
  } finally {
    proxy.close()
  }
  before.redis[`${run}:main:owner`] = 'someone-else'
  assert.deepEqual(await everything(), before)
})

test('pattern characters in a name do not reach other keys', async () => {
  await withRedis(redisUrl, (client) => client.set(`${keep}-other:main:sidebar:1`, 'keep me'))
  await unchanged(async () => {
    const services = messagingServices({ redisUrl, run: `${keep}-*` })
    await services.create(worktrees())
    assert.deepEqual(await services.remove(), [])
  })
})

test('a failure on the second database removes the first and keeps the one that was in the way', () =>
  unchanged(async () => {
    const names = [randomName(), keep]
    const services = messagingServices({ redisUrl, postgresUrl, databaseName: () => names.shift() })
    await assert.rejects(services.create(worktrees()), /already exists/)
    assert.deepEqual(services.removals().map(([what]) => what.split(' ')[0]), ['database', 'Redis'])
    assert.deepEqual(await services.remove(), [])
  }))

// Accepts connections and never answers.
async function silentServer() {
  const sockets = new Set()
  const server = createServer((socket) => sockets.add(socket.on('error', () => {}))).listen(0, '127.0.0.1')
  await once(server, 'listening')
  const close = () => {
    for (const socket of sockets) socket.destroy()
    server.close()
  }
  return { address: `127.0.0.1:${server.address().port}`, close, connections: () => sockets.size }
}

test('an unusable Redis or PostgreSQL address fails in bounded time and leaves nothing', () =>
  unchanged(async () => {
    const silent = await silentServer()
    try {
      const cases = [
        ['redis://127.0.0.1:1', postgresUrl],
        ['redis://no-such-host.invalid:6379', postgresUrl],
        ['redis://192.0.2.1:6379', postgresUrl], // reserved for documentation, never answers
        [`redis://${silent.address}`, postgresUrl],
        ['nonsense', postgresUrl],
        [redisUrl, 'postgres://127.0.0.1:1/postgres'],
        [redisUrl, 'postgres://192.0.2.1/postgres'],
        [redisUrl, `postgres://${silent.address}/postgres`],
        [redisUrl, 'nonsense'],
      ]
      await Promise.all(
        cases.map(async ([redis, postgres]) => {
          const services = messagingServices({ redisUrl: redis, postgresUrl: postgres })
          const began = performance.now()
          await assert.rejects(services.create(worktrees()), `${redis} ${postgres}`)
          assert.deepEqual(await services.remove(), [])
          assert.ok(performance.now() - began < 20_000, `${redis} ${postgres} took too long`)
        }),
      )
    } finally {
      silent.close()
    }
  }))

test('databases are still dropped when Redis goes away, and the keys are reported', () =>
  unchanged(async () => {
    const proxy = await redisProxy()
    const services = messagingServices({ redisUrl: proxy.url, postgresUrl })
    await services.create(worktrees())
    proxy.close()
    const { databases } = await everything()
    assert.equal(databases.filter((name) => name.startsWith('fixture_')).length, 2)
    const failures = await services.remove()
    assert.equal(failures.length, 2)
    for (const [i, branch] of ['main', 'competing'].entries()) {
      assert.ok(failures.some((text) => text.startsWith(`Redis keys ${services.run}:${branch}:*: `)), failures[i])
    }
    await withRedis(redisUrl, async (client) => client.del(await keysIn(client, services.run)))
  }))

test('a run whose Redis is unreachable fails quickly and leaves no database or folder', () =>
  unchanged(async () => {
    const { code, output, left } = await verify(
      ['--redis-url', 'redis://127.0.0.1:1', '--postgres-url', postgresUrl],
      hostile(),
    )
    assert.equal(code, 1)
    assert.match(output, /FAIL setup/)
    assert.doesNotMatch(output, /NOT REMOVED/)
    assert.deepEqual(left, [])
  }))

for (const [signal, exit, moment, ready] of [
  ['SIGINT', 130, 'the setup', /^/],
  ['SIGINT', 130, 'the checks', /^ok   GET \/__bdev_marker/m],
  ['SIGTERM', 143, 'the setup', /^/],
  ['SIGTERM', 143, 'the checks', /^ok   GET \/__bdev_marker/m],
]) {
  test(`${signal} during ${moment} removes everything`, () =>
    unchanged(async () => {
      const tmp = await mkdtemp(join(tmpdir(), 'bdev-fixture-run-'))
      const args = ['verify.mjs', 'messaging-app', '--redis-url', redisUrl, '--postgres-url', postgresUrl]
      if (channel) args.push('--channel', channel)
      const child = spawn('node', args, {
        cwd: import.meta.dirname,
        env: { ...process.env, FIXTURE_TMPDIR: tmp },
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      try {
        let output = ''
        for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
        // Not a time limit of `spawn`: that sends SIGTERM too, and would look like the end we expect.
        const closed = once(child, 'close', { signal: AbortSignal.timeout(300_000) })
        await waitFor(moment, async () => ready.test(output) && (await readdir(tmp)).length)
        child.kill(signal)
        const [code] = await closed
        assert.equal(code, exit, output)
        assert.doesNotMatch(output, /NOT REMOVED/)
        assert.deepEqual(await readdir(tmp), [])
        // Every server of a run has the folder in its command line or was started by one that has.
        const { output: processes } = await run('ps', ['-A', '-o', 'args='])
        assert.ok(!processes.includes(tmp), processes)
      } finally {
        child.kill('SIGKILL')
        await rm(tmp, { recursive: true, force: true })
      }
    }))
}

test('Ctrl-C ends an installation that would take minutes', async () => {
  const tmp = await mkdtemp(join(tmpdir(), 'bdev-fixture-run-'))
  const registry = await silentServer()
  const processes = async () => {
    const args = ['-A', '-o', 'pid=,ppid=,pgid=,lstart=,stat=,command=']
    return parseProcesses((await run('ps', args, { env: { ...process.env, LC_ALL: 'C' } })).output)
  }
  const child = spawn('node', ['verify.mjs', 'vite-app'], {
    cwd: import.meta.dirname,
    env: {
      ...process.env,
      FIXTURE_TMPDIR: tmp,
      npm_config_cache: join(dir, 'empty-npm-cache'),
      npm_config_registry: `http://${registry.address}`,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  let installs = []
  const stillRunning = async () => {
    const keys = new Set((await processes()).map(({ key }) => key))
    return installs.filter(({ key }) => keys.has(key))
  }
  try {
    let output = ''
    for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
    const closed = once(child, 'close')
    await waitFor('both installations', async () => {
      installs = (await processes()).filter(({ ppid, command }) => ppid === child.pid && /npm ci/.test(command))
      return installs.length === 2 && registry.connections() >= 2
    })
    const began = performance.now()
    child.kill('SIGINT')
    const tooLong = setTimeout(() => child.kill('SIGKILL'), 10_000)
    const [code] = await closed
    clearTimeout(tooLong)
    assert.equal(code, 130, `exit ${code} after ${Math.round(performance.now() - began)} ms\n${output}`)
    assert.doesNotMatch(output, /NOT REMOVED/)
    assert.deepEqual(await stillRunning(), [])
    assert.deepEqual(await readdir(tmp), [])
  } finally {
    child.kill('SIGKILL')
    for (const { pid } of await stillRunning()) {
      try {
        process.kill(pid, 'SIGKILL')
      } catch (error) {
        if (error.code !== 'ESRCH') throw error // gone since the look
      }
    }
    registry.close()
    await rm(tmp, { recursive: true, force: true, maxRetries: 5 })
  }
})
