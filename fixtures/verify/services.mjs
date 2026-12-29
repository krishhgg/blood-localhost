// The databases and Redis namespaces of one run. Every name is random and recorded before it is
// created, and only recorded names are ever removed.
import { randomBytes } from 'node:crypto'
import { createClient } from '@redis/client'
import pg from 'pg'
import { runEach } from './cleanup.mjs'

const TIMEOUT_MS = 5000

export const randomName = () => `fixture_${randomBytes(6).toString('hex')}`

export function parseUrl(option, text) {
  // The error from `new URL` would print the address, which can hold a password.
  if (!URL.canParse(text)) throw new Error(`${option} is not a valid URL`)
  return new URL(text)
}

export async function withPostgres(url, use) {
  // `pg` fills in whatever the address leaves out from PGSSLMODE, PGOPTIONS and similar variables.
  for (const name of Object.keys(process.env)) if (name.startsWith('PG')) delete process.env[name]
  const client = new pg.Client({
    connectionString: url,
    connectionTimeoutMillis: TIMEOUT_MS,
    query_timeout: 2 * TIMEOUT_MS,
  })
  client.on('error', () => {}) // a lost connection also fails the query that is waiting for it
  try {
    await client.connect()
    return await use(client)
  } finally {
    // Not awaited: a server that stopped answering must not hold up the rest.
    client.end().catch(() => {})
  }
}

export async function withRedis(url, use) {
  const client = createClient({ url, socket: { connectTimeout: TIMEOUT_MS, reconnectStrategy: false } })
  client.on('error', () => {}) // also rejects the command that is waiting
  // For the connection and the use of it, so a server that never answers cannot hold up a run.
  const timer = setTimeout(() => client.destroy(), 2 * TIMEOUT_MS)
  try {
    await client.connect()
    return await use(client)
  } finally {
    clearTimeout(timer)
    if (client.isOpen) client.destroy()
  }
}

export async function keysIn(client, namespace) {
  const keys = []
  const pattern = `${namespace.replace(/[\\*?[\]]/g, '\\$&')}:*`
  for await (const batch of client.scanIterator({ MATCH: pattern })) keys.push(...batch)
  return keys.sort()
}

export function messagingServices({ redisUrl, postgresUrl, run = randomName(), databaseName = randomName }) {
  const databases = []
  const namespaces = []

  async function dropDatabase(name) {
    await withPostgres(postgresUrl, (client) => client.query(`drop database if exists ${name} with (force)`))
  }

  async function deleteNamespace(namespace) {
    await withRedis(redisUrl, async (client) => {
      const owner = `${namespace}:owner`
      const keys = await keysIn(client, namespace)
      if (!keys.length) return
      if ((await client.get(owner)) !== run) throw new Error('its owner mark is missing, so nothing was deleted')
      const rest = keys.filter((key) => key !== owner)
      if (rest.length) await client.del(rest)
      await client.del(owner) // last, so that an interrupted cleanup can be repeated
    })
  }

  return {
    run,
    // Gives each worktree its own environment. Call `remove` afterwards, also when this fails.
    async create(worktrees) {
      parseUrl('--redis-url', redisUrl)
      if (postgresUrl) parseUrl('--postgres-url', postgresUrl)
      for (const worktree of worktrees) {
        const namespace = `${run}:${worktree.branch}`
        worktree.env = { FIXTURE_RUN: run, REDIS_URL: redisUrl, REDIS_NAMESPACE: namespace }
        if (postgresUrl) {
          const name = databaseName()
          await withPostgres(postgresUrl, async (client) => {
            databases.push(name)
            await client.query(`create database ${name}`).catch((error) => {
              if (error.code === '42P04') databases.pop() // it exists, so it is not ours
              throw error
            })
          })
          const url = new URL(postgresUrl)
          url.pathname = `/${name}`
          worktree.env.DATABASE_URL = url.href
        }
        await withRedis(redisUrl, async (client) => {
          if ((await keysIn(client, namespace)).length) throw new Error(`Redis namespace ${namespace} already holds keys`)
          namespaces.push(namespace)
          if ((await client.set(`${namespace}:owner`, run, { NX: true })) !== 'OK') {
            namespaces.pop() // it exists, so it is not ours
            throw new Error(`Redis namespace ${namespace} is already marked`)
          }
        })
      }
    },
    removals: () => [
      ...databases.map((name) => [`database ${name}`, () => dropDatabase(name)]),
      ...namespaces.map((name) => [`Redis keys ${name}:*`, () => deleteNamespace(name)]),
    ],
    remove() {
      return runEach(this.removals())
    },
  }
}
