import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { freePort, startProcess } from '../../verify/processes.mjs'
import { bin, inTurn, packageVersion, run } from '../commands.mjs'

export const portless = {
  name: 'portless',
  version: () => packageVersion('portless'),
  unsupported: { sleep: 'Portless does not stop idle apps or start them on request' },

  async setup({ env: base, command }) {
    // Portless refuses a state directory that sits below a group-writable one.
    const state = await mkdtemp(join(tmpdir(), 'bench-portless-'))
    const env = { ...base, PORTLESS_STATE_DIR: state, PORTLESS_SYNC_HOSTS: '0' }
    const port = await freePort()
    const apps = []
    try {
      // Plain HTTP on a high port: installs no certificate, needs no sudo, leaves the hosts file alone.
      await run(bin('portless'), ['proxy', 'start', '--unprivileged', '-p', String(port)], { env })
    } catch (error) {
      await rm(state, { recursive: true, force: true })
      throw error
    }
    return {
      // A linked worktree gets its branch as a subdomain.
      url: async ({ branch }) => `http://${branch}.bench.localhost:${port}`,
      async start({ dir }) {
        apps.push(startProcess(bin('portless'), ['run', '--name', 'bench', ...command], { cwd: dir, env }))
      },
      async teardown(failed) {
        await Promise.all(apps.map((app) => app.terminate().catch(failed)))
        await inTurn([
          () => run(bin('portless'), ['proxy', 'stop'], { env }),
          () => rm(state, { recursive: true, force: true }),
        ], failed)
      },
    }
  },
}
