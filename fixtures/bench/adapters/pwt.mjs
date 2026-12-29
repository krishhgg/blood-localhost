import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { freePort, freePortBlock } from '../../verify/processes.mjs'
import { bin, packageVersion, run } from '../commands.mjs'

const quoted = (word) => `'${word.replaceAll("'", `'\\''`)}'`
const PUBLIC_PORTS = 10_000 // the public port of a worktree is this much higher than its own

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

    // The first port goes to the main checkout and the next ones to the worktrees.
    const firstPort = await freePortBlock(worktrees.length + 1, PUBLIC_PORTS)
    await writeFile(join(main, 'Pwtfile'), `server() {
  export PORT="$PWT_PORT"
  exec ${command.map(quoted).join(' ')}
}
`)
    await pwt('--no-input', 'init')
    // Not PORT_BASE in the Pwtfile: the router does not read it and would also listen on 15000.
    await pwt('config', 'base_port', String(firstPort))
    for (const { dir } of worktrees) await pwt('--no-input', 'adopt', dir)
    // The idle timer stays off, so nothing sleeps except when the run asks for it.
    await pwt('router', 'config', 'idle_minutes', '0')
    await pwt('router', 'up', '--port', String(await freePort()))

    return {
      url: ({ branch }) => pwt('router', 'url', branch),
      async start({ branch }) {
        started.add(branch)
        await pwt('server', branch, '--bg')
      },
      async sleep({ branch }) {
        await pwt('sleep', branch)
      },
      async teardown(failed) {
        // All at once, like the other tools. `pwt sleep` changes only the files of its own server.
        // --force: a request that is still closing must not keep a server alive here.
        await Promise.all([...started].map((branch) => pwt('sleep', branch, '--force').catch(failed)))
        await pwt('router', 'down').catch(failed)
      },
    }
  },
}
