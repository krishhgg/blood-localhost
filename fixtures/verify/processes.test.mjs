// A PID can be reused after a server exits. These checks put a stand-in `ps` first on PATH that
// reports such a process, and record every signal instead of sending it.
import assert from 'node:assert/strict'
import { mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { once } from 'node:events'
import { access, chmod, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { delimiter, join } from 'node:path'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { freePortBlock, startProcess, waitFor } from './processes.mjs'
import { replaceInFile } from './workspace.mjs'

const STRANGER = 4_000_000
const OLD = 'Mon Jan  1 00:00:00 2024'
const NEW = 'Tue Jan  2 00:00:00 2024'
const row = (pid, ppid, pgid, started) => `${pid} ${ppid} ${pgid} ${started} S program`
const { PATH } = process.env
let bin
let signals
let onSignal
let waiting = []

before(async () => {
  bin = await mkdtemp(join(tmpdir(), 'bdev-fixture-ps-'))
  // While `hold` exists, `ps` reports that it has read the table and waits.
  await writeFile(
    join(bin, 'ps'),
    '#!/bin/sh\ncd "$(dirname "$0")"\nout=$(cat table)\nif [ -e hold ]; then : > held; while [ -e hold ]; do sleep 0.02; done; fi\nprintf "%s\\n" "$out"\n',
  )
  await chmod(join(bin, 'ps'), 0o755)
  process.env.PATH = `${bin}${delimiter}${PATH}`
  mock.method(process, 'kill', (pid, name) => {
    signals.push([pid, name])
    onSignal?.()
  })
})
beforeEach(() => {
  signals = []
  onSignal = null
})
// Also when a test failed half way, so no child is left waiting for a flag that never comes.
afterEach(async () => {
  await Promise.all(waiting.map((server) => server.finish()))
  waiting = []
})
after(() => rm(bin, { recursive: true, force: true }))

const table = (...rows) => writeFile(join(bin, 'table'), `${rows.join('\n')}\n`)
const start = (command, ...args) => startProcess(command, args, { cwd: bin, env: { PATH } })
const pids = (entries) => entries.map(({ pid }) => pid)

async function startAndExit() {
  const server = start('true')
  await server.exited
  return server
}

// Runs until `finish` is called, so no test depends on how long something takes.
function startAndWait() {
  const flag = `finish-${flags++}`
  const server = start('sh', '-c', `until [ -e ${flag} ] || [ ! -e '${bin}' ]; do sleep 0.02; done`)
  server.finish = async () => {
    await writeFile(join(bin, flag), '')
    await server.exited
  }
  waiting.push(server)
  return server
}
let flags = 0

test('a reused PID, its group and its children are not ours', async () => {
  const server = await startAndExit()
  await table(row(server.pid, 1, server.pid, NEW), row(STRANGER, server.pid, server.pid, NEW))
  assert.deepEqual(await server.owned(), [])
  await server.kill()
  assert.deepEqual(signals, [])
})

for (const [when, started] of [['a later', NEW], ['the same', OLD]]) {
  test(`a PID reused with ${when} start time is not ours, even if its first holder was seen`, async () => {
    const server = startAndWait()
    await table(row(server.pid, 1, server.pid, OLD))
    assert.deepEqual(pids(await server.owned()), [server.pid])
    await server.finish()
    await table(row(server.pid, 1, server.pid, started), row(STRANGER, server.pid, server.pid, started))
    assert.deepEqual(await server.owned(), [])
    await server.kill()
    assert.deepEqual(signals, [])
  })
}

test('a child is still found when the root exits during the first ps', async () => {
  const server = startAndWait()
  await table(row(server.pid, 1, server.pid, OLD), row(STRANGER, server.pid, server.pid, OLD))
  await writeFile(join(bin, 'hold'), '')
  const reading = server.owned()
  await waitFor('ps to read the table', () => access(join(bin, 'held')).then(() => true))
  await server.finish()
  await table(row(STRANGER, 1, server.pid, OLD))
  await rm(join(bin, 'hold'))
  assert.deepEqual(pids(await reading), [STRANGER])
  assert.deepEqual(pids(await server.owned()), [STRANGER])
})

test('an empty process list is an error', async () => {
  const server = await startAndExit()
  await writeFile(join(bin, 'table'), '')
  await assert.rejects(server.owned(), /ps listed no processes/)
})

test('a proven child is killed after the root has exited', async () => {
  const server = startAndWait()
  await table(row(server.pid, 1, server.pid, OLD), row(STRANGER, server.pid, server.pid, OLD))
  await server.owned()
  await server.finish()
  await table(row(STRANGER, 1, server.pid, OLD))
  // The recorded signal does not end the stand-in, so `kill` also has to say that it is still there.
  // It is signalled again for as long as it is there, and nothing else is.
  // The limit leaves room for more than one look at the processes on a busy machine.
  await assert.rejects(server.kill(2000), /could not kill/)
  assert.ok(signals.length > 1)
  for (const signal of signals) assert.deepEqual(signal, [STRANGER, 'SIGKILL'])
})

test('a process that appears during the kill is killed too', async () => {
  const server = startAndWait()
  const root = row(server.pid, 1, server.pid, OLD)
  await table(root, row(STRANGER, server.pid, server.pid, OLD))
  await server.owned()
  await server.finish()
  await table(row(STRANGER, 1, server.pid, OLD))
  const late = STRANGER + 1
  onSignal = () => {
    const rows = {
      1: [row(STRANGER, 1, server.pid, OLD), row(late, STRANGER, server.pid, NEW)],
      2: [row(late, 1, server.pid, NEW)],
      3: [row(late, 1, server.pid, NEW)],
    }[signals.length] ?? [row(1, 0, 1, OLD)]
    writeFileSync(join(bin, 'table'), `${rows.join('\n')}\n`)
  }
  await server.kill()
  assert.deepEqual(signals.map(([pid]) => pid), [STRANGER, STRANGER, late, late])
})

test('a child that is gone is forgotten, so a reused PID and start second is not ours', async () => {
  const server = startAndWait()
  const root = row(server.pid, 1, server.pid, OLD)
  await table(root, row(STRANGER, server.pid, server.pid, OLD))
  assert.deepEqual(pids(await server.owned()), [server.pid, STRANGER])
  await table(root)
  assert.deepEqual(pids(await server.owned()), [server.pid])
  await table(root, row(STRANGER, 1, STRANGER, OLD))
  assert.deepEqual(pids(await server.owned()), [server.pid])
  await assert.rejects(server.signal(STRANGER, 'SIGKILL'), /does not belong/)
  assert.deepEqual(signals, [])
})

test('a known child proves the group when the root PID is reused in another group', async () => {
  const server = startAndWait()
  await table(row(server.pid, 1, server.pid, OLD), row(STRANGER, server.pid, server.pid, OLD))
  await server.owned()
  await server.finish()
  const reusedRoot = row(server.pid, 1, 77, NEW)
  await table(reusedRoot, row(STRANGER, 1, server.pid, OLD), row(STRANGER + 1, 1, server.pid, NEW))
  assert.deepEqual(pids(await server.owned()), [STRANGER, STRANGER + 1])
  await assert.rejects(server.signal(server.pid, 'SIGKILL'), /does not belong/)
  await server.signal(STRANGER + 1, 'SIGKILL')
  assert.deepEqual(signals, [[STRANGER + 1, 'SIGKILL']])
})

test('a failed rename leaves no temporary file behind', async () => {
  const file = join(bin, 'edited')
  await writeFile(file, 'before')
  // The write goes to the temporary name, then the target turns into a folder and the rename fails.
  const failing = replaceInFile(file, 'before', {
    toString() {
      rmSync(file)
      mkdirSync(join(file, 'child'), { recursive: true })
      return 'after'
    },
  })
  await assert.rejects(failing)
  await assert.rejects(access(`${file}.tmp`), { code: 'ENOENT' })
})

test('a server that is gone stays gone', async () => {
  const server = await startAndExit()
  await table(row(1, 0, 1, OLD))
  assert.deepEqual(await server.owned(), [])
  await table(row(STRANGER, 1, server.pid, NEW))
  assert.deepEqual(await server.owned(), [])
})

test('a known child proves the group after the root has exited', async () => {
  const server = startAndWait()
  await table(row(server.pid, 1, server.pid, OLD), row(STRANGER, server.pid, server.pid, OLD))
  await server.owned()
  await server.finish()
  await table(row(STRANGER, 1, server.pid, OLD), row(STRANGER + 1, 1, server.pid, NEW))
  assert.deepEqual(pids(await server.owned()), [STRANGER, STRANGER + 1])
})

test('a group member that cannot be proven is reported and never signalled', async () => {
  const server = await startAndExit()
  await table(row(STRANGER, 1, server.pid, NEW))
  assert.deepEqual(pids(await server.owned()), [STRANGER])
  await assert.rejects(server.kill(300), /could not kill/)
  assert.deepEqual(signals, [])
})

test('killGroup does nothing after the root has exited', async () => {
  const server = await startAndExit()
  server.killGroup()
  assert.deepEqual(signals, [])
})

test('a command that cannot be started is reported', async () => {
  const server = start('no-such-command')
  const { error } = await server.exited
  assert.equal(error.code, 'ENOENT')
  server.killGroup()
  await table(row(1, 0, 1, OLD))
  assert.deepEqual(await server.owned(), [])
  assert.deepEqual(signals, [])
})

test('ports in a row are free on both loopback addresses, also with the higher ones', async () => {
  const first = await freePortBlock(3, 10_000)
  const block = [0, 1, 2, 10_000, 10_001, 10_002].map((more) => first + more)
  const listen = async (port, host) => {
    const server = createServer().listen(port, host)
    await once(server, 'listening')
    return server
  }
  const servers = []
  try {
    for (const port of block) servers.push(await listen(port, '127.0.0.1'))
  } finally {
    await Promise.all(servers.map((server) => (server.close(), once(server, 'close'))))
  }
  // Only the taken port is offered, on one address after the other.
  for (const host of ['127.0.0.1', '::1']) {
    for (const taken of [first + 2, first + 10_002]) {
      const server = await listen(taken, host).catch((error) => {
        if (error.code !== 'EADDRNOTAVAIL' && error.code !== 'EAFNOSUPPORT') throw error // no IPv6 here
      })
      if (!server) continue
      try {
        await assert.rejects(freePortBlock(3, 10_000, () => first), /no 3 free ports/)
      } finally {
        server.close()
        await once(server, 'close')
      }
    }
  }
  for (const offset of [2, undefined]) await assert.rejects(freePortBlock(3, offset), /at least 3 higher/)
})
