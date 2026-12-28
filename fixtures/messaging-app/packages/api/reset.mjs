// Puts the database and this app's Redis keys back to their starting state. Stop the app first.
import { openDatabase } from '@fixture/shared/database.mjs'
import { openRedis } from '@fixture/shared/redis.mjs'
import { readSettings } from '@fixture/shared/settings.mjs'
import { reseed } from './seed.mjs'

const settings = await readSettings()
const db = await openDatabase(settings)
const redis = await openRedis(settings.redisUrl)
await db.migrate()
await reseed(db)
const keys = [settings.queue, `${settings.queue}:processing`]
for await (const batch of redis.scanIterator({ MATCH: `${settings.redisNamespace}:*` })) keys.push(...batch)
await redis.del(keys)
await redis.close()
await db.close()
console.log(`reset ${db.name} and ${settings.redisNamespace}`)
