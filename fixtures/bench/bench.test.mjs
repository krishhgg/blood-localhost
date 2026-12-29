import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { getEventListeners, once } from 'node:events'
import { existsSync } from 'node:fs'
import fs, { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { syncBuiltinESMExports } from 'node:module'
import { createServer } from 'node:net'
import { cpus, tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, before, test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { chromium } from 'playwright'
import { direct } from './adapters/direct.mjs'
import { pwt } from './adapters/pwt.mjs'
import { bin, inTurn, run } from './commands.mjs'
import { ownTicks, startMonitor } from './monitor.mjs'
import { killTagged, taggedProcesses } from './processes.mjs'
import { chanceOfSplit, measureAll, reasonsInvalid, reasonsToStop, reasonsToWait, RULES, shuffler, spread, TRIAL } from './rules.mjs'
import { runScenario } from './scenario.mjs'
import { claim, failedRuns, historyOf, reasonsNotToResume, resumeFile, unrecorded } from './session.mjs'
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
  const left = await taggedProcesses(result.run)
  await killTagged(result.run) // they would keep this file from ending
  assert.deepEqual(left, [], 'the run left processes behind')
  return { result, records }
}

const teardownTimes = (records) => records.filter(({ metric }) => metric === 'teardown_ms')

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
  assert.deepEqual(judge((i) => (i < 4 ? { others_cpu: 0.6 } : {})), []) // a burst of 4 seconds
  assert.deepEqual(judge(() => ({ memory_available_mb: 12 * 1024 })), [])
  assert.deepEqual(judge((i) => (i === 3 ? { swapped_mb: 25 } : {})), [])
  assert.deepEqual(judge(undefined, { fileEvents: { before: 5, after: 5 } }), [])
  const hole = [1, 2, 5, 6].map((second) => ({ ...QUIET, at: second * 1000 }))
  assert.deepEqual(judge(undefined, { readings: hole, to: 9000 }), []) // 3 seconds without a reading, twice
  assert.match(judge(undefined, { readings: hole, to: 9001 })[0], /no reading/)
})

test('made-up readings: only what cannot get better again cuts a run short', () => {
  const stops = (change) => reasonsToStop(Array.from({ length: 12 }, (_, i) => ({ ...QUIET, ...change(i) })))
  assert.deepEqual(stops(() => ({ others_cpu: 0.4 })), []) // the average can still fall
  assert.deepEqual(stops((i) => (i < 4 ? { others_cpu: 0.6 } : {})), [])
  assert.match(stops((i) => (i < 5 ? { others_cpu: 0.6 } : {})).join(), /^others used 60% of the CPU for 5 seconds$/)
  assert.deepEqual(stops((i) => (i === 4 ? { memory_available_mb: 12_288 } : {})), [])
  assert.match(stops((i) => (i === 4 ? { memory_available_mb: 12_287 } : {})).join(), /^only 12287 MB/)
  assert.deepEqual(stops((i) => (i === 4 ? { swapped_mb: 25 } : {})), [])
  assert.match(stops((i) => (i === 4 ? { swapped_mb: 26 } : {})).join(), /^the machine swapped 26 MB$/)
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
  only(judge(undefined, { networkChanges: 1 }), /network of the machine changed, and Chromium dropped 1 request$/)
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
  const limit = { ...QUIET, others_cpu: 0.25, memory_available_mb: 16_384 }
  assert.deepEqual(reasonsToWait(Array(10).fill(limit)), [])
  assert.match(reasonsToWait([...Array(9).fill(limit), { ...limit, others_cpu: 0.26 }])[0], /of the CPU/)
})

const two = ['a', 'b'].map((tool) => ({ tool, worktrees: 1, mode: 'awake' }))
const threeRounds = { ...RULES, valid_runs: 3 }

// Runs a plan with made-up answers and keeps what was asked for.
async function plan(answer, more = {}) {
  const log = []
  const end = await measureAll({
    cells: two, rules: threeRounds, ...more,
    async attempt(place, { afterInvalid }) {
      const result = { type: 'run', status: 'passed', ...place, ...answer(place, log.length) }
      log.push({ ...result, afterInvalid })
      return result
    },
  })
  return { end, log }
}

