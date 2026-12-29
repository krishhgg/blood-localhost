// When a run counts. These limits were fixed before the first real measurement. README.md
// says why, and what changed after it.
// Nothing here looks at how fast or how small a tool was, only at what the rest of the machine did.
import { median } from './stats.mjs'

export const RULES = {
  // Every cell (one tool, one number of worktrees, one mode) needs this many valid runs.
  valid_runs: 10,
  // After this many invalid runs in a row, a cell goes to the end of its round.
  in_a_row: 5,
  // The whole measurement, with all waiting and interruptions. Then it ends as incomplete.
  max_hours: 24,
  // Each round holds every cell once, in an order shuffled with this seed.
  seed: 1,

  // Before a run: all of the last readings, one per second, have to be fine.
  quiet_readings: 10,
  start_others_cpu: 0.25, // CPU used by everything that is not part of the run, as a share of all cores
  start_memory_mb: 16 * 1024, // available memory
  // One tool has clearly more invalid runs than the others if chance explains it less often than this.
  selection_chance: 0.05,

  // During a run, from setup to the end of teardown.
  run_others_cpu: 0.25, // on average over the run
  burst_others_cpu: 0.5, // on average over any `burst_readings` in a row
  burst_readings: 5,
  run_memory_mb: 12 * 1024, // in every reading
  run_swapped_mb: 25, // read from and written to swap by the whole machine
  file_event_ms: 5, // how long the system takes to report a changed file, before and after the steps
  network_changed_requests: 0, // that Chromium dropped, because an interface appeared or disappeared
  max_gap_seconds: 3, // without a reading nobody knows what the machine did
}

// A trial shows that everything works. It starts on a busy machine too, never cuts a run short and
// counts every run. The limits are finite, because the raw file is JSON.
export const TRIAL = {
  start_others_cpu: 1, start_memory_mb: 0, burst_others_cpu: 1, run_memory_mb: 0, run_swapped_mb: Number.MAX_SAFE_INTEGER,
  network_changed_requests: Number.MAX_SAFE_INTEGER,
}

const mean = (values) => values.reduce((sum, value) => sum + value, 0) / values.length
const percent = (share) => `${Math.round(share * 100)}%`

// Why a run may not start yet. Empty means go.
//   readings: [{ at, seconds, others_cpu, memory_available_mb, swapped_mb }, ...], oldest first
export function reasonsToWait(readings, rules = RULES) {
  const last = readings.slice(-rules.quiet_readings)
  if (last.length < rules.quiet_readings) return ['too few readings']
  const reasons = []
  const cpu = mean(last.map(({ others_cpu }) => others_cpu))
  if (cpu > rules.start_others_cpu) reasons.push(`others use ${percent(cpu)} of the CPU`)
  const memory = Math.min(...last.map(({ memory_available_mb }) => memory_available_mb))
  if (memory < rules.start_memory_mb) reasons.push(`only ${memory} MB of memory available`)
  return reasons
}

// What already makes a run invalid, whatever happens in the rest of it.
//   networkChanges: requests that Chromium dropped because the network of the machine changed
export function reasonsToStop(readings, rules = RULES, networkChanges = 0) {
  const reasons = []
  if (networkChanges > rules.network_changed_requests) {
    reasons.push(`the network of the machine changed, and Chromium dropped ${networkChanges} request${networkChanges === 1 ? '' : 's'}`)
  }
  let burst = 0
  for (let end = rules.burst_readings; end <= readings.length; end++) {
    burst = Math.max(burst, mean(readings.slice(end - rules.burst_readings, end).map(({ others_cpu }) => others_cpu)))
  }
  if (burst > rules.burst_others_cpu) {
    reasons.push(`others used ${percent(burst)} of the CPU for ${rules.burst_readings} seconds`)
  }
  const memory = Math.min(...readings.map(({ memory_available_mb }) => memory_available_mb))
  if (memory < rules.run_memory_mb) reasons.push(`only ${memory} MB of memory available`)
  const swapped = readings.reduce((sum, { swapped_mb }) => sum + swapped_mb, 0)
  if (swapped > rules.run_swapped_mb) reasons.push(`the machine swapped ${Math.round(swapped)} MB`)
  return reasons
}

// Everything that makes a finished run invalid. Empty means valid.
//   from, to: when the run began and ended, on the same clock as `at`
export function reasonsInvalid({ readings, from, to, fileEvents, networkChanges }, rules = RULES) {
  const reasons = reasonsToStop(readings, rules, networkChanges)
  const times = [from, ...readings.map(({ at }) => at), to]
  const gap = Math.max(...times.slice(1).map((time, i) => time - times[i])) / 1000
  if (!readings.length || gap > rules.max_gap_seconds) reasons.push(`no reading for ${gap.toFixed(1)} seconds`)
  if (readings.length) {
    const cpu = mean(readings.map(({ others_cpu }) => others_cpu))
    if (cpu > rules.run_others_cpu) reasons.push(`others used ${percent(cpu)} of the CPU on average`)
  }
  for (const [when, ms] of Object.entries(fileEvents)) {
    if (ms > rules.file_event_ms) reasons.push(`the machine took ${ms.toFixed(1)} ms to report a changed file ${when} the run`)
  }
  return reasons
}

