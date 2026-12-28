// A PID can be reused after a server exits. These checks put a stand-in `ps` first on PATH that
// reports such a process, and record every signal instead of sending it.
import assert from 'node:assert/strict'
import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { delimiter, join } from 'node:path'
import { after, before, beforeEach, mock, test } from 'node:test'
import { startProcess } from './processes.mjs'

const STRANGER = 4_000_000
const OLD = 'Mon Jan  1 00:00:00 2024'
const NEW = 'Tue Jan  2 00:00:00 2024'
const row = (pid, ppid, pgid, started) => `${pid} ${ppid} ${pgid} ${started} S program`
const { PATH } = process.env
let bin
let signals

before(async () => {
  bin = await mkdtemp(join(tmpdir(), 'bdev-fixture-ps-'))
  await writeFile(join(bin, 'ps'), '#!/bin/sh\ncat "$(dirname "$0")/table"\n')
  await chmod(join(bin, 'ps'), 0o755)
  process.env.PATH = `${bin}${delimiter}${PATH}`
  mock.method(process, 'kill', (pid, name) => signals.push([pid, name]))
})
beforeEach(() => (signals = []))
after(() => rm(bin, { recursive: true, force: true }))

const table = (...rows) => writeFile(join(bin, 'table'), `${rows.join('\n')}\n`)
const start = (command, ...args) => startProcess(command, args, { cwd: bin, env: { PATH } })

async function startAndExit() {
  const server = start('sh', '-c', 'read line; exit 0')
  await server.exited
  return server
}

test('a reused PID, its group and its children are not ours', async () => {
  const server = await startAndExit()
  await table(row(server.pid, 1, server.pid, NEW), row(STRANGER, server.pid, server.pid, NEW))
  assert.deepEqual(await server.owned(), [])
  await server.kill()
  assert.deepEqual(signals, [])
})

test('a reused PID is not ours when the first holder was seen alive', async () => {
  const server = start('sleep', '0.3')
  await table(row(server.pid, 1, server.pid, OLD))
  assert.equal((await server.owned()).length, 1)
  await server.exited
  await table(row(server.pid, 1, server.pid, NEW), row(STRANGER, server.pid, server.pid, NEW))
  assert.deepEqual(await server.owned(), [])
  await server.kill()
  assert.deepEqual(signals, [])
})

test('a server that is gone stays gone', async () => {
  const server = await startAndExit()
  await table(row(1, 0, 1, OLD))
  assert.deepEqual(await server.owned(), [])
  await table(row(STRANGER, 1, server.pid, NEW))
  assert.deepEqual(await server.owned(), [])
})

test('a known child proves the group after the root has exited', async () => {
  const server = start('sleep', '0.3')
  await table(row(server.pid, 1, server.pid, OLD), row(STRANGER, server.pid, server.pid, OLD))
  await server.owned()
  await server.exited
  await table(row(STRANGER, 1, server.pid, OLD), row(STRANGER + 1, 1, server.pid, NEW))
  assert.deepEqual((await server.owned()).map(({ pid }) => pid), [STRANGER, STRANGER + 1])
})

test('a group member that cannot be proven is reported and never signalled', async () => {
  const server = await startAndExit()
  await table(row(STRANGER, 1, server.pid, NEW))
  assert.deepEqual((await server.owned()).map(({ pid }) => pid), [STRANGER])
  await assert.rejects(server.kill(), /could not kill/)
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