test('an invalid run waits for a new quiet moment and is repeated, a valid failure is not', async () => {
  // `a` needs three attempts in round 2. `b` always fails on a quiet machine.
  const { end, log } = await plan(({ tool, round, attempt }) => ({
    status: tool === 'b' ? 'failed' : 'passed', valid: !(tool === 'a' && round === 2 && attempt < 3),
  }))
  assert.deepEqual(end, { complete: true })
  const a = log.filter(({ tool }) => tool === 'a')
  assert.deepEqual(a.map(({ round, attempt }) => [round, attempt]), [[1, 1], [2, 1], [2, 2], [2, 3], [3, 1]])
  assert.deepEqual(a.map(({ afterInvalid }) => afterInvalid), [false, false, true, true, false])
  assert.equal(log.filter(({ tool }) => tool === 'b').length, 3)
})

test('after five invalid runs in a row a cell goes to the end of its round', async () => {
  const { tool: first } = (await plan(() => ({ valid: true }))).log[0]
  const second = first === 'a' ? 'b' : 'a'
  const { end, log } = await plan(({ tool, round, attempt }) => ({ valid: !(tool === first && round === 1 && attempt <= 7) }))
  assert.deepEqual(end, { complete: true })
  const round = log.filter((run) => run.round === 1).map(({ tool }) => tool)
  assert.deepEqual(round, [...Array(5).fill(first), second, ...Array(3).fill(first)])
  assert.deepEqual(log.filter((run) => run.round === 1 && run.tool === first).map(({ attempt }) => attempt), [1, 2, 3, 4, 5, 6, 7, 8])
})

test('no run starts after the time limit, and Ctrl-C ends the plan', async () => {
  const late = await plan(() => ({ valid: true }), { deadline: Date.now() - 1 })
  assert.deepEqual([late.end, late.log.length], [{ complete: false, reason: 'not finished within 24 hours' }, 0])
  const stopped = await plan(() => ({ valid: false, stop: 'Ctrl-C' }))
  assert.deepEqual([stopped.end, stopped.log.length], [{ complete: false, reason: 'Ctrl-C' }, 1])
  // While a run finishes: no other run starts, and the plan does not end as complete after the last one.
  const { log } = await plan(() => ({ valid: true }))
  for (const last of [1, log.length]) {
    const abort = new AbortController()
    let runs = 0
    const attempt = () => (++runs === last && abort.abort(new Error('Ctrl-C')), { valid: true })
    const { end } = await plan(attempt, { signal: abort.signal })
    assert.deepEqual([end, runs], [{ complete: false, reason: 'Ctrl-C' }, last])
  }
})

test('a plan that is interrupted anywhere goes on exactly as if it had not been', async () => {
  const spoiled = ({ tool, round, attempt }) => ({ valid: (tool.charCodeAt(0) + round * 3 + attempt) % 4 === 0 })
  const whole = (await plan(spoiled)).log
  assert.ok(whole.length > 12)
  for (let cut = 0; cut <= whole.length; cut++) {
    const { end, log } = await plan(spoiled, { history: whole.slice(0, cut) })
    assert.deepEqual(end, { complete: true })
    assert.deepEqual(log, whole.slice(cut))
  }
  await assert.rejects(plan(spoiled, { history: whole.slice(1) }), /do not follow this plan/)
})

test('a measurement continues only with the same code, rules, versions and machine', async () => {
  const session = { type: 'session', pid: 0, trial: false, machine: { cores: 4 }, versions: { node: '1', direct: undefined }, rules: { ...RULES }, options: {}, rules_commit: 'c', code: { bench: 'x' } }
  const records = JSON.parse(JSON.stringify([session, { type: 'run', run: 'a', status: 'passed' }]))
  assert.deepEqual(reasonsNotToResume(records, { ...session, id: 'new', started: 'later' }), [])
  for (const [name, value] of Object.entries({
    trial: true, machine: { cores: 8 }, versions: { node: '2' }, rules: { ...RULES, valid_runs: 9 }, options: { warm: 1 }, rules_commit: 'd', code: { bench: 'y' },
  })) {
    assert.deepEqual(reasonsNotToResume(records, { ...session, [name]: value }), [`${name} is different`])
  }
  assert.deepEqual(reasonsNotToResume([...records, { type: 'end', complete: false }], session), [])
  assert.match(reasonsNotToResume([...records, { type: 'end', complete: true }], session)[0], /is complete/)
  assert.match(reasonsNotToResume([], session)[0], /does not begin/)
  assert.deepEqual(historyOf([...records, { type: 'run', status: 'not-measured' }, { type: 'run', status: 'unsupported' }, { type: 'sample' }]), [records[1]])
})

test('what a tool cannot do is recorded once, also in a continued measurement', () => {
  const [one, eight] = [1, 8].map((worktrees) => ({ tool: 'a', worktrees, mode: 'sleep' }))
  const record = { type: 'run', status: 'unsupported', ...one }
  assert.deepEqual(unrecorded([one, eight], []), [one, eight])
  assert.deepEqual(unrecorded([one, eight], [record]), [eight])
  for (const other of [{ tool: 'b' }, { mode: 'awake' }, { status: 'passed' }]) {
    assert.deepEqual(unrecorded([one], [{ ...record, ...other }]), [one])
  }
})

