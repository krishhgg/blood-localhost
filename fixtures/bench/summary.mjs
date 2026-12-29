// Prints the tables from a raw results file: node summary.mjs results/<file>.jsonl[.gz]
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
import { gunzipSync } from 'node:zlib'
import { chanceOfSplit, RULES, spread } from './rules.mjs'
import { median, p95 } from './stats.mjs'

const cellOf = ({ fixture, worktrees, mode, tool }) => ({ fixture, worktrees, mode, tool })

// How many runs of each tool the machine spoiled. Only modes that every tool can do are compared,
// because a longer run is easier to spoil. If one tool lost clearly more, its valid runs are a
// selected set.
function selection(runs) {
  const measured = runs.filter(({ status }) => !['unsupported', 'not-measured'].includes(status))
  const tools = [...new Set(runs.map(({ tool }) => tool))].sort()
  const cannot = new Set(runs.filter(({ status }) => status === 'unsupported').map(({ mode }) => mode))
  const shared = measured.filter(({ mode }) => !cannot.has(mode))
  const count = (list) => [list.filter(({ valid }) => !valid).length, list.length]
  return tools.map((tool) => {
    const [invalid, total] = count(shared.filter((run) => run.tool === tool))
    const [othersInvalid, othersTotal] = count(shared.filter((run) => run.tool !== tool))
    const more = invalid * othersTotal > othersInvalid * total
    return { tool, invalid, total, clearlyMore: more && chanceOfSplit(invalid, total, othersInvalid, othersTotal) < RULES.selection_chance }
  })
}

export function summarize(records) {
  const runs = records.filter(({ type }) => type === 'run')
  // Everything else stays in the raw file and is counted below.
  const used = new Map(runs.filter(({ valid, status }) => valid && status === 'passed').map((run) => [run.run, run]))

  const groups = new Map()
  const add = (record, metric, value) => {
    const key = JSON.stringify([cellOf(record), metric])
    if (!groups.has(key)) groups.set(key, { ...cellOf(record), metric, byRun: new Map() })
    const { byRun } = groups.get(key)
    byRun.set(record.run, [...(byRun.get(record.run) ?? []), value])
  }
  for (const record of records) {
    if (!used.has(record.run)) continue
    if (record.type === 'sample') {
      add(record, record.metric, record.value)
      if (record.waiting_pages) add(record, `${record.metric}: waiting pages shown first`, record.waiting_pages)
    }
    if (record.type === 'processes') {
      const { supervisor, workload } = record
      for (const name of ['memory_mb', 'idle_cpu_percent']) {
        add(record, `${record.phase}: tool ${name}`, supervisor[name])
        add(record, `${record.phase}: whole ${name}`, supervisor[name] + workload[name])
      }
    }
  }
  const rows = [...groups.values()].map(({ byRun, ...row }) => {
    const samples = [...byRun.values()].flat()
    // With fewer than 20 samples a p95 is just the slowest one.
    return { ...row, ...spread([...byRun.values()].map(median)), samples: samples.length, p95: samples.length < 20 ? null : p95(samples) }
  })

  const outcomes = new Map()
  for (const run of runs) {
    const key = JSON.stringify(cellOf(run))
    const outcome = outcomes.get(key) ?? { ...cellOf(run), valid: {}, invalid: {}, waited_seconds: 0, restarts: 0, problems: 0 }
    const counts = run.valid ? outcome.valid : outcome.invalid
    counts[run.status] = (counts[run.status] ?? 0) + 1
    outcome.waited_seconds += run.waited_seconds ?? 0
    if (run.valid) {
      outcome.restarts += run.restarts ?? 0
      outcome.problems += run.problems?.length ?? 0
    }
    outcomes.set(key, outcome)
  }
  const invalid = runs.filter(({ valid }) => !valid).map((run) => ({
    ...cellOf(run), round: run.round, attempt: run.attempt, status: run.status, because: run.invalid_because,
  }))

  const session = records.find(({ type }) => type === 'session')
  // A continued measurement has an end for every time it was stopped. Only the last one counts.
  const last = records.findLast(({ type }) => ['session', 'resume', 'end'].includes(type))
  const end = last?.type === 'end' ? last : null
  const known = new Set(runs.map(({ run }) => run))
  // The bench was killed in the middle of these.
  const unfinished = new Set(records.filter(({ run }) => run && !known.has(run)).map(({ run }) => run)).size
  const resumed = records.filter(({ type }) => type === 'resume').length
  let not = null
  if (session?.trial) not = 'this was a trial'
  else if (!end) not = 'the measurement did not end'
  else if (!end.complete) not = end.reason
  return { rows, outcomes: [...outcomes.values()], invalid, selection: selection(runs), unfinished, resumed, session, notAResult: not }
}

