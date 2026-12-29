// One run: one tool, one worktree count, one mode. The same steps in the same order for every tool.
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { stripVTControlCharacters } from 'node:util'
import { reason, runEach } from '../verify/cleanup.mjs'
import { childEnvironment } from '../verify/environment.mjs'
import { createWorkspace, replaceInFile } from '../verify/workspace.mjs'
import { fileEventDelay } from './machine.mjs'
import { getStatus, visit, waitForText, waitUntilHealthy, WrongBranchError } from './page.mjs'
import { killTagged, sampleProcesses, waitUntilGone } from './processes.mjs'
import { reasonsInvalid, reasonsToStop, reasonsToWait, RULES } from './rules.mjs'

export const FIXTURES = {
  'vite-app': { hotEditFile: 'src/hot-edit.jsx', framework: 'vite' },
  'next-app/16.0': { hotEditFile: 'app/hot-edit.jsx', framework: 'next' },
  'next-app/16.5': { hotEditFile: 'app/hot-edit.jsx', framework: 'next' },
}

const COMMAND = ['env', 'BENCH_ROLE=workload', 'npm', 'run', 'dev']

class NoLongerValid extends Error {}

// Returns { status, valid, invalid_because, stop, ... }.
//   status: what the tool did. valid: whether the machine was quiet enough to say so.
//   stop:   set if the whole measurement cannot go on. This is never about the tool.
export async function runScenario({
  adapter, browser, count, mode, round = 1, attempt: attemptNumber = 1, options, emit, signal, monitor, rules = RULES, env: extra, log = () => {},
  afterInvalid = false, deadline = Infinity, measuring = () => {}, teardownLimitMs = 90_000,
}) {
  const tag = randomUUID()
  const about = { run: tag, tool: adapter.name, fixture: options.fixture, worktrees: count, mode, round, attempt: attemptNumber }
  if (mode === 'sleep' && adapter.unsupported.sleep) {
    const result = { ...about, status: 'unsupported', valid: true, invalid_because: [], reason: adapter.unsupported.sleep }
    emit({ type: 'run', ...result })
    return result
  }

  const problems = []
  const sample = (metric, value, detail = {}) => emit({ type: 'sample', ...about, metric, value, ...detail })
  const timed = async (body) => {
    const began = performance.now()
    await body()
    return performance.now() - began
  }

  let phase = 'prepare'
  let status = 'passed'
  let error
  let restarts = 0
  let workspace
  let tool
  const fileEvents = {}
  let networkChanges = 0
  const contexts = []
  let from
  const began = performance.now()
  let waited = 0
  let stop
  const enter = (name) => {
    signal?.throwIfAborted()
    // A run that can only become invalid ends here, so that the repeat starts sooner.
    const reasons = reasonsToStop(monitor.between(from, Date.now()), rules, networkChanges)
    if (reasons.length) throw new NoLongerValid(reasons.join('; '))
    phase = name
  }

  async function waitForQuiet() {
    const start = performance.now()
    let logged = start
    // After an invalid run the old readings do not count, so the next one waits for a new quiet moment.
    const skip = afterInvalid ? monitor.readings.length : 0
    for (let reasons; (reasons = reasonsToWait(monitor.readings.slice(skip), rules)).length; ) {
      waited = performance.now() - start
      signal?.throwIfAborted()
      const now = performance.now()
      if (Date.now() > deadline) throw new Error(`no quiet moment before the limit of ${rules.max_hours} hours: ${reasons.join('; ')}`)
      if (now - logged > 600_000) {
        logged = now
        log(`waiting for a quiet machine: ${reasons.join('; ')}`)
      }
      await monitor.next()
    }
    // The run begins with a new reading, so that none of its readings covers the installs before it.
    if (!waited) await monitor.next()
    waited = performance.now() - start
  }

  try {
    signal?.throwIfAborted()
    const branches = Array.from({ length: count }, (_, i) => `wt${i + 1}`)
    const { hotEditFile } = FIXTURES[options.fixture]
    workspace = await createWorkspace(join(import.meta.dirname, '..', options.fixture), { branches, hotEditFile, signal })
    const apps = workspace.worktrees.slice(1) // the main checkout is not served
    await waitForQuiet()
    measuring(true)
    from = Date.now()
    fileEvents.before = await fileEventDelay(workspace.root)

    const env = { ...childEnvironment({ BENCH_TAG: tag, NEXT_TELEMETRY_DISABLED: '1' }), ...extra }

    enter('setup')
    sample('setup_ms', await timed(async () => {
      tool = await adapter.setup({ env, command: COMMAND, workspace: workspace.root, worktrees: apps })
    }))

    // The marker names the serving process, so a restart nobody asked for shows as a new PID.
    const servingPid = async (app) => JSON.parse((await getStatus(`${app.url}/__bdev_marker`)).body).pid
    const countRestarts = async () => {
      for (const app of apps) {
        const pid = await servingPid(app)
        if (pid === app.pid) continue
        restarts += 1
        problems.push({ phase, text: `${app.branch} restarted` })
        app.pid = pid
      }
    }
    const openPage = async (app) => {
      app.page = await app.context.newPage()
      app.page.on('pageerror', (error) => problems.push({ phase, text: String(error) }))
      // Chromium drops its requests when a network interface appears or disappears on the machine.
      app.page.on('requestfailed', (request) => {
        if (/ERR_NETWORK_CHANGED/.test(request.failure()?.errorText)) networkChanges += 1
      })
    }

    enter('start')
    // One after another, so each sample is one command with the earlier servers already running.
    for (const app of apps) {
      app.context = await browser.newContext()
      contexts.push(app.context)
      await openPage(app)
      app.url = await tool.url(app)
      const began = performance.now()
      await tool.start(app)
      const commandMs = performance.now() - began
      await waitUntilHealthy(`${app.url}/healthz`, signal)
      const healthyMs = performance.now() - began
      const { waiting_pages, statuses } = await visit(app.page, app)
      sample('start_ms', performance.now() - began, {
        worktree: app.branch, command_ms: commandMs, healthy_ms: healthyMs, waiting_pages, statuses,
      })
      app.pid = await servingPid(app)
    }

    enter('warm')
    for (let i = 0; i < options.warm; i++) {
      for (const app of apps) {
        const { ms, ...detail } = await visit(app.page, app)
        sample('warm_ms', ms, { worktree: app.branch, ...detail })
      }
    }
    await countRestarts()

    enter('edit')
    for (const app of apps) await app.page.evaluate(() => (window.keptAcrossEdits = true))
    for (let i = 1; i <= options.edits; i++) {
      for (const app of apps) {
        const text = `${app.branch} edit-${i}`
        const ms = await timed(async () => {
          await replaceInFile(app.hotEditPath, app.text, text)
          await waitForText(app.page, text)
        })
        app.text = text
        const reloaded = !(await app.page.evaluate(() => window.keptAcrossEdits))
        sample('edit_ms', ms, { worktree: app.branch, reloaded })
        // Vite 8.4.6's file watcher drops a change that lands within 50 ms of the previous one.
        await delay(250)
      }
    }
    await countRestarts()

    // An open page keeps a hot-reload socket, which counts as use and would keep a server awake.
    const closePages = () => Promise.all(apps.map((app) => app.page.close()))
    const measure = async (name) => {
      enter(name)
      emit({ type: 'processes', ...about, phase: name, ...(await sampleProcesses(tag, options['idle-seconds'])) })
    }
    await closePages()
    await delay(5000) // so that closing the pages is not measured as idle work
    await measure('idle')

    if (mode === 'sleep') {
      enter('sleep')
      for (const app of apps) sample('sleep_ms', await timed(() => tool.sleep(app)), { worktree: app.branch })
      await measure('asleep')
      enter('wake')
      for (const app of apps) {
        await openPage(app)
        const { ms, ...detail } = await visit(app.page, app)
        sample('wake_ms', ms, { worktree: app.branch, ...detail })
        const pid = await servingPid(app)
        if (pid === app.pid) throw new Error(`${app.branch} was never asleep: the same process answered`)
        app.pid = pid
      }
    } else {
      // The control waits just as long with everything left running, then loads the same pages.
      await measure('left awake')
      enter('revisit')
      for (const app of apps) {
        await openPage(app)
        const { ms, ...detail } = await visit(app.page, app)
        sample('revisit_ms', ms, { worktree: app.branch, ...detail })
      }
    }
    await countRestarts()
    await closePages()

    enter('finish')
    fileEvents.after = await fileEventDelay(workspace.root)
  } catch (caught) {
    error = signal?.aborted ? signal.reason : caught
    // Ctrl-C must not hide that something else went wrong too, such as an npm that could not be ended.
    if (phase === 'prepare' && caught !== error) problems.push({ phase, text: caught.message })
    status = 'failed'
    if (caught instanceof WrongBranchError) status = 'wrong-branch'
    if (caught instanceof NoLongerValid) status = 'cut-short'
    // Nothing the tool did: the preparation failed, the machine never got quiet, Ctrl-C, or no browser.
    if (phase === 'prepare' || signal?.aborted) [status, stop] = ['not-measured', String(error.message)]
    else if (!browser.isConnected()) [status, stop] = ['not-measured', 'the browser ended']
  }

  const failedIn = error && phase
  phase = 'teardown'
  const fail = (caught) => {
    problems.push({ phase, text: caught.message })
    // Ctrl-C in a terminal also reaches the commands of the tool, so a failure after it proves nothing.
    if (status === 'passed' && !signal?.aborted) [status, error] = ['failed', caught]
  }
  const attempt = async (steps) => {
    for (const failure of await runEach(steps)) fail(new Error(failure))
  }
  await attempt(contexts.map((context, i) => [`browser context ${i + 1}`, () => context.close()]))
  let teardownMs // stays empty without a teardown, after a failed step and over the time limit
  if (tool) {
    // pwt 0.4.0 refuses to stop a server within about half a second of a wake. Every tool gets the
    // same pause, and it is not part of the measurement.
    await delay(1000)
    let allWorked = true
    const failed = (error) => {
      allWorked = false
      fail(new Error(`teardown: ${reason(error)}`))
    }
    let ms
    const failures = await runEach([['teardown', async () => (ms = await timed(() => tool.teardown(failed)))]], teardownLimitMs)
    for (const failure of failures) fail(new Error(failure))
    // Not inside the step: over the limit, it can still finish when the run has already ended.
    if (allWorked && !failures.length) teardownMs = ms
  }
  let left // stays empty if the process table cannot be read
  const unread = await runEach([['process table', async () => (left = await waitUntilGone(tag, 5000))]])
  for (const text of unread) problems.push({ phase, text })
  // The teardown ends here. Ctrl-C before this point disturbed it, so a run that had not failed yet
  // starts again. One that had failed keeps that result.
  if (signal?.aborted && status === 'passed') [status, error, stop] = ['not-measured', signal.reason, signal.reason.message]
  // The time is that of the tool's own commands. It counts only if they are known to have left nothing.
  if (teardownMs !== undefined && left?.length === 0 && !signal?.aborted) sample('teardown_ms', teardownMs)
  // Not the tool's fault, and nobody knows whether the teardown was clean. So a run that had not
  // failed is invalid and is repeated. `stop` would end the whole measurement.
  const unknown = left === undefined && status === 'passed' ? unread : []
  if (unknown.length) [status, error] = ['cut-short', new Error(unknown[0])]
  if (left?.length) {
    // Counted before the cleanup, so cleaning up never hides a leak.
    const count = (role) => left.filter((entry) => entry.role === role).length
    fail(new Error(`left running: ${count('supervisor')} supervisor, ${count('workload')} workload processes`))
  }
  if (left === undefined || left.length) {
    await attempt([['kill', async () => {
      const survivors = await killTagged(tag)
      if (survivors.length) throw new Error(`could not kill ${survivors.length} processes`)
    }]])
  }
  const to = Date.now()
  measuring(false)
  // Readings come once a second, so the one after the end still belongs to the run.
  await Promise.all([from && monitor.next(), attempt([['temporary folder', async () => workspace?.remove()]])])
  const readings = from ? monitor.between(from, to + 1500) : []
  const invalid = stop ? [stop] : [...unknown, ...reasonsInvalid({ readings, from, to, fileEvents, networkChanges }, rules)]
  const clean = (text) => {
    let cleaned = stripVTControlCharacters(String(text))
    if (workspace) cleaned = cleaned.replaceAll(workspace.root, '<workspace>')
    return cleaned.replaceAll(homedir(), '~').slice(0, 2000)
  }
  const result = {
    ...about,
    status,
    valid: !invalid.length,
    invalid_because: invalid.map(clean),
    ...(stop && { stop: clean(stop) }),
    ...(error && { failed_in: failedIn || phase, reason: clean(error.message) }),
    restarts,
    problems: problems.map(({ phase, text }) => ({ phase, text: clean(text) })),
    file_event_ms: fileEvents,
    network_changed_requests: networkChanges,
    waited_seconds: Math.round(waited / 1000),
    took_seconds: Math.round((performance.now() - began - waited) / 1000),
    machine: Object.fromEntries(['others_cpu', 'own_cpu', 'memory_available_mb', 'swapped_mb'].map((name) => [
      name, readings.map((reading) => Number(reading[name].toFixed(3))),
    ])),
    ...(mode === 'sleep' && { sleep_method: adapter.sleepMethod }),
  }
  emit({ type: 'run', ...result })
  return result
}
