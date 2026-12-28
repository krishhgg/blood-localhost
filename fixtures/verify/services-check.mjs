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
import { keysIn, messagingServices, randomName, withPostgres, withRedis } from './services.mjs'
import { createWorkspace } from './workspace.mjs'

const { CHECK_REDIS_URL: redisUrl, CHECK_POSTGRES_URL: postgresUrl, CHECK_CHANNEL: channel } = process.env
if (!redisUrl || !postgresUrl) throw new Error('CHECK_REDIS_URL and CHECK_POSTGRES_URL are required')

const keep = randomName().replace('fixture', 'keep')
const keepUrl = Object.assign(new URL(postgresUrl), { pathname: `/${keep}` }).href
const worktrees = () => [{ branch: 'main' }, { branch: 'competing' }]
let dir
let workspace

// Someone's real data, in tables and keys with the same names as the fixture's.
const TABLES = ['create table users (id integer primary key, name text)', "insert into users values (1, 'keep me')"]

before(async () => {
  dir = await mkdtemp(join(tmpdir(), 'bdev-fixture-services-'))
  workspace = await createWorkspace(join(import.meta.dirname, '..', 'messaging-app'), {
    branches: [],
    hotEditFile: 'packages/web/src/hot-edit.jsx',
  })
  await withPostgres(postgresUrl, (client) => client.query(`create database ${keep}`))
  await withPostgres(keepUrl, async (client) => {
    for (const sql of TABLES) await client.query(sql)
  })
  const sqlite = new DatabaseSync(join(dir, 'keep.sqlite'))
  for (const sql of TABLES) sqlite.exec(sql)
  sqlite.close()
  await withRedis(redisUrl, async (client) => {
    await client.set(`${keep}:sidebar:1`, 'keep me')
    await client.lPush(`${keep}:jobs`, ['keep me', 'and me'])
  })
})

after(async () => {
  await workspace?.remove()
  await withPostgres(postgresUrl, (client) => client.query(`drop database if exists ${keep}`))
  await withRedis(redisUrl, (client) => client.del([`${keep}:sidebar:1`, `${keep}:jobs`]))
  await rm(dir, { recursive: true, force: true })
})

// All that existed before a test, and every fixture database and key on the servers.
async function everything() {
  return {
    databases: await withPostgres(postgresUrl, async (client) => {
      return (await client.query('select datname from pg_database order by 1')).rows.map(({ datname }) => datname)
    }),
    tables: await withPostgres(keepUrl, async (client) => {
      return (await client.query("select tablename from pg_tables where schemaname = 'public'")).rows
    }),
    users: await withPostgres(keepUrl, async (client) => (await client.query('select * from users')).rows),
    sqlite: (await readFile(join(dir, 'keep.sqlite'))).toString('base64'),
    files: (await readdir(dir)).sort(),
    redis: await withRedis(redisUrl, async (client) => [
      await client.get(`${keep}:sidebar:1`),
      await client.lRange(`${keep}:jobs`, 0, -1),
      await keysIn(client, keep),
      (await client.keys('fixture_*')).sort(),
    ]),
  }
}

async function unchanged(body) {
  const before = await everything()
  await body()
  assert.deepEqual(await everything(), before)
}

async function run(command, args, options) {
  const child = spawn(command, args, { ...options, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
  const [code] = await once(child, 'close')
  return { code, output }
}

const hostile = () => ({
  DATABASE_URL: keepUrl,
  SQLITE_PATH: join(dir, 'keep.sqlite'),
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

test('the app and its reset refuse data they did not create', () =>
  unchanged(async () => {
    const [{ dir: cwd }] = workspace.worktrees
    const own = { FIXTURE_RUN: keep, REDIS_URL: redisUrl, REDIS_NAMESPACE: `${keep}-own` }
    const refused = async (command, env, message) => {
      const { code, output } = await run(...command, { cwd, env: childEnvironment({ ...own, ...env }) })
      assert.notEqual(code, 0, output)
      assert.match(output, message)
    }
    const reset = ['npm', ['run', 'reset']]
    const api = ['node', ['packages/api/server.mjs']]
    const sqlite = join(dir, 'keep.sqlite')
    await refused(reset, { DATABASE_URL: keepUrl }, /refusing to reset postgres:keep_/)
    await refused(api, { DATABASE_URL: keepUrl }, /did not create/)
    await refused(reset, { SQLITE_PATH: sqlite }, /refusing to reset sqlite:keep/)
    await refused(api, { SQLITE_PATH: sqlite }, /did not create/)
    await refused(reset, { SQLITE_PATH: join(dir, 'missing.sqlite') }, /ENOENT/)
    await refused(reset, { QUEUE_NAME: `${keep}:jobs` }, /refusing to reset the queue/)
    await refused(reset, { REDIS_URL: '' }, /REDIS_URL is required/)
    // Its own database this time, so that only the namespace is wrong.
    await refused(api, { REDIS_NAMESPACE: keep }, /holds keys that this fixture did not create/)
    await refused(reset, { REDIS_NAMESPACE: keep }, /refusing to reset the Redis namespace/)
    await refused(reset, { FIXTURE_RUN: 'someone-else' }, /someone-else did not create/)
  }))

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
  return { address: `127.0.0.1:${server.address().port}`, close }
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
    const { hostname, port } = new URL(redisUrl)
    const sockets = new Set()
    const proxy = createServer((socket) => {
      const upstream = connect({ host: hostname, port: Number(port || 6379) })
      for (const end of [socket, upstream]) sockets.add(end.on('error', () => {}))
      socket.pipe(upstream).pipe(socket)
    }).listen(0, '127.0.0.1')
    await once(proxy, 'listening')
    const through = new URL(redisUrl)
    through.hostname = '127.0.0.1'
    through.port = String(proxy.address().port)
    const services = messagingServices({ redisUrl: through.href, postgresUrl })
    await services.create(worktrees())
    for (const socket of sockets) socket.destroy()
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
