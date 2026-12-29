// Builds a throwaway Git repository from one fixture, with a second worktree on its own branch.
import { execFile } from 'node:child_process'
import { copyFile, mkdir, mkdtemp, readFile, realpath, rename, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { promisify } from 'node:util'
import { childEnvironment } from './environment.mjs'
import { startProcess } from './processes.mjs'

const run = promisify(execFile)

export async function git(dir, ...args) {
  const { stdout } = await run('git', ['-C', dir, ...args], { env: childEnvironment() })
  return stdout.trimEnd()
}

// `onFolder` gets the folder and its removal before anything is put in it. `signal` ends the installs.
export async function createWorkspace(fixtureDir, { onFolder = () => {}, ...options }) {
  const root = await realpath(await mkdtemp(join(process.env.FIXTURE_TMPDIR ?? tmpdir(), 'bdev-fixture-')))
  const remove = () => rm(root, { recursive: true, force: true })
  onFolder({ root, remove })
  try {
    return { root, remove, worktrees: await createWorktrees(root, fixtureDir, options) }
  } catch (error) {
    await remove()
    throw error
  }
}

async function createWorktrees(root, fixtureDir, { branches, hotEditFile, signal }) {
  const main = join(root, 'main')
  await mkdir(main)
  // Only what Git would track, so a stray node_modules or database never leaks into a run.
  const files = await git(fixtureDir, 'ls-files', '--cached', '--others', '--exclude-standard')
  for (const file of files.split('\n')) {
    await mkdir(dirname(join(main, file)), { recursive: true })
    await copyFile(join(fixtureDir, file), join(main, file))
  }
  await git(main, 'init', '--quiet', '--initial-branch=main')
  await git(main, 'config', 'user.name', 'Fixture')
  await git(main, 'config', 'user.email', 'fixture@example.test')
  await git(main, 'config', 'commit.gpgsign', 'false')
  await git(main, 'add', '--all')
  await git(main, 'commit', '--quiet', '--message', 'fixture')

  const worktrees = [{ branch: 'main', dir: main }]
  for (const branch of branches) {
    const dir = join(root, branch)
    await git(main, 'worktree', 'add', '--quiet', '-b', branch, dir)
    worktrees.push({ branch, dir })
  }
  // Each branch commits its own text, so a page built from the wrong checkout is visibly wrong.
  for (const worktree of worktrees) {
    worktree.hotEditPath = join(worktree.dir, hotEditFile)
    worktree.text = `${worktree.branch} edit-0`
    await replaceInFile(worktree.hotEditPath, 'edit-0', worktree.text)
    await git(worktree.dir, 'commit', '--quiet', '--all', '--message', `label ${worktree.branch}`)
    worktree.revision = await git(worktree.dir, 'rev-parse', 'HEAD')
  }
  await installAll(worktrees, signal)
  return worktrees
}

// One failure ends the other installs, and every one has ended when this returns.
async function installAll(worktrees, signal) {
  const failed = new AbortController()
  const either = AbortSignal.any([failed.signal, ...(signal ? [signal] : [])])
  const reasons = new Set()
  await Promise.all(
    worktrees.map(({ dir }) =>
      install(dir, either).catch((error) => {
        reasons.add(error)
        failed.abort(error)
      }),
    ),
  )
  // An interruption is only the answer if nothing else went wrong, such as an npm that stayed.
  const others = [...reasons].filter((error) => error !== signal?.reason)
  if (others.length > 1) throw new Error(others.map(({ message }) => message).join('\n'), { cause: others[0] })
  for (const error of others.length ? others : reasons) throw error
}

async function install(dir, signal) {
  signal.throwIfAborted()
  const args = ['ci', '--ignore-scripts', '--no-audit', '--no-fund', '--prefer-offline']
  const npm = startProcess('npm', args, { cwd: dir, env: childEnvironment() })
  let stop
  const aborted = new Promise((_, reject) => {
    stop = () => npm.kill().then(() => reject(signal.reason), reject)
  })
  signal.addEventListener('abort', stop)
  try {
    const { code, signal: killedBy, error } = await Promise.race([npm.exited, aborted])
    if (signal.aborted) await aborted // the folder is removed next, so npm has to be gone
    if (code !== 0) throw new Error(`npm ci failed (${error ?? killedBy ?? code}):\n${npm.output()}`)
  } finally {
    signal.removeEventListener('abort', stop)
  }
}

// Saves through a rename, as many editors do. Writing in place empties the file first, and a dev
// server that reads it at that moment keeps serving the empty version.
export async function replaceInFile(path, from, to) {
  const before = await readFile(path, 'utf8')
  if (before.split(from).length !== 2) throw new Error(`expected exactly one "${from}" in ${path}`)
  await writeFile(`${path}.tmp`, before.replace(from, () => to))
  try {
    await rename(`${path}.tmp`, path)
  } catch (error) {
    await rm(`${path}.tmp`, { force: true })
    throw error
  }
}
