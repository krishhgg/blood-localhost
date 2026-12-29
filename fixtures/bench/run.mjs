// Measures dev-server tools side by side on this repository's fixtures. See README.md.
import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs'
import { copyFile, mkdir, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { parseArgs } from 'node:util'
import { chromium } from 'playwright'
import { direct } from './adapters/direct.mjs'
import { portless } from './adapters/portless.mjs'
import { pwt } from './adapters/pwt.mjs'
import { describeMachine } from './machine.mjs'
import { startMonitor } from './monitor.mjs'
import { measureAll, RULES } from './rules.mjs'
import { FIXTURES, runScenario } from './scenario.mjs'

const ADAPTERS = { direct, portless, pwt }

// What every measurement does. Only a trial can change it.
const STEPS = { warm: 10, edits: 5, 'idle-seconds': 10 }

const { values } = parseArgs({
  options: {
    tools: { type: 'string', default: Object.keys(ADAPTERS).join() },
    worktrees: { type: 'string', default: '1,8' },
    modes: { type: 'string', default: 'awake,sleep' },
    fixture: { type: 'string', default: 'vite-app' },
    channel: { type: 'string' },
    out: { type: 'string', default: `results/${new Date().toISOString().replaceAll(':', '-')}.jsonl` },
    trial: { type: 'boolean', default: false },
    rounds: { type: 'string' },
    ...Object.fromEntries(Object.keys(STEPS).map((name) => [name, { type: 'string' }])),
  },
})

function choices(name, allowed) {
  const list = values[name].split(',')
  for (const item of list) if (!allowed.includes(item)) throw new Error(`--${name}: ${item} is not one of ${allowed}`)
  return list
}
function whole(name, text = values[name]) {
  if (!/^[1-9]\d*$/.test(text)) throw new Error(`--${name}: ${text} is not a whole number above 0`)
  return Number(text)
}

if (process.platform !== 'linux') throw new Error('the bench reads /proc and runs on Linux only')
const tools = choices('tools', Object.keys(ADAPTERS))
const modes = choices('modes', ['sleep', 'awake'])
const [fixture] = choices('fixture', Object.keys(FIXTURES))
const counts = values.worktrees.split(',').map((text) => whole('worktrees', text))
const options = { fixture, ...STEPS }
const rules = { ...RULES }
for (const name of ['rounds', ...Object.keys(STEPS)]) {
  if (values[name] === undefined) continue
  if (!values.trial) throw new Error(`--${name} needs --trial, because a measurement does not change its rules`)
  if (name === 'rounds') rules.valid_runs = whole(name)
  else options[name] = whole(name)
}
// A trial shows that everything works. It starts on a busy machine too, never cuts a run short and
// repeats nothing.
if (values.trial) Object.assign(rules, { start_others_cpu: 1, start_memory_mb: 0, burst_others_cpu: 1, run_memory_mb: 0, repeats: 0 })

const session = randomUUID()
await mkdir(dirname(values.out), { recursive: true })
writeFileSync(values.out, '', { flag: 'wx' }) // never mixes two sessions or overwrites one
const emit = (record) => appendFileSync(values.out, `${JSON.stringify(record)}\n`)

const abort = new AbortController()
const browser = await chromium.launch({ channel: values.channel, handleSIGINT: false, handleSIGTERM: false })
for (const name of ['SIGINT', 'SIGTERM']) {
  process.once(name, () => {
    abort.abort(new Error(`stopped by ${name}`))
    browser.close() // ends whatever step is waiting on a page, and the run then cleans up
  })
}

// The memory of a program file is divided between all processes that use the same file, and that
// includes other people's. With a Node.js file of our own, their servers cannot make ours look smaller.
const nodeDir = await mkdtemp(join(tmpdir(), 'bench-node-'))
await copyFile(process.execPath, join(nodeDir, 'node'))
const env = { PATH: `${nodeDir}:${process.env.PATH}`, BENCH_SESSION: session }

const text = (file, ...args) => execFileSync(file, args, { encoding: 'utf8' }).trim()
const { framework } = FIXTURES[fixture]
const lock = JSON.parse(readFileSync(join(import.meta.dirname, '..', fixture, 'package-lock.json'), 'utf8'))
const versions = {
  node: process.version,
  npm: text('npm', '--version'),
  git: text('git', '--version'),
  chromium: browser.version(),
  [framework]: lock.packages[`node_modules/${framework}`].version,
}
for (const tool of tools) versions[tool] = await ADAPTERS[tool].version()
emit({
  type: 'session', format: 2, trial: values.trial, started: new Date().toISOString(),
  machine: describeMachine(), versions, rules, options: { ...options, tools, modes, worktrees: counts },
})

const cells = counts.flatMap((worktrees) => modes.flatMap((mode) => tools.map((tool) => ({ tool, worktrees, mode }))))
const can = ({ tool, mode }) => mode !== 'sleep' || !ADAPTERS[tool].unsupported.sleep
const scenario = ({ tool, worktrees, ...rest }) =>
  runScenario({
    adapter: ADAPTERS[tool], browser, count: worktrees, ...rest,
    options, emit, signal: abort.signal, monitor, rules, env, log: console.log,
  })

const monitor = startMonitor(session)
let failed = 0
let end = { complete: false, reason: 'the bench itself failed' }
try {
  for (const cell of cells) if (!can(cell)) await scenario(cell) // only records that it cannot
  end = await measureAll({
    cells: cells.filter(can),
    rules,
    async attempt(place) {
      const result = await scenario(place)
      if (result.valid && result.status !== 'passed') failed += 1
      const notes = [result.reason, ...result.invalid_because.map((why) => `INVALID: ${why}`)].filter(Boolean)
      const about = `round ${place.round}  ${place.tool} x${place.worktrees} ${place.mode}`
      console.log(`${about}: ${result.status} ${result.took_seconds}s${notes.length ? ` (${notes.join('; ')})` : ''}`)
      // A trial has one attempt per place. Its records still say which runs were invalid.
      return values.trial && !result.stop ? { valid: true } : result
    },
  })
} finally {
  emit({ type: 'end', ended: new Date().toISOString(), ...end })
  monitor.stop()
  await browser.close()
  await rm(nodeDir, { recursive: true, force: true })
}
console.log(`raw results: ${values.out}`)
if (!end.complete) console.error(`INCOMPLETE, not a result: ${end.reason}`)
if (failed) console.error(`${failed} valid run(s) failed`)
if (!end.complete || failed) process.exitCode = 1
