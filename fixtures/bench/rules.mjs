// When a run counts. These limits were fixed before the first real measurement. README.md says why.
// Nothing here looks at how fast or how small a tool was, only at what the rest of the machine did.
import { median } from './stats.mjs'

export const RULES = {
  // Every cell (one tool, one number of worktrees, one mode) needs this many valid runs.
  valid_runs: 10,
  // An invalid run is repeated at once, at most this many times. Then the measurement ends incomplete.
  repeats: 5,
  // Each round holds every cell once, in an order shuffled with this seed.
  seed: 1,

  // Before a run: all of the last readings, one per second, have to be fine.
  quiet_readings: 10,
  start_others_cpu: 0.25, // CPU used by everything that is not part of the run, as a share of all cores
  start_memory_mb: 16 * 1024, // available memory
  max_wait_minutes: 240,

  // During a run, from setup to the end of teardown.
  run_others_cpu: 0.25, // on average over the run
  burst_others_cpu: 0.5, // on average over any `burst_readings` in a row
  burst_readings: 5,
  run_memory_mb: 12 * 1024, // in every reading
  run_swapped_mb: 25, // read from and written to swap by the whole machine
  file_event_ms: 5, // how long the system takes to report a changed file, before and after the steps
  max_gap_seconds: 3, // without a reading nobody knows what the machine did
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
export function reasonsToStop(readings, rules = RULES) {
  const reasons = []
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
export function reasonsInvalid({ readings, from, to, fileEvents }, rules = RULES) {
  const reasons = reasonsToStop(readings, rules)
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
//   invalid: repeated, up to rules.repeats times. Out of repeats: the measurement ends there.
//   valid:   counts, also when the tool failed. A failure on a quiet machine is a result.
export async function measureAll({ cells, attempt, rules = RULES }) {
  const shuffle = shuffler(rules.seed)
  for (let round = 1; round <= rules.valid_runs; round++) {
    for (const cell of shuffle(cells)) {
      let valid = false
      for (let n = 1; !valid; n++) {
        if (n > rules.repeats + 1) {
          return { complete: false, reason: `${cell.tool} x${cell.worktrees} ${cell.mode} was invalid ${n - 1} times in round ${round}` }
        }
        const result = await attempt({ ...cell, round, attempt: n })
        if (result.stop) return { complete: false, reason: result.stop }
        valid = result.valid
      }
    }
  }
  return { complete: true }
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
