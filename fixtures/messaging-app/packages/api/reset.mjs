// Puts the database and this app's Redis keys back to their starting state. Stop the app first.
// It only touches a database and a namespace that carry this owner's mark from when they were created.
import { openDatabase } from '@fixture/shared/database.mjs'
import { keysIn, namespaceState, openRedis } from '@fixture/shared/redis.mjs'
import { readSettings } from '@fixture/shared/settings.mjs'
import { reseed } from './seed.mjs'

const settings = await readSettings()
const { owner, redisNamespace, queue } = settings
const refuse = (what) => {
  throw new Error(`refusing to reset ${what}, because ${owner} did not create it`)
}

const db = await openDatabase(settings)
try {
  const redis = await openRedis(settings.redisUrl)
  try {
    if ((await db.state(owner)) !== 'ours') refuse(db.name)
    if ((await namespaceState(redis, settings)) !== 'ours') refuse(`the Redis namespace ${redisNamespace}`)
    await reseed(db)
    // Only the keys the app writes. A longer namespace can start with this one, even with its sidebar
    // keys, so those have to end in a user number.
    const sidebar = `${redisNamespace}:sidebar`
    const cached = (await keysIn(redis, sidebar)).filter((key) => /^:\d+$/.test(key.slice(sidebar.length)))
    await redis.del([...cached, queue, `${queue}:processing`])
  } finally {
    redis.destroy()
  }
} finally {
  await db.close()
}
console.log(`reset ${db.name} and ${redisNamespace}`)
