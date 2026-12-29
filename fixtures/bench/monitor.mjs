// Reads once a second what the machine is doing. It runs as a process of its own, so that reading
// the process table never holds up a measurement.
import { execFileSync, fork } from 'node:child_process'
import { once } from 'node:events'
import { readdirSync, readFileSync } from 'node:fs'

// CPU ticks that our own processes used between two looks at the process table.
//   Map of key -> { pid, ppid, ticks, own }. `ticks` includes children the process has waited for.
export function ownTicks(before, after) {
  const sum = (table) => [...table.values()].reduce((total, { ticks, own }) => total + (own ? ticks : 0), 0)
  const byPid = new Map([...before.values()].map((entry) => [entry.pid, entry]))
  const alive = new Set([...after.values()].map(({ pid }) => pid))
  let used = sum(after) - sum(before)
  for (const [key, entry] of before) {
    if (!entry.own || after.has(key)) continue
    // A process that has ended was added to the parent that waited for it. Without a living parent of
    // ours nobody has its ticks, and they must not count as negative.
    let parent = byPid.get(entry.ppid)
    while (parent?.own && !alive.has(parent.pid)) parent = byPid.get(parent.ppid)
    if (!parent?.own) used += entry.ticks
  }
  return Math.max(0, used)
}

function processTable(before, isOwnRoot) {
  const table = new Map()
  for (const pid of readdirSync('/proc')) {
    if (!/^\d+$/.test(pid)) continue
    try {
      const stat = readFileSync(`/proc/${pid}/stat`, 'latin1')
      const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ')
      const key = `${pid} ${fields[19]}` // with the start time, so a reused PID is a different process
      const ticks = fields.slice(11, 15).reduce((sum, value) => sum + Number(value), 0)
      const own = before?.get(key)?.own ?? isOwnRoot(pid)
      table.set(key, { pid: Number(pid), ppid: Number(fields[1]), ticks, own })
    } catch (error) {
      if (!['ENOENT', 'ESRCH'].includes(error.code)) throw error
    }
  }
  const byPid = new Map([...table.values()].map((entry) => [entry.pid, entry]))
  for (const entry of table.values()) {
    if (entry.own) continue
    let parent = byPid.get(entry.ppid)
    while (parent && !parent.own) parent = byPid.get(parent.ppid)
    if (parent) entry.own = true
  }
  return table
}

function machine() {
  const cpu = /^cpu +(.*)$/m.exec(readFileSync('/proc/stat', 'utf8'))[1].split(' ').slice(0, 8).map(Number)
  const vmstat = readFileSync('/proc/vmstat', 'utf8')
  const swapped = ['pswpin', 'pswpout'].reduce((sum, name) => sum + Number(new RegExp(`^${name} (\\d+)`, 'm').exec(vmstat)[1]), 0)
  const total = cpu.reduce((sum, value) => sum + value, 0)
  return {
    total,
    busy: total - cpu[3] - cpu[4], // all but idle and iowait, so time stolen by other virtual machines counts
    swapped,
    memory_available_mb: Math.round(Number(/^MemAvailable: +(\d+)/m.exec(readFileSync('/proc/meminfo', 'utf8'))[1]) / 1024),
  }
}

// Ours are the bench with everything it started, and every process that carries the session's mark,
// which tools pass on to the servers they detach.
function monitor(benchPid, session) {
  const pageMb = Number(execFileSync('getconf', ['PAGESIZE'])) / 2 ** 20
  const mark = `BENCH_SESSION=${session}`
  const isOwnRoot = (pid) => {
    if (pid === benchPid) return true
    try {
      return readFileSync(`/proc/${pid}/environ`, 'latin1').split('\0').includes(mark)
    } catch {
      return false // another user's process, or gone
    }
  }
  const look = (before) => ({ at: Date.now(), table: processTable(before?.table, isOwnRoot), ...machine() })
  let before = look()
  setInterval(() => {
    const now = look(before)
    const total = now.total - before.total
    const own = ownTicks(before.table, now.table)
    process.send({
      at: now.at,
      seconds: (now.at - before.at) / 1000,
      own_cpu: own / total,
      others_cpu: Math.max(0, now.busy - before.busy - own) / total,
      memory_available_mb: now.memory_available_mb,
      swapped_mb: (now.swapped - before.swapped) * pageMb,
    })
    before = now
  }, 1000)
  process.on('disconnect', () => process.exit())
  for (const name of ['SIGINT', 'SIGTERM']) process.on(name, () => {}) // Ctrl-C reaches it too; the bench ends it
}

export function startMonitor(session) {
  const readings = []
  const child = fork(import.meta.filename, ['--monitor', String(process.pid), session], { stdio: ['ignore', 'inherit', 'inherit', 'ipc'] })
  child.on('message', (reading) => readings.push(reading))
  return {
    readings,
    // Resolves with the next reading, or after three seconds. A missing one makes the run invalid.
    async next() {
      const abort = new AbortController()
      const timer = setTimeout(() => abort.abort(), 3000)
      await once(child, 'message', { signal: abort.signal }).catch(() => {})
      clearTimeout(timer)
    },
    between: (from, to) => readings.filter(({ at }) => at > from && at <= to),
    stop: () => child.connected && child.disconnect(),
  }
}

if (process.argv[2] === '--monitor') monitor(process.argv[3], process.argv[4])
