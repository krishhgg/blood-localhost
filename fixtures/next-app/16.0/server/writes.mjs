// The countable side effect. Each accepted write appends one line, so the count survives a restart
// and a request delivered twice shows up as two lines.
import { randomUUID } from 'node:crypto'
import { appendFile, mkdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'

const fileIn = (dir) => join(dir, '.fixture-data', 'writes.jsonl')

export async function countWrites(dir) {
  try {
    return (await readFile(fileIn(dir), 'utf8')).split('\n').length - 1
  } catch (error) {
    if (error.code === 'ENOENT') return 0
    throw error
  }
}

export async function recordWrite(dir) {
  await mkdir(join(dir, '.fixture-data'), { recursive: true })
  const id = randomUUID()
  await appendFile(fileIn(dir), `${JSON.stringify({ id, pid: process.pid, at: Date.now() })}\n`)
  return { id, count: await countWrites(dir) }
}
