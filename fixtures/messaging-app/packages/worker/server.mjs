// Takes one job at a time from Redis, asks the model for a summary of what is left, and stores it.
// A job stays in the processing list until it is finished, so a killed worker does not lose it.
import { openDatabase } from '@fixture/shared/database.mjs'
import { openRedis } from '@fixture/shared/redis.mjs'
import { serve } from '@fixture/shared/service.mjs'
import { readSettings } from '@fixture/shared/settings.mjs'

const MAX_ATTEMPTS = 3
const modelUrl = process.env.MODEL_URL
if (!modelUrl) throw new Error('MODEL_URL is required')

const settings = await readSettings()
const { redisNamespace, queue } = settings
const processing = `${queue}:processing`
const db = await openDatabase(settings)
await db.claim(settings.owner)
const redis = await openRedis(settings.redisUrl)
const blocking = await openRedis(settings.redisUrl)

async function summarize({ userId, attempt }) {
  const rows = await db.query(
    `select c.title, m.body from conversations c join messages m on m.conversation_id = c.id
     where c.user_id = $1 order by c.id, m.position`,
    [userId],
  )
  const response = await fetch(`${modelUrl}/v1/summarize`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-attempt': String(attempt) },
    body: JSON.stringify({ messages: rows.map(({ title, body }) => `${title}: ${body}`) }),
  })
  if (!response.ok) throw new Error(`model returned ${response.status}`)
  return response.json()
}

async function run(raw) {
  const job = JSON.parse(raw)
  let next = null
  try {
    const { text, usage, cost_microusd: cost } = await summarize(job)
    await db.query(
      `update jobs set status = 'done', attempts = $1, summary = $2, input_tokens = $3,
       output_tokens = $4, cost_microusd = $5 where id = $6`,
      [job.attempt, text, usage.input_tokens, usage.output_tokens, cost, job.id],
    )
    console.log(`job ${job.id} done on attempt ${job.attempt}`)
  } catch (error) {
    const retry = job.attempt < MAX_ATTEMPTS
    console.error(`job ${job.id} attempt ${job.attempt} failed: ${error.message}`)
    await db.query('update jobs set status = $1, attempts = $2 where id = $3', [
      retry ? 'retrying' : 'failed',
      job.attempt,
      job.id,
    ])
    if (retry) next = JSON.stringify({ ...job, attempt: job.attempt + 1 })
  }
  const done = redis.multi().lRem(processing, 1, raw)
  if (next) done.lPush(queue, next)
  await done.exec()
}

let stopping = false
async function work() {
  // Jobs a previous worker had taken but not finished.
  while (await redis.lMove(processing, queue, 'LEFT', 'RIGHT'));
  while (!stopping) {
    const raw = await blocking.blMove(queue, processing, 'RIGHT', 'LEFT', 0).catch((error) => {
      if (!stopping) throw error
    })
    if (raw) await run(raw)
  }
}
const working = work()

await serve({
  name: 'worker',
  resources: { database: db.name, redisNamespace, queue },
  close: async () => {
    stopping = true
    blocking.destroy()
    await working
    await redis.close()
    await db.close()
  },
})
