import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { freePort } from '../../verify/processes.mjs'
import { bin, inTurn, packageVersion, run } from '../commands.mjs'

export const pwt = {
  name: 'pwt',
  version: () => packageVersion('@jonasporto/pwt'),
  unsupported: {},
  sleepMethod: '`pwt sleep`, not the idle timer',

  async setup({ env: base, command, workspace, worktrees }) {
    const env = { ...base, PWT_DIR: join(workspace, 'pwt-state') }
    const main = join(workspace, 'main')
    const pwt = async (...args) => (await run(bin('pwt'), args, { cwd: main, env })).stdout.trim()
    const started = new Set()

    // PORT_BASE keeps clear of the ports Linux hands out by itself. Public ports are 10000 higher.
    const pwtfile = `PORT_BASE=14000\nserver() {\n  exec ${command.join(' ')}\n}\n`
    await writeFile(join(main, 'Pwtfile'), pwtfile.replace('exec env ', 'exec env PORT="$PWT_PORT" '))
    await pwt('--no-input', 'init')
    for (const { dir } of worktrees) await pwt('--no-input', 'adopt', dir)
    // The idle timer stays off, so nothing sleeps except when the run asks for it.
    await pwt('router', 'config', 'idle_minutes', '0')
    await pwt('router', 'up', '--port', String(await freePort()))

    return {
      async start({ branch }) {
        started.add(branch)
        await pwt('server', branch, '--bg')
        return pwt('router', 'url', branch)
      },
      async sleep({ branch }) {
        await pwt('sleep', branch)
      },
      async teardown() {
        // --force: a request that is still closing must not keep a server alive here.
        const sleeps = [...started].map((branch) => () => pwt('sleep', branch, '--force'))
        await inTurn([...sleeps, () => pwt('router', 'down')])
      },
    }
  },
}
