// Opens the Redis namespace and the database for the API and the worker, and marks them as this
// fixture's when they are new. Nothing is written until both have been checked.
import { openDatabase } from './database.mjs'
import { claimNamespace, namespaceState, openRedis } from './redis.mjs'

export async function openResources(settings) {
  const { owner, redisUrl, redisNamespace } = settings
  const refuse = (what) => {
    throw new Error(`${what} holds data that ${owner} did not create`)
  }
  const redis = await openRedis(redisUrl)
  const namespace = await namespaceState(redis, settings)
  if (namespace === 'foreign') refuse(`Redis namespace ${redisNamespace}`)
  const db = await openDatabase(settings)
  const database = await db.state(owner)
  if (database === 'foreign') refuse(db.name)

  // The API and the worker can start at the same moment. The one that comes second finds the data
  // marked after all, and goes on if the mark is its own.
  if (namespace === 'empty' && !(await claimNamespace(redis, settings))) {
    if ((await namespaceState(redis, settings)) !== 'ours') refuse(`Redis namespace ${redisNamespace}`)
  }
  if (database === 'empty') {
    await db.create(owner).catch(async (error) => {
      const state = await db.state(owner)
      if (state === 'foreign') refuse(db.name)
      if (state !== 'ours') throw error
    })
  }
  return { db, redis }
}
