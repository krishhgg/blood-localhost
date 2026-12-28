import { setTimeout as sleep } from 'node:timers/promises'

export const reason = (error) => error?.message || error?.code || String(error)

// Runs every step, whatever happens to the others, and returns what went wrong.
//   steps: [['what is being removed', async () => ...]]
export async function runEach(steps, timeoutMs = 30_000) {
  const failures = []
  await Promise.all(
    steps.map(async ([what, step]) => {
      const abort = new AbortController()
      const timeout = sleep(timeoutMs, null, { signal: abort.signal }).then(() => {
        throw new Error(`no result after ${timeoutMs} ms`)
      })
      try {
        await Promise.race([step(), timeout])
      } catch (error) {
        failures.push(`${what}: ${reason(error)}`)
      } finally {
        abort.abort()
        timeout.catch(() => {})
      }
    }),
  )
  return failures
}
