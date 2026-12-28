import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { readIdentity } from './server/identity.mjs'
import { countWrites, recordWrite } from './server/writes.mjs'

const dir = import.meta.dirname

const routes = {
  'GET /healthz': async () => [200, { ok: true }],
  'GET /__bdev_marker': async () => [200, await readIdentity(dir)],
  'GET /api/writes': async () => [200, { count: await countWrites(dir) }],
  'POST /api/writes': async () => [201, await recordWrite(dir)],
}

const fixtureRoutes = {
  name: 'fixture-routes',
  configureServer(server) {
    server.middlewares.use((req, res, next) => {
      const route = routes[`${req.method} ${req.url.split('?')[0]}`]
      if (!route) return next()
      route().then(([status, body]) => {
        res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' })
        res.end(JSON.stringify(body))
      }, next)
    })
  },
}

export default defineConfig({
  plugins: [react(), fixtureRoutes],
  server: {
    host: '127.0.0.1',
    port: Number(process.env.PORT ?? 5173),
    strictPort: true,
    watch: { ignored: ['**/.fixture-data/**'] },
  },
})