test('half a line from a crash is cut off, and nothing else', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  try {
    const file = join(dir, 'raw.jsonl')
    const session = { type: 'session', pid: 0, trial: true, machine: { cores: 4 } }
    const whole = `${JSON.stringify(session)}\n{"b":"ü"}\n`
    await writeFile(file, `${whole}{"c":`)
    assert.deepEqual(resumeFile(file, session), { records: [session, { b: 'ü' }], cut: 5 })
    assert.equal(await readFile(file, 'utf8'), whole)
    assert.equal(resumeFile(file, session).cut, 0)
  } finally {
    await rm(dir, { recursive: true })
  }
})

test('a file that cannot be continued stays as it is, to the byte', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  const other = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)', 'run.mjs'], { stdio: 'ignore' })
  try {
    await once(other, 'spawn')
    const file = join(dir, 'raw.jsonl')
    const session = JSON.stringify({ type: 'session', pid: other.pid, trial: true })
    const channel = process.env.BENCH_CHANNEL ? ['--channel', process.env.BENCH_CHANNEL] : []
    for (const [text, reason] of [
      ['{"a":1}\n{"b":2}', /does not begin with a session/],
      ['{"only":"line"}', /does not begin with a session/],
      [`${session}\n{"type":"sam`, /it is still running/],
      [`${session}\n{"type":"end","complete":true}\n{"ha`, /the measurement is complete/],
    ]) {
      await writeFile(file, text)
      const child = spawn(process.execPath, ['run.mjs', '--trial', ...channel, '--resume', file], {
        cwd: import.meta.dirname, stdio: ['ignore', 'ignore', 'pipe'], timeout: 60_000,
      })
      let errors = ''
      child.stderr.on('data', (chunk) => (errors += chunk))
      assert.equal((await once(child, 'close'))[0], 1, errors)
      assert.match(errors, reason)
      assert.equal(await readFile(file, 'utf8'), text)
    }
  } finally {
    other.kill()
    await rm(dir, { recursive: true })
  }
})

test('nothing on the machine cuts a trial short, and its limits survive the raw file', () => {
  const trial = { ...RULES, ...TRIAL }
  const worst = Array(12).fill({ ...QUIET, others_cpu: 1, memory_available_mb: 0, swapped_mb: 50_000 })
  assert.deepEqual([reasonsToStop(worst, trial, 100), reasonsToWait(worst, trial)], [[], []])
  assert.equal(reasonsToStop(worst, RULES, 1).length, 4)
  assert.deepEqual(JSON.parse(JSON.stringify(trial)), trial)
})

test('a tool that lost clearly more runs than the others is named', () => {
  assert.ok(Math.abs(chanceOfSplit(3, 4, 1, 4) - 0.4857) < 0.001) // Fisher's tea
  assert.equal(chanceOfSplit(0, 10, 0, 20), 1)
  const runs = (tool, valid, invalid, mode = 'awake') => [
    ...Array(valid).fill({ type: 'run', tool, mode, valid: true, status: 'passed' }),
    ...Array(invalid).fill({ type: 'run', tool, mode, valid: false, status: 'cut-short' }),
  ]
  const unsupported = { type: 'run', tool: 'a', mode: 'sleep', valid: true, status: 'unsupported' }
  const named = (records) => summarize([unsupported, ...records]).selection.filter(({ clearlyMore }) => clearlyMore).map(({ tool }) => tool)
  assert.deepEqual(named([...runs('a', 20, 2), ...runs('b', 20, 3), ...runs('c', 20, 20)]), ['c'])
  assert.deepEqual(named([...runs('a', 20, 5), ...runs('b', 20, 3), ...runs('c', 20, 7)]), [])
  assert.deepEqual(named([...runs('a', 20, 2), ...runs('b', 20, 3), ...runs('c', 20, 2), ...runs('c', 20, 60, 'sleep')]), [])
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
  const [ours, burner] = [randomUUID(), randomUUID()] // this test can run twice at the same time
  // Both burn one core and lose their parent at once. Only one carries the mark.
  const burn = `const end = Date.now() + 6000; while (Date.now() < end);`
  const start = async (env) => {
    const child = spawn('sh', ['-c', '"$0" -e "$1" & ', process.execPath, burn], {
      detached: true, stdio: 'ignore', env: { PATH: process.env.PATH, BENCH_TAG: burner, ...env },
    })
    await once(child, 'exit')
  }
  await start({ BENCH_SESSION: ours })
  await start({ BENCH_SESSION: 'other' })
  const monitor = startMonitor(ours)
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
    await killTagged(burner)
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
  const continued = [...records, { type: 'end', complete: false, reason: 'x' }, { type: 'resume' }, sample('lost', 1)]
  assert.match(summarize(continued).notAResult, /did not end/)
  assert.deepEqual([summarize(continued).resumed, summarize(continued).unfinished], [1, 1])
  assert.equal(summarize([...continued, { type: 'end', complete: true }]).notAResult, null)
  assert.match(summarize([{ type: 'session', trial: true }, { type: 'end', complete: true }]).notAResult, /trial/)
})

