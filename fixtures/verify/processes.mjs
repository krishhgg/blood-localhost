import { execFile, spawn } from 'node:child_process'
import { randomInt } from 'node:crypto'
import { once } from 'node:events'
import { createServer } from 'node:net'
import { setTimeout as sleep } from 'node:timers/promises'
import { promisify } from 'node:util'

const run = promisify(execFile)

// Whether nothing listens on this port on either loopback address. A system without IPv6 has only one.
async function isFree(port) {
  const answers = await Promise.all(['127.0.0.1', '::1'].map(async (host) => {
    const server = createServer().listen(port, host)
    try {
      await once(server, 'listening')
    } catch ({ code }) {
      return code === 'EADDRNOTAVAIL' || code === 'EAFNOSUPPORT'
    }
    server.close()
    await once(server, 'close')
    return true
  }))
  return answers.every(Boolean)
}

// The first of `count` ports in a row that are all free, and also free `offset` higher. Below the
// ports that systems hand out by themselves, so that nobody gets one of them by chance.
export async function freePortBlock(count, offset, pick = randomInt) {
  if (!(offset >= count)) throw new Error(`the second ports have to be at least ${count} higher`)
  for (let tries = 0; tries < 100; tries++) {
    const first = pick(10_000, 32_768 - offset - count)
    const ports = Array.from({ length: count }, (_, i) => [first + i, first + i + offset]).flat()
    if ((await Promise.all(ports.map(isFree))).every(Boolean)) return first
  }
  throw new Error(`no ${count} free ports in a row`)
}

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
  const lines = output.split('\n').filter((line) => line.trim())
  if (!lines.length) throw new Error('ps listed no processes')
  const processes = []
  for (const line of lines) {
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
  const exited = new Promise((resolve) => {
    child.on('exit', (code, signal) => resolve({ code, signal }))
    child.on('error', (error) => {
      output += `${error}\n`
      resolve({ code: null, signal: null, error })
    })
  })

  // Until Node has collected the exit, the kernel cannot give the PID to anyone else.
  const rootIsOurs = () => child.pid !== undefined && child.exitCode === null && child.signalCode === null
  let gone = false

  // Every live process this server owns: its group, their descendants, and any seen earlier.
  // `seen` holds the proven ones. Only those may be signalled.
  async function owned() {
    if (gone) return []
    let ours
    let table
    // If the root exits while the table is read, the table is about neither state. This repeats at
    // most once, because an exited root stays exited.
    do {
      ours = rootIsOurs()
      table = await processTable()
    } while (ours !== rootIsOurs())
    // A PID that left the table can come back as someone else's. So can the root's, even within the
    // same start second.
    const live = new Set(table.map(({ key }) => key))
    for (const [key, { pid }] of seen) if (!live.has(key) || (!ours && pid === child.pid)) seen.delete(key)
    const inGroup = ({ pgid }) => pgid === child.pid
    // A stranger that leads a group with this number. One that only has the PID proves nothing about
    // the group, which can still hold children of ours.
    const reused = !ours && table.some((entry) => entry.pid === child.pid && inGroup(entry))
    // A known member proves that the group is still ours. Without one, its members are only reported.
    const proven = ours || (!reused && table.some((entry) => inGroup(entry) && seen.has(entry.key)))
    const found = new Set(table.filter((entry) => seen.has(entry.key) || (proven && inGroup(entry))))
    // A Set visits entries that are added during the loop.
    for (const { pid } of found) for (const entry of table) if (entry.ppid === pid) found.add(entry)
    for (const entry of found) seen.set(entry.key, entry)
    if (!proven && !reused) for (const entry of table.filter(inGroup)) found.add(entry)
    if (!found.size && !ours) gone = true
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
    exited,
    output: () => output,
    owned,
    // Signals only the root process, or its whole group, then waits for everything it owns.
    async terminate({ group = false, timeoutMs = 10_000 } = {}) {
      const { length: processes } = await owned()
      const began = performance.now()
      if (rootIsOurs()) signal(group ? -child.pid : child.pid, 'SIGTERM')
      const exit = await Promise.race([exited, sleep(timeoutMs, null, { ref: false })])
      const survivors = await waitUntilGone(timeoutMs - (performance.now() - began))
      return { exit, survivors, processes, ms: Math.round(performance.now() - began) }
    },
    // For when the process table cannot be read. Does nothing once the root has exited, because
    // then nothing proves whose group it is.
    killGroup() {
      if (rootIsOurs()) signal(-child.pid, 'SIGKILL')
    },
    // Cleanup after a check, never part of one.
    // Repeats the signal, because a process can start another one while it is being killed.
    async kill(timeoutMs = 5000) {
      const deadline = performance.now() + timeoutMs
      let left = await owned()
      while (left.length) {
        if (performance.now() >= deadline) throw new Error(`could not kill ${JSON.stringify(left)}`)
        for (const { pid, key } of left) if (seen.has(key)) signal(pid, 'SIGKILL')
        await sleep(50)
        left = await owned()
      }
    },
    // Signals one process, after checking again that it belongs to this server.
    async signal(pid, name) {
      const entry = (await owned()).find((candidate) => candidate.pid === pid)
      if (!entry || !seen.has(entry.key)) throw new Error(`PID ${pid} does not belong to this server`)
      signal(pid, name)
    },
  }
}
