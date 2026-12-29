// No tool at all: the dev script on a port of its own. Everything else is compared with this.
import { freePort, startProcess } from '../../verify/processes.mjs'

export const direct = {
  name: 'direct',
  version: () => null,
  unsupported: { sleep: 'a dev server started by hand has nothing that stops and restarts it' },

  async setup({ env, command: [file, ...args] }) {
    const servers = []
    return {
      async start({ dir }) {
        const port = await freePort()
        servers.push(startProcess(file, args, { cwd: dir, env: { ...env, PORT: String(port) } }))
        return `http://127.0.0.1:${port}`
      },
      async teardown() {
        await Promise.all(servers.map((server) => server.terminate()))
      },
    }
  },
}
