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

// `lstart` is part of the identity, so a reused PID is not mistaken for a survivor.
async function processTable() {
  const { stdout } = await run('ps', ['-A', '-o', 'pid=,ppid=,lstart=,stat=,command='], {
    env: { ...process.env, LC_ALL: 'C' },
    maxBuffer: 64 * 1024 * 1024,
  })
  return stdout
    .trim()
    .split('\n')
    .map((line) => line.match(/^\s*(\d+)\s+(\d+)\s+(\w+\s+\w+\s+\d+\s+[\d:]+\s+\d+)\s+(\S+)\s+(.*)$/))
    .filter((match) => match && !match[4].startsWith('Z'))
    .map(([, pid, ppid, started, , command]) => ({ pid: +pid, ppid: +ppid, key: `${pid} ${started}`, command }))
}

export async function processTree(rootPid) {
  const table = await processTable()
  const tree = table.filter(({ pid }) => pid === rootPid)
  for (let i = 0; i < tree.length; i++) tree.push(...table.filter(({ ppid }) => ppid === tree[i].pid))
  return tree
}

async function survivors(tree) {
  const alive = new Set((await processTable()).map(({ key }) => key))
  return tree.filter(({ key }) => alive.has(key))
}

export function startProcess(command, args, { cwd, env }) {
  // Its own group, so the cleanup in `kill` can reach every child after a failed check.
  const child = spawn(command, args, { cwd, env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  const seen = new Map()
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => (output += chunk))
  const exited = once(child, 'exit').then(([code, signal]) => ({ code, signal }))
  return {
    pid: child.pid,
    exited,
    output: () => output,
    async tree() {
      const tree = await processTree(child.pid)
      for (const entry of tree) seen.set(entry.key, entry)
      return tree
    },
    // Signals only the root process, then waits for every process it was ever seen to own.
    async terminate(timeoutMs = 10_000) {
      await this.tree()
      const began = performance.now()
      child.kill('SIGTERM')
      const exit = await Promise.race([exited, sleep(timeoutMs, null, { ref: false })])
      let left = await survivors([...seen.values()])
      while (left.length && performance.now() - began < timeoutMs) {
        await sleep(50)
        left = await survivors([...seen.values()])
      }
      return { exit, survivors: left, processes: seen.size, ms: Math.round(performance.now() - began) }
    },
    kill() {
      try {
        process.kill(-child.pid, 'SIGKILL')
      } catch (error) {
        if (error.code !== 'ESRCH') throw error
      }
    },
  }
}
