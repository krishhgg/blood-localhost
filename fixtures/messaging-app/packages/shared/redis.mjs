import { createClient } from '@redis/client'

export async function openRedis(url) {
  const client = createClient({ url })
  client.on('error', (error) => console.error('redis:', error.message))
  await client.connect()
  return client
}

export const sidebarKey = (namespace, id) => `${namespace}:sidebar:${id}`
