import { createClient } from '@redis/client'

const CONNECT_TIMEOUT_MS = 5000

// The first connection either works or fails quickly. Later ones are retried for about five seconds.
export async function openRedis(url) {
  let connected = false
  const client = createClient({
    url,
    socket: {
      connectTimeout: CONNECT_TIMEOUT_MS,
      reconnectStrategy: (retries) => (connected && retries < 20 ? 250 : false),
    },
  })
  client.on('error', (error) => console.error('redis:', error.message || error.code))
  // `connectTimeout` ends when the socket opens. This also covers a server that never answers.
  const timer = setTimeout(() => client.destroy(), 2 * CONNECT_TIMEOUT_MS)
  try {
    await client.connect()
  } finally {
    clearTimeout(timer)
  }
  connected = true
  return client
}

export const sidebarKey = (namespace, id) => `${namespace}:sidebar:${id}`
export const ownerKey = (namespace) => `${namespace}:owner`

export async function keysIn(client, namespace) {
  const keys = []
  const pattern = `${namespace.replace(/[\\*?[\]]/g, '\\$&')}:*`
  for await (const batch of client.scanIterator({ MATCH: pattern })) keys.push(...batch)
  return keys
}

// Marks an empty namespace as created by this fixture, and refuses one that holds other data.
export async function claimNamespace(client, { redisNamespace, owner }) {
  const key = ownerKey(redisNamespace)
  if (await client.exists(key)) return
  if ((await keysIn(client, redisNamespace)).length) {
    throw new Error(`Redis namespace ${redisNamespace} holds keys that this fixture did not create`)
  }
  await client.set(key, owner, { NX: true })
}
