// Builds a throwaway Git repository from one fixture, with a second worktree on its own branch.
import { execFile } from 'node:child_process'
import { copyFile, mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { promisify } from 'node:util'

const run = promisify(execFile)

export async function git(dir, ...args) {
  const { stdout } = await run('git', ['-C', dir, ...args])
  return stdout.trimEnd()
}

export async function createWorkspace(fixtureDir, { branches, hotEditFile }) {
  const root = await realpath(await mkdtemp(join(process.env.FIXTURE_TMPDIR ?? tmpdir(), 'bdev-fixture-')))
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
  await Promise.all(
    worktrees.map(({ dir }) => run('npm', ['ci', '--no-audit', '--no-fund', '--prefer-offline'], { cwd: dir })),
  )
  return { root, worktrees, remove: () => rm(root, { recursive: true, force: true }) }
}

export async function replaceInFile(path, from, to) {
  const before = await readFile(path, 'utf8')
  if (before.split(from).length !== 2) throw new Error(`expected exactly one "${from}" in ${path}`)
  await writeFile(path, before.replace(from, () => to))
}