test('an ordinary run passes and tells the workload from the tool', async () => {
  const { result, records } = await bench(direct)
  assert.equal(result.status, 'passed', result.reason)
  assert.deepEqual([result.valid, result.invalid_because, result.restarts], [true, [], 0])
  const idle = records.find(({ type, phase }) => type === 'processes' && phase === 'idle')
  assert.equal(idle.supervisor.processes, 0)
  assert.ok(idle.workload.processes >= 2 && idle.workload.memory_mb > 10, JSON.stringify(idle))
  assert.equal(teardownTimes(records).length, 1)
})

test('a page from the wrong branch fails the run', async () => {
  // Both servers run, but the second worktree is given the address of the first.
  let first
  const { result, records } = await bench(broken((tool) => ({
    async url(worktree) {
      const url = await tool.url(worktree)
      return (first ??= url)
    },
  })))
  assert.equal(result.status, 'wrong-branch')
  assert.equal(result.failed_in, 'start')
  assert.match(result.reason, /expected {"branch":"wt2".*got {"branch":"wt1"/)
  assert.ok(!records.some(({ metric }) => metric === 'warm_ms'), 'the run went on')
})

test('processes that outlive teardown fail the run and are then removed', async () => {
  const { result, records } = await bench(broken(() => ({ teardown: async () => {} })))
  assert.equal(result.status, 'failed')
  assert.equal(result.failed_in, 'teardown')
  assert.match(result.reason, /left running: 0 supervisor, [2-9]\d* workload/)
  assert.deepEqual(teardownTimes(records), [])
})

test('the teardown time does not contain the wait for processes that end a little later', async () => {
  let stopped
  const { result, records } = await bench(broken((tool) => ({
    teardown: async () => void (stopped = delay(1000).then(() => tool.teardown())),
  })), { count: 1 })
  await stopped
  assert.equal(result.status, 'passed', result.reason)
  const [{ value }] = teardownTimes(records)
  assert.ok(value < 500, `${value} ms`)
})

// Makes the next readings of the process table fail.
function unreadable(t) {
  const { mock } = t.mock.method(fs, 'readdir')
  syncBuiltinESMExports()
  t.after(() => {
    mock.restore()
    syncBuiltinESMExports()
  })
  return (times) => {
    for (let i = 0; i < times; i++) mock.mockImplementationOnce(() => Promise.reject(new Error('no /proc')), mock.callCount() + i)
  }
}

test('a process table that cannot be read once: the servers are still removed, and the run is repeated', async (t) => {
  const failNext = unreadable(t)
  // `bench` checks that nothing is left.
  const { result, records } = await bench(broken(() => ({ teardown: async () => failNext(1) })), { count: 1 })
  assert.deepEqual([result.status, result.valid, result.stop], ['cut-short', false, undefined])
  assert.deepEqual(result.invalid_because, ['process table: no /proc'])
  assert.deepEqual(result.problems.map(({ text }) => text), ['process table: no /proc'])
  assert.equal(historyOf([{ type: 'run', ...result }]).length, 1, '--resume would lose count')
  assert.deepEqual(teardownTimes(records), [])
})

test('a cleanup that cannot read the process table either is reported', async (t) => {
  const failNext = unreadable(t)
  const { result, records } = await bench(broken((tool) => ({
    async teardown(failed) {
      await tool.teardown(failed)
      failNext(2)
    },
  })), { count: 1 })
  assert.deepEqual([result.status, result.valid], ['cut-short', false])
  assert.deepEqual(result.problems.map(({ text }) => text), ['process table: no /proc', 'kill: no /proc'])
  assert.deepEqual(teardownTimes(records), [])
})

test('a run that had failed keeps its result if the process table cannot be read', async (t) => {
  const failNext = unreadable(t)
  const { result } = await bench(broken(() => ({
    async teardown(failed) {
      failed(new Error('no'))
      failNext(1)
    },
  })), { count: 1 })
  assert.deepEqual([result.status, result.valid, result.reason], ['failed', true, 'teardown: no'])
  assert.deepEqual(result.problems.map(({ text }) => text), ['teardown: no', 'process table: no /proc'])
})

test('Ctrl-C before the end of teardown means not measured, whatever the teardown then does', async () => {
  for (const dies of [true, false]) {
    const abort = new AbortController()
    const { result, records } = await bench(broken((tool) => ({
      async teardown() {
        abort.abort(new Error('Ctrl-C'))
        // The terminal sends the signal to the command of the tool too.
        if (dies) await run('sh', ['-c', 'kill -INT $$'])
        await tool.teardown()
      },
    })), { count: 1, signal: abort.signal })
    assert.deepEqual([result.status, result.valid, result.stop, result.failed_in], ['not-measured', false, 'Ctrl-C', 'teardown'])
    assert.deepEqual(historyOf([{ type: 'run', ...result }]), [], '--resume would keep it')
    assert.deepEqual(teardownTimes(records), [])
    const problems = result.problems.map(({ text }) => text).join('\n')
    if (dies) assert.match(problems, /failed \(SIGINT\)[^]*left running: 0 supervisor, [1-9]\d* workload/)
    else assert.equal(problems, '')
  }
})

test('Ctrl-C while a leftover is waited for does not hide it', async () => {
  const abort = new AbortController()
  const teardown = async () => void setTimeout(() => abort.abort(new Error('Ctrl-C')), 1000)
  const { result, records } = await bench(broken(() => ({ teardown })), { count: 1, signal: abort.signal })
  assert.deepEqual([result.status, result.stop], ['not-measured', 'Ctrl-C'])
  assert.match(result.problems.map(({ text }) => text).join(), /left running/)
  assert.deepEqual(teardownTimes(records), [])
})

test('Ctrl-C while a process is waited for leaves no teardown time, also if that process then ends by itself', async () => {
  const abort = new AbortController()
  let stopped
  const { result, records } = await bench(broken((tool) => ({
    async teardown() {
      setTimeout(() => abort.abort(new Error('Ctrl-C')), 300)
      stopped = delay(1000).then(() => tool.teardown())
    },
  })), { count: 1, signal: abort.signal })
  await stopped
  assert.deepEqual([result.status, result.stop, result.problems], ['not-measured', 'Ctrl-C', []])
  assert.deepEqual(teardownTimes(records), [])
})

test('a teardown with a failed step leaves no time behind', async () => {
  const { result, records } = await bench(broken((tool) => ({
    async teardown(failed) {
      await tool.teardown(failed)
      failed('no') // not even an Error
    },
  })), { count: 1 })
  assert.deepEqual([result.status, result.reason], ['failed', 'teardown: no'])
  assert.deepEqual(teardownTimes(records), [])
})

test('a step of the teardown that failed before Ctrl-C stays a failure', async () => {
  const abort = new AbortController()
  const { result, records } = await bench(broken((tool) => ({
    async teardown(failed) {
      await inTurn([() => Promise.reject(new Error('no')), () => abort.abort(new Error('Ctrl-C'))], failed)
      await tool.teardown(failed)
    },
  })), { count: 1, signal: abort.signal })
  assert.deepEqual([result.status, result.valid, result.stop, result.reason], ['failed', true, undefined, 'teardown: no'])
  assert.deepEqual(teardownTimes(records), [])
})

test('requests that Chromium dropped because the network changed make the run invalid', async () => {
  const { result } = await bench(broken((tool) => ({
    async start(worktree) {
      await tool.start(worktree)
      for (const errorText of ['net::ERR_NETWORK_CHANGED', 'net::ERR_ABORTED']) worktree.page.emit('requestfailed', { failure: () => ({ errorText }) })
    },
  })), { count: 1 })
  assert.deepEqual([result.status, result.valid, result.network_changed_requests], ['cut-short', false, 1])
  assert.match(result.invalid_because.join(), /network of the machine changed/)
})

test('a teardown that is over its time limit leaves no time behind', async () => {
  const later = Promise.withResolvers()
  let done
  const { result, records } = await bench(broken((tool) => ({
    teardown: () => (done = tool.teardown().then(() => later.promise)),
  })), { count: 1, teardownLimitMs: 2000 })
  assert.deepEqual([result.status, result.reason], ['failed', 'teardown: no result after 2000 ms'])
  later.resolve()
  await done
  await delay(10)
  assert.deepEqual(teardownTimes(records), [])
})

test('every port that pwt listens on for an app is in the block that was free', async () => {
  let routes
  const watching = {
    ...pwt,
    async setup(context) {
      const tool = await pwt.setup(context)
      const options = { cwd: join(context.workspace, 'main'), env: { ...context.env, PWT_DIR: join(context.workspace, 'pwt-state') } }
      routes = (await run(bin('pwt'), ['router', 'routes', '--porcelain'], options)).stdout.trim().split('\n').map((line) => line.split('\t'))
      return tool
    },
  }
  const { result } = await bench(watching)
  assert.equal(result.status, 'passed', result.reason)
  // The main checkout has a route too, although nothing serves it. Without a setting that is port 5000.
  const first = Number(routes.find(([, , worktree]) => worktree === '@')[3])
  assert.ok(first >= 10_000, `the main checkout has port ${first}`)
  assert.deepEqual(routes.map(([, , worktree, own, , , open]) => [worktree, Number(own), Number(open)]).sort(), [
    ['@', first, first + 10_000], ['wt1', first + 1, first + 10_001], ['wt2', first + 2, first + 10_002],
  ])
})

test('no reading of a run covers the time before it', async () => {
  const monitor = fakeMonitor()
  let asked = 0
  monitor.next = async () => void (asked += 1)
  const seen = []
  await bench(direct, { count: 1, monitor, measuring: (on) => seen.push([on, asked]) })
  assert.deepEqual(seen[0], [true, 1])
})

test('Ctrl-C does not change what was settled before it', async () => {
  // The tool failed, and then Ctrl-C comes during a teardown that fails as well.
  const abort = new AbortController()
  const { result: failed } = await bench(broken((tool) => ({
    async start(worktree) {
      await tool.start(worktree)
      throw new Error('no')
    },
    async teardown() {
      abort.abort(new Error('Ctrl-C'))
      throw new Error('stopped too')
    },
  })), { count: 1, signal: abort.signal })
  assert.deepEqual([failed.status, failed.valid, failed.stop, failed.reason], ['failed', true, undefined, 'no'])
  assert.match(failed.problems.map(({ text }) => text).join('\n'), /stopped too[^]*left running/)

  // The teardown is over, with and without something left running.
  for (const [adapter, status] of [[direct, 'passed'], [broken(() => ({ teardown: async () => {} })), 'failed']]) {
    const late = new AbortController()
    const measuring = (on) => on || late.abort(new Error('Ctrl-C'))
    const { result } = await bench(adapter, { count: 1, signal: late.signal, measuring })
    assert.deepEqual([result.status, result.valid, result.stop], [status, true, undefined])
  }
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

test('after an invalid run, readings from before do not count as quiet', async () => {
  const monitor = fakeMonitor()
  let asked = 0
  monitor.next = async () => {
    asked += 1
    monitor.readings.push(QUIET)
    await delay(1)
  }
  const seen = []
  const measuring = (on) => seen.push([on, asked])
  await bench(direct, { monitor, afterInvalid: true, measuring, adapter: broken(() => ({ start: async () => { throw new Error('no') } })) })
  assert.deepEqual(seen, [[true, 10], [false, 10]])
})

test('a tool that fails on a quiet machine has a valid run', async () => {
  const { result, records } = await bench(broken(() => ({ start: async () => { throw new Error('no') } })))
  assert.deepEqual([result.status, result.valid], ['failed', true])
  assert.equal(teardownTimes(records).length, 1, 'the teardown itself was clean')
})

test('a machine that never gets quiet, and a preparation that fails, are not held against the tool', async () => {
  const busy = { ...fakeMonitor(), readings: Array(10).fill({ ...QUIET, others_cpu: 0.9 }) }
  let asked = 0
  busy.next = async () => void (asked += 1)
  // Passes once the bench has asked for three more readings, however long the preparation takes.
  const deadline = { valueOf: () => (asked < 3 ? Infinity : 0) }
  const waited = await bench(direct, { monitor: busy, deadline })
  assert.equal(asked, 3)
  assert.deepEqual([waited.result.status, waited.result.valid], ['not-measured', false])
  assert.match(waited.result.stop, /no quiet moment/)
  const unprepared = await bench(direct, { options: { ...options, fixture: 'no-such-app' } })
  assert.equal(unprepared.result.status, 'not-measured')
  assert.ok(unprepared.result.stop)
})

test('a trial counts every run that did not pass, a measurement only the valid ones', () => {
  const runs = [
    { status: 'passed', valid: true }, { status: 'passed', valid: false },
    { status: 'failed', valid: true }, { status: 'failed', valid: false }, { status: 'wrong-branch', valid: false },
  ]
  assert.deepEqual(failedRuns(runs, false), [runs[2]])
  assert.deepEqual(failedRuns(runs, true), runs.slice(2))
})

test('Ctrl-C during the install ends npm at once and removes the folder', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  // The real npm waits for a registry that never answers.
  const sockets = []
  const registry = createServer((socket) => sockets.push(socket.on('error', () => {}))).listen(0, '127.0.0.1')
  await once(registry, 'listening')
  const changed = {
    FIXTURE_TMPDIR: join(dir, 'work'), npm_config_cache: join(dir, 'cache'),
    npm_config_registry: `http://127.0.0.1:${registry.address().port}`,
  }
  const saved = Object.fromEntries(Object.keys(changed).map((name) => [name, process.env[name]]))
  const installs = () => execFileSync('ps', ['-eo', 'ppid=,args='], { encoding: 'utf8' }).split('\n')
    .filter((line) => Number(line.trim().split(' ')[0]) === process.pid && line.includes('npm ci'))
  const abort = new AbortController()
  let running
  try {
    await mkdir(changed.FIXTURE_TMPDIR)
    Object.assign(process.env, changed)
    running = bench(direct, { signal: abort.signal })
    await once(registry, 'connection', { signal: AbortSignal.timeout(30_000) })
    assert.ok(installs().length > 0)
    const began = performance.now()
    abort.abort(new Error('Ctrl-C'))
    // Well below npm's own time limit of minutes.
    const ended = await Promise.race([running, delay(10_000, null, { ref: false })])
    if (!ended) for (const socket of sockets) socket.destroy()
    assert.ok(ended, 'the bench still waits for npm')
    assert.ok(performance.now() - began < 5000)
    assert.deepEqual([ended.result.status, ended.result.stop], ['not-measured', 'Ctrl-C'])
    assert.deepEqual(installs(), [])
    assert.deepEqual(await readdir(changed.FIXTURE_TMPDIR), [])
  } finally {
    abort.abort(new Error('the test is over'))
    await running?.catch(() => {})
    for (const [name, value] of Object.entries(saved)) value === undefined ? delete process.env[name] : (process.env[name] = value)
    registry.close()
    for (const socket of sockets) socket.destroy()
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
  }
})

test('after Ctrl-C no new workspace is built, and another error of the preparation is still recorded', async () => {
  const saved = process.env.FIXTURE_TMPDIR
  process.env.FIXTURE_TMPDIR = join(tmpdir(), 'bench-test-no-such-folder')
  try {
    const { result } = await bench(direct, { signal: AbortSignal.abort(new Error('Ctrl-C')) })
    assert.deepEqual([result.status, result.stop, result.problems], ['not-measured', 'Ctrl-C', []])
    // Ctrl-C comes after the first look at the signal, and then the folder cannot be made.
    const abort = new AbortController()
    const running = bench(direct, { signal: abort.signal })
    abort.abort(new Error('Ctrl-C'))
    const late = (await running).result
    assert.deepEqual([late.status, late.stop], ['not-measured', 'Ctrl-C'])
    assert.match(late.problems[0].text, /ENOENT/)
  } finally {
    saved === undefined ? delete process.env.FIXTURE_TMPDIR : (process.env.FIXTURE_TMPDIR = saved)
  }
})

test('one failed install ends the other one', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  // Stands in for npm: it fails in the second worktree and waits in every other one.
  const npm = join(dir, 'bin', 'npm')
  const { FIXTURE_TMPDIR, PATH } = process.env
  try {
    await mkdir(join(dir, 'bin'))
    await writeFile(npm, `#!/bin/sh\necho $$ >> ${dir}/started\ncase $PWD in */wt1) sleep 1; echo broken >&2; exit 7;; esac\nexec sleep 60\n`, { mode: 0o755 })
    Object.assign(process.env, { FIXTURE_TMPDIR: dir, PATH: `${join(dir, 'bin')}:${PATH}` })
    const began = performance.now()
    const { result } = await bench(direct)
    assert.ok(performance.now() - began < 20_000, 'it waited for the other install')
    assert.equal(result.status, 'not-measured')
    assert.match(result.stop, /npm ci failed \(7\):\s+broken/)
    const pids = (await readFile(join(dir, 'started'), 'utf8')).trim().split('\n')
    assert.equal(pids.length, 3)
    for (const pid of pids) assert.throws(() => process.kill(Number(pid), 0), { code: 'ESRCH' })
    assert.deepEqual((await readdir(dir)).sort(), ['bin', 'started'])
  } finally {
    process.env.PATH = PATH
    FIXTURE_TMPDIR === undefined ? delete process.env.FIXTURE_TMPDIR : (process.env.FIXTURE_TMPDIR = FIXTURE_TMPDIR)
    await rm(dir, { recursive: true, force: true })
  }
})

test('only one process at a time can continue a file', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  try {
    const [one, two] = ['one', 'two'].map((name) => join(dir, name))
    await writeFile(one, '')
    await writeFile(two, '')
    const outcomes = await Promise.allSettled([claim(one), claim(one), claim(two)])
    assert.deepEqual(outcomes.map(({ status }) => status), ['fulfilled', 'rejected', 'fulfilled'])
    assert.match(outcomes[1].reason.message, /another bench is continuing it/)
    outcomes[0].value.close()
    outcomes[2].value.close()
    const again = await claim(one)
    again.close()
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

test('a finished install no longer listens for Ctrl-C', async () => {
  const { signal } = new AbortController()
  await bench(direct, { signal, monitor: { ...fakeMonitor(), readings: Array(10).fill({ ...QUIET, others_cpu: 0.9 }) }, deadline: 0 })
  assert.equal(getEventListeners(signal, 'abort').length, 0)
})

test('an error or a signal before the first run leaves nothing in the temporary folder', { timeout: 300_000 }, async () => {
  const dir = await mkdtemp(join(tmpdir(), 'bench-test-'))
  const [old, TMPDIR] = [join(dir, 'old.jsonl'), join(dir, 'tmp')]
  const channel = process.env.BENCH_CHANNEL ? ['--channel', process.env.BENCH_CHANNEL] : []
  const start = async (args, reason, meanwhile = () => {}, exit = 1) => {
    const child = spawn(process.execPath, ['run.mjs', '--trial', ...channel, ...args], {
      cwd: import.meta.dirname, env: { ...process.env, TMPDIR, NODE_DISABLE_COMPILE_CACHE: '1' }, stdio: ['ignore', 'ignore', 'pipe'],
    })
    let errors = ''
    child.stderr.on('data', (chunk) => (errors += chunk))
    const closed = once(child, 'close')
    const tooLong = setTimeout(() => child.kill('SIGKILL'), 60_000)
    await meanwhile(child)
    const [code, signal] = await closed
    clearTimeout(tooLong)
    assert.deepEqual([code, signal], [exit, null], errors)
    assert.match(errors, reason)
    assert.deepEqual(await readdir(TMPDIR), [], args[0])
  }
  try {
    await mkdir(TMPDIR)
    await writeFile(old, 'half a session\n')
    await start(['--out', old], /EEXIST/)
    await start(['--resume', old], /JSON/)
    assert.equal(await readFile(old, 'utf8'), 'half a session\n')
    const held = await claim(old)
    await start(['--resume', old], /another bench is continuing it/)
    held.close()
    assert.equal(await readFile(old, 'utf8'), 'half a session\n')
    // The first folder appears when the browser is about to start, and the one for Node.js after that.
    const unused = join(dir, 'new.jsonl')
    for (const [signal, folder] of [['SIGINT', ''], ['SIGINT', 'bench-node-'], ['SIGTERM', 'bench-node-']]) {
      await start(['--out', unused], new RegExp(`stopped by ${signal}`), async (child) => {
        const running = () => child.exitCode === null && child.signalCode === null
        while (running() && !(await readdir(TMPDIR)).some((name) => name.startsWith(folder))) await delay(2)
        child.kill(signal)
      })
      assert.equal(existsSync(unused), false, `${signal} ${folder}`)
    }
    // The busy file cannot be removed, because it is a folder. The session has begun, so it gets an end.
    const begun = join(dir, 'begun.jsonl')
    const recorded = async () => (await readFile(begun, 'utf8')).trim().split('\n').map((line) => JSON.parse(line))
    const cannot = ['--tools', 'direct', '--modes', 'sleep'] // so nothing has to be measured
    await start([...cannot, '--out', begun, '--busy-file', dir], /EISDIR|is a directory/i)
    const records = await recorded()
    assert.deepEqual(records.map(({ type }) => type), ['session', 'end'])
    assert.deepEqual([records[1].complete, records[1].reason], [false, 'the bench itself failed'])
    // It ended before it recorded what the tools cannot do. The summary needs that.
    await start([...cannot, '--resume', begun], /^$/, undefined, 0)
    const runs = (await recorded()).filter(({ type }) => type === 'run')
    assert.deepEqual(runs.map(({ worktrees, status }) => [worktrees, status]), [[1, 'unsupported'], [8, 'unsupported']])
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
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
  await inTurn(steps, ({ message }) => done.push(message))
  assert.deepEqual(done, [1, 'broken', 3])
})
