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
  const readMark = () => client.get(ownerKey(redisNamespace))
  const mark = await readMark()
  if (mark === owner) return 'ours'
  if (mark !== null) return 'foreign'
  if (!(await keysIn(client, redisNamespace)).length) return 'empty'
  // The API and the worker can start at the same moment, so the other one may have marked it since.
  return (await readMark()) === owner ? 'ours' : 'foreign'
}

// Marks an empty namespace. Returns false if it has been marked since it was checked.
export const claimNamespace = async (client, { redisNamespace, owner }) =>
  (await client.set(ownerKey(redisNamespace), owner, { NX: true })) === 'OK'
