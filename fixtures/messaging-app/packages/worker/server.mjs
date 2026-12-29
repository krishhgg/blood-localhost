// Takes one job at a time from Redis, asks the model for a summary of what is left, and stores it.
// A job stays in the processing list until it is finished, so a killed worker does not lose it.
import { openRedis } from '@fixture/shared/redis.mjs'
import { openResources } from '@fixture/shared/resources.mjs'
import { serve } from '@fixture/shared/service.mjs'
import { readSettings } from '@fixture/shared/settings.mjs'

const MAX_ATTEMPTS = 3
const modelUrl = process.env.MODEL_URL
if (!modelUrl) throw new Error('MODEL_URL is required')

const settings = await readSettings()
const { redisNamespace, queue } = settings
const processing = `${queue}:processing`
const { db, redis } = await openResources(settings)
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

// Calls the model once, stores the outcome and returns the new status.
async function attempt(job) {
  try {
    const { text, usage, cost_microusd: cost } = await summarize(job)
    await db.query(
      `update jobs set status = 'done', attempts = $1, summary = $2, input_tokens = $3,
       output_tokens = $4, cost_microusd = $5 where id = $6`,
      [job.attempt, text, usage.input_tokens, usage.output_tokens, cost, job.id],
    )
    console.log(`job ${job.id} done on attempt ${job.attempt}`)
    return 'done'
  } catch (error) {
    console.error(`job ${job.id} attempt ${job.attempt} failed: ${error.message}`)
    const status = job.attempt < MAX_ATTEMPTS ? 'retrying' : 'failed'
    await db.query('update jobs set status = $1, attempts = $2 where id = $3', [status, job.attempt, job.id])
    return status
  }
}

async function run(raw) {
  const job = JSON.parse(raw)
  // A worker that was killed can have stored the outcome of this attempt without removing the entry.
  const [{ status: stored, attempts } = {}] = await db.query('select status, attempts from jobs where id = $1', [job.id])
  const status = attempts >= job.attempt ? stored : await attempt(job)
  const done = redis.multi().lRem(processing, 1, raw)
  // After a later attempt this is a late copy of the entry, and the retry is already queued.
  const late = attempts > job.attempt
  if (status === 'retrying' && !late) done.lPush(queue, JSON.stringify({ ...job, attempt: job.attempt + 1 }))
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
