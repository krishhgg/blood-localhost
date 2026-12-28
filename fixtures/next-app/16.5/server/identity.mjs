// Works out which worktree this process is serving. Read on every request, because a branch can
// change underneath a running dev server.
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { realpath } from 'node:fs/promises'
import { promisify } from 'node:util'

const run = promisify(execFile)

async function git(dir, ...args) {
  const { stdout } = await run('git', ['-C', dir, ...args])
  return stdout.trimEnd()
}

export async function readIdentity(dir, resources = {}) {
  const [paths, revision, branch] = await Promise.all([
    git(dir, 'rev-parse', '--path-format=absolute', '--show-toplevel', '--git-dir'),
    git(dir, 'rev-parse', '--verify', 'HEAD'),
    git(dir, 'symbolic-ref', '--short', '-q', 'HEAD').catch((error) => {
      if (error.code === 1) return null // detached HEAD
      throw error
    }),
  ])
  const real = await Promise.all(paths.split('\n').map((path) => realpath(path)))
  // A hash, so the marker is unique per worktree without printing a local path.
  const marker = `wt-${createHash('sha256').update(real.join('\0')).digest('hex').slice(0, 12)}`
  return {
    branch,
    revision,
    marker,
    pid: process.pid,
    database: resources.database ?? null,
    redisNamespace: resources.redisNamespace ?? null,
    queue: resources.queue ?? null,
  }
}
