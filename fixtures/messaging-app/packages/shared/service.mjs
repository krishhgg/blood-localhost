// The part every process shares: a loopback HTTP server with the fixture routes, and shutdown.
import { once } from 'node:events'
import { createServer } from 'node:http'
import { readIdentity } from './identity.mjs'
import { appDir } from './settings.mjs'

export class HttpError extends Error {
  constructor(status, message) {
    super(message)
    this.status = status
  }
}

// `resources` names what this process uses. `routes` maps "GET /path/:id" to a handler that returns
// { status, body, headers }.
export function createHandler({ resources, routes = {}, extendMarker = () => ({}) }) {
  const table = Object.entries({
    'GET /healthz': () => ({ body: { ok: true } }),
    'GET /__bdev_marker': async () => ({
      body: { ...(await readIdentity(appDir, resources)), ...(await extendMarker()) },
    }),
    ...routes,
  }).map(([key, handler]) => {
    const [method, path] = key.split(' ')
    return { method, pattern: new RegExp(`^${path.replace(/:(\w+)/g, '(?<$1>[^/]+)')}$`), handler }
  })

  // Resolves to false when no route matches, so another server can take the request.
  return async function handle(req, res) {
    const { pathname } = new URL(req.url, 'http://localhost')
    const route = table.find(({ method, pattern }) => method === req.method && pattern.test(pathname))
    if (!route) return false
    let reply
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      const text = Buffer.concat(chunks).toString()
      const params = pathname.match(route.pattern).groups ?? {}
      reply = await route.handler({ req, params, body: text ? JSON.parse(text) : {} })
    } catch (error) {
      if (!(error instanceof HttpError)) console.error(error)
      reply = { status: error.status ?? 500, body: { error: error.status ? error.message : 'internal error' } }
    }
    res.writeHead(reply.status ?? 200, {
      'content-type': 'application/json',
      'cache-control': 'no-store',
      ...reply.headers,
    })
    res.end(JSON.stringify(reply.body))
    return true
  }
}

export async function serve({ name, close = async () => {}, ...options }) {
  const handle = createHandler(options)
  const server = createServer(async (req, res) => {
    if (!(await handle(req, res))) res.writeHead(404).end()
  })
  await listen(server, name)
  onStop(async () => {
    server.close()
    server.closeAllConnections()
    await close()
  })
}

export async function listen(server, name) {
  server.listen({ host: '127.0.0.1', port: Number(process.env.PORT ?? 0) })
  await once(server, 'listening')
  const url = `http://127.0.0.1:${server.address().port}`
  console.log(`${name} ${url}`)
  process.send?.({ url })
}

export function onStop(stop) {
  let stopping = false
  const run = async () => {
    if (stopping) return
    stopping = true
    await stop()
    process.exit(0)
  }
  process.on('SIGTERM', run)
  process.on('SIGINT', run)
  // The launcher holds an IPC channel to each service. It closes even if the launcher is killed.
  process.on('disconnect', run)
}