const table = (head, rows) =>
  [head, head.map(() => '---'), ...rows].map((cells) => `| ${cells.join(' | ')} |`).join('\n')

export function readRecords(file) {
  const bytes = readFileSync(file)
  const text = (file.endsWith('.gz') ? gunzipSync(bytes) : bytes).toString()
  return text.split('\n').filter(Boolean).map((line) => JSON.parse(line))
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { rows, outcomes, invalid, selection, unfinished, resumed, session, notAResult } = summarize(readRecords(process.argv[2]))
  const order = (a, b) => a.worktrees - b.worktrees || a.mode.localeCompare(b.mode)
  const byTool = (a, b) => order(a, b) || a.tool.localeCompare(b.tool)
  const counted = (counts) => Object.entries(counts).map(([name, n]) => `${n} ${name}`).join(', ') || '0'
  const show = (value) => (value === null ? '–' : value.toFixed(1))

  if (notAResult) console.log(`**NOT A RESULT: ${notAResult}.**\n`)
  const { machine, versions } = session
  console.log(table(['', ''], [
    ...Object.entries(machine), ...Object.entries(versions).filter(([, version]) => version),
    ['rules commit', session.rules_commit], ['started', session.started], ['continued', `${resumed} times`],
  ]))
  console.log(`\n${table(
    ['worktrees', 'mode', 'tool', 'valid runs', 'invalid runs', 'minutes waited', 'unasked restarts', 'page errors'],
    outcomes.sort(byTool).map((o) => [o.worktrees, o.mode, o.tool, counted(o.valid), counted(o.invalid), (o.waited_seconds / 60).toFixed(1), o.restarts, o.problems]),
  )}`)
  for (const { tool, invalid, total, clearlyMore } of selection) {
    console.log(`\n${tool}: ${invalid} of ${total} runs invalid, counting only modes that every tool can do.${clearlyMore ? ' **Clearly more than the others, so its valid runs are a selected set.**' : ''}`)
  }
  if (unfinished) console.log(`\n${unfinished} runs have no end, because the bench was killed.`)
  if (invalid.length) {
    console.log(`\n${table(
      ['invalid run', 'round', 'attempt', 'outcome', 'because'],
      invalid.map((run) => [`${run.tool} x${run.worktrees} ${run.mode}`, run.round, run.attempt, run.status, run.because.join('; ')]),
    )}`)
  }
  const metrics = [...new Set(rows.map(({ metric }) => metric))]
  console.log(`\n${table(
    ['worktrees', 'mode', 'metric', 'tool', 'runs', 'median', 'likely range', 'lowest – highest run', 'samples', 'p95 of samples'],
    rows.sort((a, b) => order(a, b) || metrics.indexOf(a.metric) - metrics.indexOf(b.metric) || a.tool.localeCompare(b.tool)).map((row) => [
      row.worktrees, row.mode, row.metric, row.tool, row.n, show(row.median), `${show(row.low)} – ${show(row.high)}`,
      `${show(row.min)} – ${show(row.max)}`, row.samples, show(row.p95),
    ]),
  )}`)
}
