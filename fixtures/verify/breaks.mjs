// Breaks a copy of a fixture on purpose and requires verify.mjs to fail at the check meant for it.
//   node breaks.mjs --redis-url redis://127.0.0.1:6379 [--redis-url ...] [--only text] [--channel chrome]
// Each Redis server runs one break at a time, so pass up to four to run that many side by side.
import { execFile, spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { once } from 'node:events'
import { copyFile, mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { parseArgs, promisify } from 'node:util'
import { childEnvironment } from './environment.mjs'
import { keysIn, withRedis } from './services.mjs'
import { git } from './workspace.mjs'

// Kept apart from the fixture's own names, so it can be removed by prefix.
const SHARED = `broken_${randomBytes(6).toString('hex')}`

const ISOLATION = 'deletes and jobs in one running worktree change nothing in the other'
const ONE_JOB = 'bug: delete returns 200, the sidebar still shows conversation 42, and one job runs'
const KILLED_WORKER = 'a job that a killed worker had taken runs exactly once after a restart'
const LOOPBACK = 'listens on 127.0.0.1 and no other address'
const API = 'packages/api/server.mjs'
const REDIS = 'packages/shared/redis.mjs'
const SERVICE = 'packages/shared/service.mjs'
const WEB = 'packages/web/server.mjs'
const WORKER = 'packages/worker/server.mjs'
const HOST = "host: '127.0.0.1'"

// Waits for the other worktree's port and sends the browser's hot-reload socket there. Vite would
// refuse the connection, so its token check is off.
const WRONG_SOCKET = `
const { mkdirSync, readFileSync, writeFileSync } = await import('node:fs')
const { basename, join } = await import('node:path')
const ports = join(dir, '..', 'ports')
mkdirSync(ports, { recursive: true })
const mine = basename(dir)
const flag = process.argv.indexOf('--port')
writeFileSync(join(ports, mine), flag < 0 ? process.env.PORT : process.argv[flag + 1])
let clientPort
while (!clientPort) {
  try { clientPort = Number(readFileSync(join(ports, mine === 'main' ? 'competing' : 'main'), 'utf8')) } catch {}
  await new Promise((resolve) => setTimeout(resolve, 20))
}
`

// [name, fixture, [[file, from, to], ...], failing check, text the failure must contain]
const BREAKS = [
  ['shared cache key', 'messaging-app', [[REDIS, '`${namespace}:sidebar:${id}`', `\`${SHARED}:sidebar:\${id}\``]], ISOLATION, /cache/],
  [
    'shared queue key',
    'messaging-app',
    [
      [API, 'redis.lPush(queue,', `redis.lPush('${SHARED}:jobs',`],
      [WORKER, 'const { redisNamespace, queue } = settings', `const { redisNamespace } = settings\nconst queue = '${SHARED}:jobs'`],
    ],
    ISOLATION,
    /changed after a delete/,
  ],
  [
    'job queued twice',
    'messaging-app',
    [[API, '      await redis.lPush(queue,', "      await redis.lPush(queue, JSON.stringify({ id: jobId, userId: user.id, attempt: 1 }))\n      await redis.lPush(queue,"]],
    ONE_JOB,
    /entries put into the queue/,
  ],
  [
    'two job rows',
    'messaging-app',
    [[API, '          [jobId, user.id],\n        ],\n', "          [jobId, user.id],\n        ],\n        [\"insert into jobs (id, user_id, status, attempts, position) values ($1, $2, 'queued', 0, 99)\", [randomUUID(), user.id]],\n"]],
    ONE_JOB,
    /not exactly one finished job/,
  ],
  [
    'model called twice per job',
    'messaging-app',
    [[WORKER, '= await summarize(job)', '= (await summarize(job), await summarize(job))']],
    ONE_JOB,
    /model calls or cost/,
  ],
  [
    'hot-reload socket to the other worktree',
    'vite-app',
    [
      ['vite.config.js', 'const dir = import.meta.dirname\n', `const dir = import.meta.dirname\n${WRONG_SOCKET}`],
      ['vite.config.js', '    strictPort: true,', '    strictPort: true,\n    hmr: { clientPort },'],
      ['vite.config.js', '  server: {', '  legacy: { skipWebSocketTokenCheck: true },\n  server: {'],
    ],
    'hot reload and assets use the right server and paths',
    /ws:\/\/127\.0\.0\.1/,
  ],
  [
    'no hot reload in the second worktree',
    'vite-app',
    [['vite.config.js', "'**/.fixture-data/**'", "dir.endsWith('/competing') ? '**/src/**' : '**/.fixture-data/**'"]],
    'an edit appears without a page load, in one worktree only',
    /competing edit-1/,
  ],
  [
    'writes fail in the second worktree',
    'vite-app',
    [['vite.config.js', 'await recordWrite(dir)]', "await (dir.endsWith('/competing') ? Promise.reject(new Error('broken')) : recordWrite(dir))]"]],
    'POST /api/writes counts each write once, per worktree',
    /POST .* returned 500/,
  ],
  ['web on 0.0.0.0', 'vite-app', [['vite.config.js', HOST, "host: '0.0.0.0'"]], LOOPBACK, /web is reachable/],
  ...['api', 'worker', 'model-stub'].map((name) => [
    `${name} on 0.0.0.0`,
    'messaging-app',
    [[SERVICE, HOST, `host: name === '${name}' ? '0.0.0.0' : '127.0.0.1'`]],
    LOOPBACK,
    new RegExp(`${name === 'model-stub' ? 'modelStub' : name} is reachable`),
  ]),
  [
    'model stub outside the group',
    'messaging-app',
    [[WEB, 'services.modelStub = await markerOf(modelStub)', 'services.modelStub = { ...(await markerOf(modelStub)), pid: 1 }']],
    'setup',
    /modelStub is served by a process outside the group/,
  ],
  [
    'page request fails',
    'messaging-app',
    [[API, "    'GET /api/session': async ({ req }) => ({", "    'GET /api/session': async ({ req }) => Promise.reject(new Error('broken')) ?? ({"]],
    'setup',
    /api\/session 500/,
  ],
  [
    'services outlive the launcher',
    'messaging-app',
    [[SERVICE, "  process.on('disconnect', run)\n", '']],
    'every process exits when the launcher is killed outright',
    /every process to exit/,
  ],
  [
    'jobs of a killed worker are lost',
    'messaging-app',
    [[WORKER, "  while (await redis.lMove(processing, queue, 'LEFT', 'RIGHT'));\n", '']],
    KILLED_WORKER,
    /an empty queue/,
  ],
  [
    'finished job runs again',
    'messaging-app',
    [[WORKER, 'attempts >= job.attempt', 'false']],
    'a finished job that a killed worker left in Redis does not run again',
    /the model was called again/,
  ],
  [
    'two entries queued in one call',
    'messaging-app',
    [[API, "await redis.lPush(queue, JSON.stringify({ id: jobId, userId: user.id, attempt: 1 }))", "await redis.lPush(queue, Array(2).fill(JSON.stringify({ id: jobId, userId: user.id, attempt: 1 })))"]],
    ONE_JOB,
    /entries put into the queue/,
  ],
  [
    'retry is queued twice',
    'messaging-app',
    [[WORKER, 'done.lPush(queue, ', "done.lPush(queue, JSON.stringify({ ...job, attempt: job.attempt + 1 })).lPush(queue, "]],
    'correct fix, committed on a branch: gone, and still gone after a refresh',
    /entries put into the queue/,
  ],
  [
    'late entry queues the retry again',
    'messaging-app',
    [[WORKER, 'attempts > job.attempt', 'false']],
    'a late entry of an earlier attempt does not queue the retry again',
    /entries put into the queue/,
  ],
]

const { values: options } = parseArgs({
  options: {
    'redis-url': { type: 'string', multiple: true, default: [] },
    only: { type: 'string', default: '' },
    channel: { type: 'string' },
  },
})
const redisUrls = options['redis-url'].slice(0, 4)
if (!redisUrls.length) throw new Error('--redis-url is required')
const root = await realpath(await mkdtemp(join(process.env.FIXTURE_TMPDIR ?? tmpdir(), 'bdev-breaks-')))

async function breakAndVerify([name, fixture, edits, failingCheck, message], redisUrl) {
  const source = join(import.meta.dirname, '..', fixture)
  const copy = join(root, name.replaceAll(/\W+/g, '-'))
  for (const file of (await git(source, 'ls-files', '--cached', '--others', '--exclude-standard')).split('\n')) {
    await mkdir(dirname(join(copy, file)), { recursive: true })
    await copyFile(join(source, file), join(copy, file))
  }
  await promisify(execFile)('git', ['init', '--quiet', copy], { env: childEnvironment() })
  for (const [file, from, to] of edits) {
    const text = await readFile(join(copy, file), 'utf8')
    if (text.split(from).length !== 2) throw new Error(`${name}: expected exactly one "${from}" in ${file}`)
    await writeFile(join(copy, file), text.replace(from, () => to))
  }
  const args = ['verify.mjs', fixture, '--fixture-dir', copy]
  if (fixture === 'messaging-app') args.push('--redis-url', redisUrl)
  if (options.channel) args.push('--channel', options.channel)
  const began = performance.now()
  const child = spawn('node', args, { cwd: import.meta.dirname, stdio: ['ignore', 'pipe', 'pipe'], timeout: 300_000 })
  let output = ''
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
  const [code] = await once(child, 'close')
  const failed = /^FAIL (.*)$/m.exec(output)?.[1]
  const report = output.slice(output.indexOf('FAIL '))
  const caught = code === 1 && failed === failingCheck && message.test(report) && !output.includes('NOT REMOVED')
  const seconds = Math.round((performance.now() - began) / 1000)
  console.log(`${caught ? 'ok  ' : 'BAD '} ${name}: exit ${code}, failed at "${failed}" (${seconds} s)`)
  if (!caught) console.log(output)
  return caught
}

const selected = BREAKS.filter(([name]) => name.includes(options.only))
const queue = [...selected]
let caught = 0
try {
  await Promise.all(
    redisUrls.map(async (redisUrl) => {
      for (let next; (next = queue.shift()); ) if (await breakAndVerify(next, redisUrl)) caught += 1
    }),
  )
} finally {
  await rm(root, { recursive: true, force: true })
  for (const redisUrl of redisUrls) {
    await withRedis(redisUrl, async (client) => {
      const keys = await keysIn(client, SHARED)
      if (keys.length) await client.del(keys)
    })
  }
}
console.log(`${caught} of ${selected.length} breaks were caught at the intended check`)
if (!selected.length || caught !== selected.length) process.exitCode = 1
