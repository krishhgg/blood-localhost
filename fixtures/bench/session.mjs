// What identifies a measurement, so that a continued one is the same measurement.
import { createHash } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { once } from 'node:events'
import { readFileSync, statSync, truncateSync } from 'node:fs'
import { createServer } from 'node:net'
import { join } from 'node:path'
import { isDeepStrictEqual } from 'node:util'

const bench = import.meta.dirname
const git = (...args) => execFileSync('git', ['-C', bench, ...args], { encoding: 'utf8' }).trim()

// Everything that decides how a run goes. Text, tests and the summary can change during a measurement.
const MEASURING = [
  'rules.mjs', 'run.mjs', 'scenario.mjs', 'session.mjs', 'monitor.mjs', 'machine.mjs', 'page.mjs',
  'processes.mjs', 'commands.mjs', 'stats.mjs', 'adapters', 'package-lock.json',
]
const HELPERS = ['cleanup.mjs', 'environment.mjs', 'processes.mjs', 'workspace.mjs'].map((file) => `../verify/${file}`)

function hash(paths) {
  const all = createHash('sha256')
  for (const file of git('ls-files', '--full-name', ...paths).split('\n').sort()) {
    all.update(`${file}\0`).update(readFileSync(join(git('rev-parse', '--show-toplevel'), file)))
  }
  return all.digest('hex').slice(0, 16)
}

// The commit that last changed the rules or the code that applies them, and what these files contain.
// The hashes stay the same when a commit is rebased.
export function describeCode(fixture) {
  const paths = [...MEASURING, ...HELPERS, `../${fixture}`]
  return {
    rules_commit: git('log', '-1', '--format=%H', '--', ...paths),
    code: { bench: hash(MEASURING), helpers: hash(HELPERS), fixture: hash([`../${fixture}`]) },
    uncommitted: git('status', '--porcelain', '--', ...paths) !== '',
  }
}

const IDENTITY = ['trial', 'machine', 'versions', 'rules', 'options', 'rules_commit', 'code']

function stillRuns(pid) {
  try {
    return readFileSync(`/proc/${pid}/cmdline`, 'utf8').includes('run.mjs')
  } catch {
    return false
  }
}

// Why these records cannot be continued by this session. Empty means they can.
export function reasonsNotToResume(records, session) {
  const [old] = records
  if (old?.type !== 'session') return ['the file does not begin with a session']
  const now = JSON.parse(JSON.stringify(session)) // the file holds JSON, which has no `undefined`
  const reasons = IDENTITY.filter((name) => !isDeepStrictEqual(old[name], now[name])).map((name) => `${name} is different`)
  // Two at once would write into one file and stop each other's servers.
  const { pid } = records.findLast(({ type }) => type === 'session' || type === 'resume')
  if (stillRuns(pid)) reasons.push('it is still running')
  if (records.findLast(({ type }) => type === 'end')?.complete) reasons.push('the measurement is complete')
  return reasons
}

// Which of the cells that a tool cannot do have no record yet. The summary needs all of them, and a
// session can fail before they are written.
export const unrecorded = (cells, records) =>
  cells.filter(({ tool, worktrees, mode }) => !records.some((run) =>
    run.type === 'run' && run.status === 'unsupported' && run.tool === tool && run.worktrees === worktrees && run.mode === mode))

// The runs that count for the plan. One that was stopped from outside starts again.
export const historyOf = (records) =>
  records.filter(({ type, status }) => type === 'run' && !['unsupported', 'not-measured'].includes(status))

// Runs that make the bench end with an error. A measurement counts valid runs only. A trial does not
// repeat invalid runs, so there it counts all of them.
export const failedRuns = (runs, trial) => runs.filter(({ valid, status }) => (valid || trial) && status !== 'passed')

// Lets one process at a time continue a file. Two that start together would both find it stopped. The
// kernel frees the name when the process ends, however it ends, so nothing stale can be left. Names
// like this one exist only on Linux, like the bench.
export async function claim(file) {
  const { dev, ino } = statSync(file, { bigint: true })
  const server = createServer((socket) => socket.destroy()).listen(`\0blood-localhost-bench-${dev}-${ino}`)
  try {
    await once(server, 'listening')
  } catch (error) {
    if (error.code !== 'EADDRINUSE') throw error
    throw new Error(`cannot continue ${file}: another bench is continuing it`)
  }
  server.on('error', () => {}) // the name stays taken, whatever happens to a connection
  return server.unref()
}

// Returns the records of the file and how much was cut off: a crash can leave half a line at the end.
// A file that this session cannot continue is not touched. It may be another file, or in use.
export function resumeFile(file, session) {
  const bytes = readFileSync(file)
  const whole = bytes.lastIndexOf('\n') + 1
  const records = bytes.subarray(0, whole).toString().split('\n').filter(Boolean).map((line) => JSON.parse(line))
  const reasons = reasonsNotToResume(records, session)
  if (reasons.length) throw new Error(`cannot continue ${file}: ${reasons.join('; ')}`)
  if (whole < bytes.length) truncateSync(file, whole)
  return { records, cut: bytes.length - whole }
}
