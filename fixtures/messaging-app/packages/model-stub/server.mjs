// Stands in for a paid model API. The answer, token counts and cost depend only on the request.
import { HttpError, serve } from '@fixture/shared/service.mjs'

const MODEL = 'stub-summarizer-1'
const MICROUSD_PER_TOKEN = { input: 3, output: 15 }
const failFirst = process.env.MODEL_FAIL_FIRST === '1'
const totals = { calls: 0, failed: 0, cost_microusd: 0 }

const countTokens = (text) => text.split(/\s+/).filter(Boolean).length

await serve({
  name: 'model-stub',
  routes: {
    'GET /v1/usage': () => ({ body: totals }),
    'POST /v1/summarize': ({ req, body }) => {
      totals.calls += 1
      if (failFirst && req.headers['x-attempt'] === '1') {
        totals.failed += 1
        throw new HttpError(503, 'stubbed failure on the first attempt')
      }
      const text = `${body.messages.length} messages remain.`
      const usage = {
        input_tokens: countTokens(body.messages.join('\n')),
        output_tokens: countTokens(text),
      }
      const cost = usage.input_tokens * MICROUSD_PER_TOKEN.input + usage.output_tokens * MICROUSD_PER_TOKEN.output
      totals.cost_microusd += cost
      return { body: { model: MODEL, text, usage, cost_microusd: cost } }
    },
  },
})
