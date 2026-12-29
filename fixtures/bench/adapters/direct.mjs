// No tool at all: the dev script on a port of its own. Everything else is compared with this.
import { freePort, startProcess } from '../../verify/processes.mjs'

export const direct = {
  name: 'direct',
  version: () => null,
  unsupported: { sleep: 'a dev server started by hand has nothing that stops and restarts it' },

  async setup({ env, command: [file, ...args] }) {
    const servers = []
    const ports = new Map()
    return {
      async url({ branch }) {
        ports.set(branch, await freePort())
        return `http://127.0.0.1:${ports.get(branch)}`
      },
      async start({ dir, branch }) {
        servers.push(startProcess(file, args, { cwd: dir, env: { ...env, PORT: String(ports.get(branch)) } }))
      },
      async teardown(failed) {
        await Promise.all(servers.map((server) => server.terminate().catch(failed)))
      },
    }
  },
}
