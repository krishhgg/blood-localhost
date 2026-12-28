// Starts the whole service group. The web server gets PORT, the others take any free port and
// report it back, so nothing is hardcoded and nothing can collide.
import { fork } from 'node:child_process'
import { once } from 'node:events'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

const { values } = parseArgs({ options: { port: { type: 'string' }, host: { type: 'string' } } })
if (values.host && values.host !== '127.0.0.1') throw new Error('this fixture only listens on 127.0.0.1')
const port = values.port ?? process.env.PORT ?? '5173'

const children = []
let stopping = false

async function stop(code) {
  if (stopping) return
  stopping = true
  // Web first, so nothing is still calling a service that is going away.
  for (const child of children.reverse()) {
    if (child.exitCode !== null || child.signalCode !== null) continue
    const gone = once(child, 'exit')
    child.kill('SIGTERM')
    await gone
  }
  process.exit(code)
}
process.on('SIGTERM', () => stop(0))
process.on('SIGINT', () => stop(0))

async function start(name, env) {
  if (stopping) return new Promise(() => {})
  const child = fork(join(import.meta.dirname, 'packages', name, 'server.mjs'), { env: { ...process.env, ...env } })
  children.push(child)
  child.on('exit', (code, signal) => {
    if (stopping) return
    console.error(`${name} exited unexpectedly (${signal ?? code})`)
    stop(1)
  })
  const [{ url }] = await once(child, 'message')
  return url
}

const MODEL_URL = await start('model-stub', { PORT: process.env.MODEL_PORT ?? '0' })
const API_URL = await start('api', { PORT: process.env.API_PORT ?? '0' })
const WORKER_URL = await start('worker', { PORT: process.env.WORKER_PORT ?? '0', MODEL_URL })
await start('web', { PORT: port, API_URL, WORKER_URL, MODEL_URL })