// The same shuffle for everyone who uses the same seed.
export function shuffler(seed) {
  let state = seed >>> 0
  const random = () => {
    state = (state + 0x6d2b79f5) >>> 0
    let t = Math.imul(state ^ (state >>> 15), state | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32
  }
  return (items) => {
    const list = [...items]
    for (let i = list.length - 1; i > 0; i--) {
      const j = Math.floor(random() * (i + 1))
      ;[list[i], list[j]] = [list[j], list[i]]
    }
    return list
  }
}

// Runs every cell once per round. `attempt` performs one run and returns its record.
//   invalid: repeated after a new quiet moment. After rules.in_a_row invalid runs in a row the cell goes
//            to the end of its round, so that the others can go on.
//   valid:   counts, also when the tool failed. A failure on a quiet machine is a result.
//   history: the records of runs that an interrupted measurement has already made. They are not run
//            again. The plan depends only on the seed and on these, so it continues where it was.
//   deadline: in milliseconds since 1970. No run starts after it.
export async function measureAll({ cells, attempt, rules = RULES, history = [], deadline = Infinity, signal }) {
  const shuffle = shuffler(rules.seed)
  const recorded = [...history]
  for (let round = 1; round <= rules.valid_runs; round++) {
    const attempts = new Map()
    const queue = shuffle(cells)
    let inARow = 0
    let afterInvalid = false
    while (queue.length) {
      const [cell] = queue
      const place = { ...cell, round, attempt: (attempts.get(cell) ?? 0) + 1 }
      attempts.set(cell, place.attempt)
      let result = recorded.shift()
      if (result) {
        const other = Object.keys(place).find((name) => result[name] !== place[name])
        if (other) throw new Error(`the recorded runs do not follow this plan: ${JSON.stringify(place)}, but ${other} is ${result[other]}`)
      } else {
        if (signal?.aborted) return { complete: false, reason: signal.reason.message }
        if (Date.now() > deadline) return { complete: false, reason: `not finished within ${rules.max_hours} hours` }
        result = await attempt(place, { afterInvalid })
      }
      if (result.stop) return { complete: false, reason: result.stop }
      afterInvalid = !result.valid
      inARow = result.valid ? 0 : inARow + 1
      if (result.valid) queue.shift()
      else if (inARow === rules.in_a_row) {
        queue.push(queue.shift())
        inARow = 0
      }
    }
  }
  // Every run is recorded. `--resume` measures nothing again, but it still makes all its checks first.
  return signal?.aborted ? { complete: false, reason: signal.reason.message } : { complete: true }
}

// Chance of a split at least this uneven if both groups had the same share of invalid runs (Fisher).
export function chanceOfSplit(invalidA, totalA, invalidB, totalB) {
  const logs = [0]
  for (let i = 1; i <= totalA + totalB; i++) logs.push(logs[i - 1] + Math.log(i))
  const choose = (n, k) => logs[n] - logs[k] - logs[n - k]
  const invalid = invalidA + invalidB
  const chance = (a) => Math.exp(choose(totalA, a) + choose(totalB, invalid - a) - choose(totalA + totalB, invalid))
  let sum = 0
  for (let a = Math.max(0, invalid - totalB); a <= Math.min(invalid, totalA); a++) {
    if (chance(a) <= chance(invalidA) * (1 + 1e-9)) sum += chance(a)
  }
  return Math.min(1, sum)
}

// The reported number for one cell. Samples from one run are alike, so each run counts once, with its
// median. `low` and `high` are the closest pair of runs, counted in from both ends, that holds the
// true median with at least 95% confidence. This needs no assumption about how the values are spread.
export function spread(runValues) {
  const sorted = [...runValues].sort((a, b) => a - b)
  const n = sorted.length
  const summary = { n, median: median(sorted), min: sorted[0], max: sorted[n - 1], low: null, high: null }
  let tail = 0.5 ** n // chance that fewer than k + 1 of n runs are below the median
  let ways = 1
  for (let k = 0; k < n / 2 && 2 * tail <= 0.05; k++) {
    summary.low = sorted[k]
    summary.high = sorted[n - 1 - k]
    ways = (ways * (n - k)) / (k + 1)
    tail += ways * 0.5 ** n
  }
  return summary
}
