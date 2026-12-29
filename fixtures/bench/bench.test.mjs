import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { cpus } from 'node:os'
import { after, before, test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { chromium } from 'playwright'
import { direct } from './adapters/direct.mjs'
import { inTurn } from './commands.mjs'
import { ownTicks, startMonitor } from './monitor.mjs'
import { killTagged, taggedProcesses } from './processes.mjs'
import { measureAll, reasonsInvalid, reasonsToWait, RULES, shuffler, spread } from './rules.mjs'
import { runScenario } from './scenario.mjs'
import { median, p95 } from './stats.mjs'
import { summarize } from './summary.mjs'

const options = { fixture: 'vite-app', warm: 1, edits: 1, 'idle-seconds': 1 }
const rules = { ...RULES, file_event_ms: 1000 } // these tests are not about this machine

let browser
before(async () => (browser = await chromium.launch({ channel: process.env.BENCH_CHANNEL })))
after(() => browser.close())

// A made-up machine. `change(second)` says what differs from a quiet one in each second of the run.
const QUIET = { seconds: 1, own_cpu: 0.05, others_cpu: 0.02, memory_available_mb: 50_000, swapped_mb: 0 }
const fakeMonitor = (change = () => ({})) => ({
  readings: Array(10).fill(QUIET),
  next: () => delay(10),
  between(from, to) {
    const list = []
    for (let at = from + 1000; at <= to; at += 1000) list.push({ ...QUIET, at, ...change(list.length) })
    return list
  },
})

async function bench(adapter, overrides = {}) {
  const records = []
  const result = await runScenario({
    adapter, browser, count: 2, mode: 'awake', options, rules, monitor: fakeMonitor(), emit: (record) => records.push(record), ...overrides,
  })
  assert.deepEqual(await taggedProcesses(result.run), [], 'the run left processes behind')
  return { result, records }
}

// The direct adapter with one thing broken.
const broken = (change) => ({
  ...direct,
  async setup(context) {
    const tool = await direct.setup(context)
    return { ...tool, ...change(tool) }
  },
})

test('median and p95', () => {
  assert.equal(median([3, 1, 2]), 2)
  assert.equal(median([4, 1, 3, 2]), 2.5)
  const oneToHundred = Array.from({ length: 100 }, (_, i) => 100 - i)
  assert.equal(p95(oneToHundred), 95)
  assert.equal(p95([5, 9, 7]), 9)
})

// A run of 30 seconds with one reading per second. `change(second)` is what differs from a quiet machine.
const judge = (change = () => ({}), more = {}) =>
  reasonsInvalid({
    readings: Array.from({ length: 30 }, (_, i) => ({ ...QUIET, at: (i + 1) * 1000, ...change(i) })),
    from: 0, to: 30_500, fileEvents: { before: 0.2, after: 0.3 }, ...more,
  })

test('made-up readings: a quiet run is valid, also right at every limit', () => {
  assert.deepEqual(judge(), [])
  assert.deepEqual(judge(() => ({ others_cpu: 0.25 })), [])
  assert.deepEqual(judge((i) => (i < 5 ? { others_cpu: 0.5 } : {})), [])
  assert.deepEqual(judge(() => ({ memory_available_mb: 12 * 1024 })), [])
  assert.deepEqual(judge((i) => (i === 3 ? { swapped_mb: 25 } : {})), [])
  assert.deepEqual(judge(undefined, { fileEvents: { before: 5, after: 5 } }), [])
})

test('made-up readings: each limit makes a run invalid by itself', () => {
  const only = (reasons, pattern) => {
    assert.equal(reasons.length, 1, JSON.stringify(reasons))
    assert.match(reasons[0], pattern)
  }
  only(judge(() => ({ others_cpu: 0.26 })), /26% of the CPU on average/)
  only(judge((i) => (i >= 10 && i < 15 ? { others_cpu: 0.6 } : {})), /60% of the CPU for 5 seconds/)
  only(judge((i) => (i >= 25 ? { others_cpu: 0.6 } : {})), /60% of the CPU for 5 seconds/) // at the very end
  only(judge((i) => (i === 7 ? { memory_available_mb: 12_287 } : {})), /12287 MB of memory/)
  only(judge(() => ({ swapped_mb: 1 })), /swapped 30 MB/)
  only(judge(undefined, { fileEvents: { before: 0.2, after: 5.1 } }), /5.1 ms to report a changed file after/)
})

test('made-up readings: a run that nobody watched is invalid', () => {
  assert.match(judge(undefined, { readings: [] })[0], /no reading for 30.5 seconds/)
  assert.match(judge(undefined, { to: 34_000 })[0], /no reading for 4.0 seconds/) // the monitor died
  const hole = [1, 2, 3, 7, 8].map((second) => ({ ...QUIET, at: second * 1000 }))
  assert.match(judge(undefined, { readings: hole, to: 8000 })[0], /no reading for 4.0 seconds/)
})

test('the CPU that a tool itself uses never makes its run invalid', () => {
  assert.deepEqual(judge(() => ({ own_cpu: 0.95 })), [])
})

test('a run waits until ten readings in a row are fine on average', () => {
  const busy = { ...QUIET, others_cpu: 0.9 }
  assert.deepEqual(reasonsToWait(Array(9).fill(QUIET)), ['too few readings'])
  assert.deepEqual(reasonsToWait([...Array(50).fill(busy), ...Array(10).fill(QUIET)]), [])
  assert.match(reasonsToWait([...Array(7).fill(QUIET), ...Array(3).fill(busy)])[0], /28% of the CPU/)
  assert.match(reasonsToWait([...Array(9).fill(QUIET), { ...QUIET, memory_available_mb: 16_383 }])[0], /16383 MB/)
})

test('invalid runs are repeated in place, valid failures are not, and five repeats are the limit', async () => {
  const cells = ['a', 'b'].map((tool) => ({ tool, worktrees: 1, mode: 'awake' }))
  const three = { ...RULES, valid_runs: 3 }
  const attempts = []
  const script = (answer) => async (place) => {
    attempts.push(place)
    return answer(place)
  }
  // `a` needs three attempts in round 2. `b` always fails on a quiet machine.
  const end = await measureAll({
    cells, rules: three,
    attempt: script(({ tool, round, attempt }) => ({ status: tool === 'b' ? 'failed' : 'passed', valid: !(tool === 'a' && round === 2 && attempt < 3) })),
  })
  assert.deepEqual(end, { complete: true })
  assert.deepEqual(attempts.filter(({ tool }) => tool === 'a').map(({ round, attempt }) => [round, attempt]), [[1, 1], [2, 1], [2, 2], [2, 3], [3, 1]])
  const second = attempts.findIndex(({ tool, round }) => tool === 'a' && round === 2)
  assert.deepEqual(attempts.slice(second, second + 3).map(({ tool }) => tool), ['a', 'a', 'a'])
  assert.equal(attempts.filter(({ tool }) => tool === 'b').length, 3)

  attempts.length = 0
  const never = await measureAll({ cells, rules: three, attempt: script(() => ({ valid: false })) })
  assert.equal(never.complete, false)
  assert.match(never.reason, /invalid 6 times in round 1/)
  assert.equal(attempts.length, 6)

  attempts.length = 0
  const stopped = await measureAll({ cells, rules: three, attempt: script(() => ({ valid: false, stop: 'Ctrl-C' })) })
  assert.deepEqual([stopped, attempts.length], [{ complete: false, reason: 'Ctrl-C' }, 1])
})

test('the order is the same for the same seed, differs between rounds and loses no cell', () => {
  const cells = [1, 2, 3, 4, 5, 6, 7, 8]
  const rounds = (seed) => {
    const shuffle = shuffler(seed)
    return Array.from({ length: 10 }, () => shuffle(cells))
  }
  assert.deepEqual(rounds(1), rounds(1))
  assert.notDeepEqual(rounds(1), rounds(2))
  assert.equal(new Set(rounds(1).map(String)).size, 10)
  for (const order of rounds(1)) assert.deepEqual([...order].sort(), cells)
})

test('the likely range of a median', () => {
  const ten = [10, 9, 8, 7, 6, 5, 4, 3, 2, 1]
  assert.deepEqual(spread(ten), { n: 10, median: 5.5, min: 1, max: 10, low: 2, high: 9 })
  assert.deepEqual([spread([1, 2, 3, 4, 5, 6]).low, spread([1, 2, 3, 4, 5, 6]).high], [1, 6])
  assert.equal(spread([1, 2, 3, 4, 5]).low, null) // five runs are too few to say
})

test('CPU of processes that ended is counted once', () => {
  const table = (...entries) => new Map(entries.map(([pid, ppid, ticks, own = true]) => [`${pid} 0`, { pid, ppid, ticks, own }]))
  // 3 ended and its parent 2 waited for it, so its 50 ticks and 5 new ones moved to 2.
  assert.equal(ownTicks(table([1, 0, 10], [2, 1, 20], [3, 2, 50]), table([1, 0, 10], [2, 1, 75])), 5)
  // 3 had been handed to a process that is not ours, which has its ticks now.
  assert.equal(ownTicks(table([1, 0, 10], [3, 9, 50]), table([1, 0, 12])), 2)
  // 2 and 3 ended, and 1 waited for 2.
  assert.equal(ownTicks(table([1, 0, 10], [2, 1, 20], [3, 2, 50]), table([1, 0, 83])), 3)
  assert.equal(ownTicks(table([1, 0, 10], [7, 0, 5, false]), table([1, 0, 14], [7, 0, 500, false])), 4)
})

test('the real monitor tells detached processes of the session from everyone else', async () => {
  // Both burn one core and lose their parent at once. Only one carries the mark.
  const burn = `const end = Date.now() + 6000; while (Date.now() < end);`
  const start = async (env) => {
    const child = spawn('sh', ['-c', '"$0" -e "$1" & ', process.execPath, burn], {
      detached: true, stdio: 'ignore', env: { PATH: process.env.PATH, BENCH_TAG: 'burner', ...env },
    })
    await once(child, 'exit')
  }
  await start({ BENCH_SESSION: 'ours' })
  await start({ BENCH_SESSION: 'other' })
  const monitor = startMonitor('ours')
  try {
    for (let i = 0; i < 4; i++) await monitor.next()
    const { readings } = monitor
    assert.ok(readings.length >= 3)
    const cores = cpus().length
    const used = median(readings.map(({ own_cpu }) => own_cpu)) * cores
    assert.ok(used > 0.5 && used < 1.7, `ours used ${used} cores`)
    assert.ok(median(readings.map(({ others_cpu }) => others_cpu)) * cores > 0.5)
  } finally {
    monitor.stop()
    await killTagged('burner')
  }
})

test('the summary uses valid runs that passed and shows all others', () => {
  const about = { tool: 'direct', fixture: 'vite-app', worktrees: 1, mode: 'awake' }
  const run = (id, more) => ({ type: 'run', run: id, ...about, round: 1, attempt: 1, status: 'passed', valid: true, invalid_because: [], restarts: 0, problems: [], ...more })
  const sample = (id, value) => ({ type: 'sample', run: id, ...about, metric: 'warm_ms', value })
  const records = [
    { type: 'session', trial: false },
    sample('a', 10), sample('a', 11), sample('a', 90), run('a'),
    sample('b', 9999), run('b', { valid: false, invalid_because: ['too busy'] }),
    sample('c', 8888), run('c', { status: 'failed' }),
  ]
  const { rows, outcomes, invalid, notAResult } = summarize(records)
  // One run counts once, with its median.
  assert.deepEqual(rows, [{ ...about, metric: 'warm_ms', n: 1, median: 11, min: 11, max: 11, low: null, high: null, samples: 3, p95: null }])
  assert.deepEqual([outcomes[0].valid, outcomes[0].invalid], [{ passed: 1, failed: 1 }, { passed: 1 }])
  assert.deepEqual(invalid.map(({ because }) => because), [['too busy']])
  assert.match(notAResult, /did not end/)
  assert.equal(summarize([...records, { type: 'end', complete: true }]).notAResult, null)
  assert.equal(summarize([...records, { type: 'end', complete: false, reason: 'x' }]).notAResult, 'x')
  assert.match(summarize([{ type: 'session', trial: true }, { type: 'end', complete: true }]).notAResult, /trial/)
})

test('an ordinary run passes and tells the workload from the tool', async () => {
  const { result, records } = await bench(direct)
  assert.equal(result.status, 'passed', result.reason)
  assert.deepEqual([result.valid, result.invalid_because, result.restarts], [true, [], 0])
  const idle = records.find(({ type, phase }) => type === 'processes' && phase === 'idle')
  assert.equal(idle.supervisor.processes, 0)
  assert.ok(idle.workload.processes >= 2 && idle.workload.memory_mb > 10, JSON.stringify(idle))
})

test('a page from the wrong branch fails the run', async () => {
  // Both servers run, but the second worktree is given the address of the first.
  let first
  const { result, records } = await bench(broken((tool) => ({
    async start(worktree) {
      const url = await tool.start(worktree)
      return (first ??= url)
    },
  })))
  assert.equal(result.status, 'wrong-branch')
  assert.equal(result.failed_in, 'start')
  assert.match(result.reason, /expected {"branch":"wt2".*got {"branch":"wt1"/)
  assert.ok(!records.some(({ metric }) => metric === 'warm_ms'), 'the run went on')
})

test('processes that outlive teardown fail the run and are then removed', async () => {
  const { result } = await bench(broken(() => ({ teardown: async () => {} })))
  assert.equal(result.status, 'failed')
  assert.equal(result.failed_in, 'teardown')
  assert.match(result.reason, /left running: 0 supervisor, [2-9]\d* workload/)
})

test('a sleep that stops nothing fails the run', async () => {
  const lazy = { ...broken(() => ({ sleep: async () => {} })), unsupported: {} }
  const { result } = await bench(lazy, { mode: 'sleep' })
  assert.equal(result.status, 'failed')
  assert.match(result.reason, /never asleep/)
})

test('a run on a machine that gets busy is cut short, recorded and invalid', async () => {
  const { result, records } = await bench(direct, { monitor: fakeMonitor(() => ({ others_cpu: 0.8 })) })
  assert.deepEqual([result.status, result.valid], ['cut-short', false])
  assert.match(result.invalid_because.join(), /80% of the CPU/)
  assert.equal(records.at(-1).run, result.run)
})

test('a tool that fails on a quiet machine has a valid run', async () => {
  const { result } = await bench(broken(() => ({ start: async () => { throw new Error('no') } })))
  assert.deepEqual([result.status, result.valid], ['failed', true])
})

test('a machine that never gets quiet, and a preparation that fails, are not held against the tool', async () => {
  const busy = { ...fakeMonitor(), readings: Array(10).fill({ ...QUIET, others_cpu: 0.9 }) }
  const waited = await bench(direct, { monitor: busy, rules: { ...rules, max_wait_minutes: 0.001 } })
  assert.deepEqual([waited.result.status, waited.result.valid], ['not-measured', false])
  assert.match(waited.result.stop, /not quiet/)
  const unprepared = await bench(direct, { options: { ...options, fixture: 'no-such-app' } })
  assert.equal(unprepared.result.status, 'not-measured')
  assert.ok(unprepared.result.stop)
})

test('a missing ability is recorded and not run', async () => {
  const { result, records } = await bench(direct, { mode: 'sleep' })
  assert.equal(result.status, 'unsupported')
  assert.equal(records.length, 1)
})

test('variables from the shell do not reach the dev server', async () => {
  let seen
  const watching = { ...direct, setup: (context) => ((seen = context.env), direct.setup(context)) }
  process.env.DATABASE_URL = 'postgres://127.0.0.1:9/real'
  try {
    const { result } = await bench(watching)
    assert.equal(result.status, 'passed', result.reason)
  } finally {
    delete process.env.DATABASE_URL
  }
  assert.ok(seen.PATH && seen.BENCH_TAG)
  assert.equal('DATABASE_URL' in seen, false)
})

test('one failed cleanup step does not stop the others', async () => {
  const done = []
  const steps = [() => done.push(1), async () => { throw new Error('broken') }, () => done.push(3)]
  await assert.rejects(inTurn(steps), /broken/)
  assert.deepEqual(done, [1, 3])
})
