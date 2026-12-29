// The Vite dev server for the UI. /api goes to the API process of the same service group.
import { createHandler, onStop } from '@fixture/shared/service.mjs'
import react from '@vitejs/plugin-react'
import { createServer } from 'vite'

const { API_URL: api, WORKER_URL: worker, MODEL_URL: modelStub } = process.env
if (!api) throw new Error('API_URL is required')

const markerOf = async (url) => {
  const response = await fetch(`${url}/__bdev_marker`)
  return { url, ...(await response.json()) }
}

const handle = createHandler({
  // The names come from the live API and not from this process, so a web server that is wired to
  // another worktree's API says so.
  extendMarker: async () => {
    const services = { api: await markerOf(api) }
    if (worker) services.worker = await markerOf(worker)
    if (modelStub) services.modelStub = await markerOf(modelStub)
    const { database, redisNamespace, queue } = services.api
    return { database, redisNamespace, queue, services }
  },
})

const server = await createServer({
  root: import.meta.dirname,
  configFile: false,
  plugins: [
    react(),
    {
      name: 'fixture-routes',
      configureServer({ middlewares }) {
        middlewares.use((req, res, next) => {
          if (!/^\/(healthz|__bdev_marker)(\?|$)/.test(req.url)) return next()
          handle(req, res).then((handled) => handled || next(), next)
        })
      },
    },
  ],
  server: {
    host: '127.0.0.1',
    port: Number(process.env.PORT ?? 5173),
    strictPort: true,
    proxy: { '/api': api },
  },
})
await server.listen()
const url = `http://127.0.0.1:${server.httpServer.address().port}`
console.log(`web ${url}`)
process.send?.({ url })
onStop(() => server.close())
