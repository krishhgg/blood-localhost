// Every name the app uses comes from the environment. Without one, the name contains the worktree
// marker, so two worktrees never share data by accident.
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { readIdentity } from './identity.mjs'

export const appDir = join(import.meta.dirname, '..', '..')

export const DELETE_MODES = ['bug', 'fixed', 'cosmetic']

export async function readSettings(env = process.env) {
  const { marker } = await readIdentity(appDir)
  const redisNamespace = env.REDIS_NAMESPACE || `messaging:${marker}`
  return {
    databaseUrl: env.DATABASE_URL || null,
    sqlitePath: env.SQLITE_PATH || join(appDir, '.fixture-data', `messaging-${marker}.sqlite`),
    redisUrl: env.REDIS_URL || 'redis://127.0.0.1:6379',
    redisNamespace,
    queue: env.QUEUE_NAME || `${redisNamespace}:jobs`,
  }
}

export async function readDeleteMode(env = process.env) {
  const config = JSON.parse(await readFile(join(appDir, 'fixture.config.json'), 'utf8'))
  const mode = env.DELETE_MODE || config.deleteMode
  if (!DELETE_MODES.includes(mode)) throw new Error(`deleteMode must be one of ${DELETE_MODES.join(', ')}`)
  return mode
}
