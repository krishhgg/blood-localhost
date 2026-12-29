// Finds and measures every process of one run through /proc.
//
// The run starts each tool with BENCH_TAG=<run id> in its environment, which children inherit even
// when they detach. The dev command also carries BENCH_ROLE=workload. A tagged process without that
// role therefore belongs to the tool itself. The rule is the same for every tool.
import { readdir, readFile } from 'node:fs/promises'
import { setTimeout as delay } from 'node:timers/promises'

const CLOCK_TICKS = 100 // USER_HZ, fixed at 100 for the architectures Node.js supports on Linux

async function readProcess(pid) {
  try {
    const [environ, stat] = await Promise.all([
      readFile(`/proc/${pid}/environ`, 'utf8'),
      readFile(`/proc/${pid}/stat`, 'utf8'),
    ])
    // The command name can hold spaces and brackets, so count fields from its last bracket.
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ')
    if (fields[0] === 'Z') return null
    return {
      pid,
      ppid: Number(fields[1]),
      ticks: Number(fields[11]) + Number(fields[12]),
      key: `${pid} ${fields[19]}`, // with the start time, so a reused PID is a different process
      env: new Set(environ.split('\0')),
    }
  } catch (error) {
    if (['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(error.code)) return null // gone, or not ours
    throw error
  }
}

export async function taggedProcesses(tag, variable = 'BENCH_TAG') {
  const pids = (await readdir('/proc')).filter((name) => /^\d+$/.test(name))
  const table = (await Promise.all(pids.map((pid) => readProcess(Number(pid))))).filter(Boolean)
  const byPid = new Map(table.map((entry) => [entry.pid, entry]))
  // Looks at the ancestors too, in case a program started a child with a cleared environment.
  const has = (entry, variable) => {
    for (const seen = new Set(); entry && !seen.has(entry); entry = byPid.get(entry.ppid)) {
      if (entry.env.has(variable)) return true
      seen.add(entry)
    }
    return false
  }
  return table
    .filter((entry) => has(entry, `${variable}=${tag}`))
    .map((entry) => ({ ...entry, role: has(entry, 'BENCH_ROLE=workload') ? 'workload' : 'supervisor' }))
}

async function memory(pid) {
  try {
    const text = await readFile(`/proc/${pid}/smaps_rollup`, 'utf8')
    const kb = (name) => Number(text.match(new RegExp(`^${name}:\\s+(\\d+) kB`, 'm'))[1])
    return { pss: kb('Pss'), swap: kb('SwapPss'), rss: kb('Rss') }
  } catch (error) {
    if (['ENOENT', 'ESRCH'].includes(error.code)) return { pss: 0, swap: 0, rss: 0 }
    throw error
  }
}

// CPU over a quiet window, then memory at its end.
export async function sampleProcesses(tag, seconds) {
  const before = new Map((await taggedProcesses(tag)).map(({ key, ticks }) => [key, ticks]))
  const began = performance.now()
  await delay(seconds * 1000)
  const after = await taggedProcesses(tag)
  const elapsed = (performance.now() - began) / 1000

  const totals = {}
  for (const role of ['supervisor', 'workload']) {
    totals[role] = { processes: 0, memory_mb: 0, rss_mb: 0, swap_mb: 0, idle_cpu_percent: 0 }
  }
  for (const { pid, key, ticks, role } of after) {
    const { pss, swap, rss } = await memory(pid)
    const total = totals[role]
    total.processes += 1
    // Shared pages are split between their users. Swapped pages count, or swapping would look like a saving.
    total.memory_mb += (pss + swap) / 1024
    total.rss_mb += rss / 1024
    total.swap_mb += swap / 1024
    total.idle_cpu_percent += ((ticks - (before.get(key) ?? 0)) / CLOCK_TICKS / elapsed) * 100
  }
  const live = new Set(after.map(({ key }) => key))
  const exited = [...before.keys()].filter((key) => !live.has(key)).length
  return { ...totals, exited_during_window: exited, window_seconds: elapsed }
}

export async function waitUntilGone(tag, timeoutMs) {
  const deadline = performance.now() + timeoutMs
  let left = await taggedProcesses(tag)
  while (left.length && performance.now() < deadline) {
    await delay(50)
    left = await taggedProcesses(tag)
  }
  return left
}

// Only processes that carry this run's own tag. Each one is read again right before its signal, and
// the signal is repeated, because a process can start another one while it is being killed.
export async function killTagged(tag, variable = 'BENCH_TAG', timeoutMs = 5000) {
  const deadline = performance.now() + timeoutMs
  let left = await taggedProcesses(tag, variable)
  while (left.length && performance.now() < deadline) {
    for (const { pid, key } of left) {
      if ((await readProcess(pid))?.key !== key) continue
      try {
        process.kill(pid, 'SIGKILL')
      } catch (error) {
        if (error.code !== 'ESRCH') throw error
      }
    }
    await delay(50)
    left = await taggedProcesses(tag, variable)
  }
  return left
}
