import { execFile, spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:net'
import { setTimeout as sleep } from 'node:timers/promises'
import { promisify } from 'node:util'

const run = promisify(execFile)

export async function freePort() {
  const server = createServer().listen(0, '127.0.0.1')
  await once(server, 'listening')
  const { port } = server.address()
  server.close()
  await once(server, 'close')
  return port
}

export async function waitFor(what, check, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs
  let last
  while (Date.now() < deadline) {
    try {
      const value = await check()
      if (value) return value
    } catch (error) {
      last = error
    }
    await sleep(50)
  }
  throw new Error(`timed out waiting for ${what}`, { cause: last })
}

const PS_LINE = /^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\w+\s+\w+\s+\d+\s+[\d:]+\s+\d+)\s+(\S+)\s*(.*)$/

// `lstart` is part of the identity, so a reused PID is not mistaken for a survivor.
export function parseProcesses(output) {
  const processes = []
  for (const line of output.split('\n').filter((line) => line.trim())) {
    const match = line.match(PS_LINE)
    if (!match) throw new Error(`cannot read this ps line: ${line}`)
    const [, pid, ppid, pgid, started, stat, command] = match
    if (stat.startsWith('Z')) continue
    processes.push({ pid: +pid, ppid: +ppid, pgid: +pgid, key: `${pid} ${started}`, command })
  }
  return processes
}

async function processTable() {
  const { stdout } = await run('ps', ['-A', '-o', 'pid=,ppid=,pgid=,lstart=,stat=,command='], {
    env: { ...process.env, LC_ALL: 'C' },
    maxBuffer: 64 * 1024 * 1024,
  })
  return parseProcesses(stdout)
}

function signal(pid, name) {
  try {
    process.kill(pid, name)
  } catch (error) {
    if (error.code !== 'ESRCH') throw error // already gone
  }
}

export function startProcess(command, args, { cwd, env }) {
  // Its own process group, so a child whose parent has exited can still be found.
  const child = spawn(command, args, { cwd, env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  const seen = new Map()
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
  const exited = once(child, 'exit').then(([code, signal]) => ({ code, signal }))

  // Every live process this server owns: its group, their descendants, and any seen earlier.
  async function owned() {
    const table = await processTable()
    const found = new Set(table.filter(({ pid, pgid, key }) => pid === child.pid || pgid === child.pid || seen.has(key)))
    // A Set visits entries that are added during the loop.
    for (const { pid } of found) for (const entry of table) if (entry.ppid === pid) found.add(entry)
    for (const entry of found) seen.set(entry.key, entry)
    return [...found]
  }

  async function waitUntilGone(timeoutMs) {
    const deadline = performance.now() + timeoutMs
    let left = await owned()
    while (left.length && performance.now() < deadline) {
      await sleep(50)
      left = await owned()
    }
    return left
  }

  return {
    pid: child.pid,
    output: () => output,
    owned,
    // Signals only the root process, or its whole group, then waits for everything it owns.
    async terminate({ group = false, timeoutMs = 10_000 } = {}) {
      await owned()
      const began = performance.now()
      signal(group ? -child.pid : child.pid, 'SIGTERM')
      const exit = await Promise.race([exited, sleep(timeoutMs, null, { ref: false })])
      const survivors = await waitUntilGone(timeoutMs - (performance.now() - began))
      return { exit, survivors, processes: seen.size, ms: Math.round(performance.now() - began) }
    },
    // Works even when the process table cannot be read.
    killGroup: () => signal(-child.pid, 'SIGKILL'),
    // Cleanup after a check, never part of one.
    async kill() {
      for (const { pid } of await owned()) signal(pid, 'SIGKILL')
      const left = await waitUntilGone(5000)
      if (left.length) throw new Error(`could not kill ${JSON.stringify(left)}`)
    },
  }
}
