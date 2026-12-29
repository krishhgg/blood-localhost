import { execFile } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { promisify } from 'node:util'

const exec = promisify(execFile)
const modules = join(import.meta.dirname, 'node_modules')

export const bin = (name) => join(modules, '.bin', name)

export const packageVersion = async (name) =>
  JSON.parse(await readFile(join(modules, name, 'package.json'), 'utf8')).version

// One after another. A failure does not stop the later steps, and all of them are reported.
export async function inTurn(steps) {
  const failures = []
  for (const step of steps) {
    try {
      await step()
    } catch (error) {
      failures.push(error.message)
    }
  }
  if (failures.length) throw new Error(failures.join('; '))
}

export async function run(file, args, options) {
  try {
    return await exec(file, args, { timeout: 60_000, ...options })
  } catch (error) {
    // execFile's own message leaves out what the tool printed.
    throw new Error(`${file.split('/').pop()} ${args.join(' ')} failed (${error.code ?? error.signal}): ${error.stdout}${error.stderr}`)
  }
}
