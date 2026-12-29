import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { readFileSync, watch } from 'node:fs'
import { arch, cpus, platform, release, totalmem } from 'node:os'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { median } from './stats.mjs'

const model = () => {
  try {
    return readFileSync('/sys/devices/virtual/dmi/id/product_name', 'utf8').trim()
  } catch {
    return null // not every machine says
  }
}

// No host name, user name or path: results are meant to be shared.
export const describeMachine = () => ({
  model: model(),
  platform: platform(),
  kernel: release(),
  arch: arch(),
  cpu: cpus()[0]?.model.trim(),
  cores: cpus().length,
  memory_gb: Math.round(totalmem() / 2 ** 30),
})

// How long the system itself takes to report a changed file. When this is slow, an edit
// measurement says something about the machine and nothing about the tool.
export async function fileEventDelay(parent) {
  const dir = await mkdtemp(join(parent, 'file-events-'))
  const file = join(dir, 'probe.txt')
  await writeFile(file, '')
  const samples = []
  try {
    for (let i = 0; i < 5; i++) {
      let watcher
      const changed = new Promise((resolve) => {
        watcher = watch(dir, () => resolve(true))
      })
      await delay(100) // let the watch settle and drain
      const began = performance.now()
      await writeFile(file, String(i))
      const seen = await Promise.race([changed, delay(5000, false, { ref: false })])
      samples.push(seen ? performance.now() - began : 5000)
      watcher.close()
    }
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
  return median(samples)
}
