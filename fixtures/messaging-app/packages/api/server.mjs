import { randomUUID } from 'node:crypto'
import { openDatabase } from '@fixture/shared/database.mjs'
import { claimNamespace, openRedis, sidebarKey } from '@fixture/shared/redis.mjs'
import { HttpError, serve } from '@fixture/shared/service.mjs'
import { readDeleteMode, readSettings } from '@fixture/shared/settings.mjs'
import { seedIfEmpty } from './seed.mjs'

const settings = await readSettings()
const { redisNamespace, queue } = settings
const deleteMode = await readDeleteMode()
const db = await openDatabase(settings)
const redis = await openRedis(settings.redisUrl)
await db.claim(settings.owner)
await claimNamespace(redis, settings)
await seedIfEmpty(db)

async function currentUser(req) {
  const id = Number(/(?:^|; )fixture_user=(\d+)/.exec(req.headers.cookie ?? '')?.[1] ?? 1)
  const [user] = await db.query('select id, name from users where id = $1', [id])
  if (!user) throw new HttpError(401, 'unknown user')
  return user
}

async function ownConversation(req, id) {
  const user = await currentUser(req)
  const [conversation] = /^\d{1,9}$/.test(id)
    ? await db.query('select id, title from conversations where id = $1 and user_id = $2', [Number(id), user.id])
    : []
  if (!conversation) throw new HttpError(404, 'no such conversation')
  return { user, conversation }
}

const countWrites = async () => Number((await db.query('select count(*) as count from writes'))[0].count)

await serve({
  name: 'api',
  resources: { database: db.name, redisNamespace, queue },
  close: async () => {
    await redis.close()
    await db.close()
  },
  routes: {
    'GET /api/writes': async () => ({ body: { count: await countWrites() } }),
    'POST /api/writes': async () => {
      const id = randomUUID()
      await db.query('insert into writes (id) values ($1)', [id])
      return { status: 201, body: { id, count: await countWrites() } }
    },

    'GET /api/session': async ({ req }) => ({
      body: {
        user: await currentUser(req),
        users: await db.query('select id, name from users order by id'),
        deleteMode,
      },
    }),
    'POST /api/session': async ({ body }) => {
      const [user] = await db.query('select id, name from users where id = $1', [Number(body.userId)])
      if (!user) throw new HttpError(400, 'unknown user')
      const cookie = `fixture_user=${user.id}; Path=/; HttpOnly; SameSite=Lax`
      return { body: { user }, headers: { 'set-cookie': cookie } }
    },

    // The sidebar. Read through Redis.
    'GET /api/conversations': async ({ req }) => {
      const user = await currentUser(req)
      const key = sidebarKey(redisNamespace, user.id)
      const cached = await redis.get(key)
      if (cached) return { body: JSON.parse(cached), headers: { 'x-cache': 'hit' } }
      const conversations = await db.query(
        'select id, title from conversations where user_id = $1 order by id',
        [user.id],
      )
      await redis.set(key, JSON.stringify(conversations), { EX: 3600 })
      return { body: conversations, headers: { 'x-cache': 'miss' } }
    },
    'GET /api/conversations/:id': async ({ req, params }) => {
      const { conversation } = await ownConversation(req, params.id)
      const messages = await db.query(
        'select id, author, body from messages where conversation_id = $1 order by position',
        [conversation.id],
      )
      return { body: { ...conversation, messages } }
    },
    'POST /api/conversations/:id/messages': async ({ req, params, body }) => {
      const { user, conversation } = await ownConversation(req, params.id)
      if (typeof body.body !== 'string' || !body.body.trim()) throw new HttpError(400, 'body is required')
      const id = randomUUID()
      await db.query(
        `insert into messages (id, conversation_id, author, body, position)
         select $1, cast($2 as integer), $3, $4, coalesce(max(position), -1) + 1
         from messages where conversation_id = $2`,
        [id, conversation.id, user.name, body.body],
      )
      return { status: 201, body: { id } }
    },
    'DELETE /api/conversations/:id': async ({ req, params }) => {
      const { user, conversation } = await ownConversation(req, params.id)
      const jobId = randomUUID()
      await db.batch([
        ['delete from messages where conversation_id = $1', [conversation.id]],
        ['delete from conversations where id = $1', [conversation.id]],
        [
          `insert into jobs (id, user_id, status, attempts, position)
           select $1, cast($2 as integer), 'queued', 0, count(*) from jobs`,
          [jobId, user.id],
        ],
      ])
      // The switchable bug. The sidebar is cached per user, but the broken version clears the key
      // for the conversation ID, so the deleted conversation stays in the cached list.
      await redis.del(sidebarKey(redisNamespace, deleteMode === 'fixed' ? user.id : conversation.id))
      await redis.lPush(queue, JSON.stringify({ id: jobId, userId: user.id, attempt: 1 }))
      return { body: { deleted: conversation.id, jobId } }
    },

    'GET /api/jobs': async ({ req }) => {
      const user = await currentUser(req)
      return {
        body: await db.query(
          `select id, status, attempts, summary, input_tokens, output_tokens, cost_microusd
           from jobs where user_id = $1 order by position`,
          [user.id],
        ),
      }
    },
  },
})
