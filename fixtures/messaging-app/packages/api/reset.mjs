// Puts the database and this app's Redis keys back to their starting state. Stop the app first.
// It only touches a database and a namespace that carry this owner's mark from when they were created.
import { access } from 'node:fs/promises'
import { openDatabase } from '@fixture/shared/database.mjs'
import { keysIn, openRedis, ownerKey } from '@fixture/shared/redis.mjs'
import { readSettings } from '@fixture/shared/settings.mjs'
import { reseed } from './seed.mjs'

const settings = await readSettings()
const { owner, redisNamespace } = settings
const refuse = (what) => {
  throw new Error(`refusing to reset ${what}, because ${owner} did not create it`)
}

if (!settings.queue.startsWith(`${redisNamespace}:`)) refuse(`the queue ${settings.queue}`)
if (!settings.databaseUrl) await access(settings.sqlitePath) // opening it would create it
const db = await openDatabase(settings)
try {
  const redis = await openRedis(settings.redisUrl)
  try {
    if ((await db.owner()) !== owner) refuse(db.name)
    if ((await redis.get(ownerKey(redisNamespace))) !== owner) refuse(`the Redis namespace ${redisNamespace}`)
    await reseed(db)
    const keys = (await keysIn(redis, redisNamespace)).filter((key) => key !== ownerKey(redisNamespace))
    if (keys.length) await redis.del(keys)
  } finally {
    redis.destroy()
  }
} finally {
  await db.close()
}
console.log(`reset ${db.name} and ${redisNamespace}`)
