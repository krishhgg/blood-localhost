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

export async function namespaceState(client, { redisNamespace, owner }) {
  const mark = await client.get(ownerKey(redisNamespace))
  if (mark === owner) return 'ours'
  return mark === null && !(await keysIn(client, redisNamespace)).length ? 'empty' : 'foreign'
}

// Marks an empty namespace. Fails if someone else has marked it since it was checked.
export async function claimNamespace(client, { redisNamespace, owner }) {
  if ((await client.set(ownerKey(redisNamespace), owner, { NX: true })) !== 'OK') {
    throw new Error(`Redis namespace ${redisNamespace} was just marked by a process that ${owner} did not create`)
  }
}
