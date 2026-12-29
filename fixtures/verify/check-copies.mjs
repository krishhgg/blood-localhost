// Fixtures are self-contained, so a few files exist more than once. This keeps the copies equal.
import { readFile, readdir } from 'node:fs/promises'
import { join } from 'node:path'

const fixtures = join(import.meta.dirname, '..')
const list = async (dir) =>
  (await readdir(join(fixtures, dir), { recursive: true, withFileTypes: true }))
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name).slice(join(fixtures, dir).length + 1))
    .filter((file) => !/^(node_modules|\.next|\.fixture-data|package(-lock)?\.json|next-env\.d\.ts)/.test(file))
    .sort()

const pairs = []
const [older, newer] = [await list('next-app/16.0'), await list('next-app/16.5')]
if (older.join() !== newer.join()) throw new Error(`next-app versions hold different files:\n${older}\n${newer}`)
// next.config.mjs is left out because 16.5 needs an option that 16.0 does not know.
for (const file of newer.filter((name) => name !== 'next.config.mjs')) {
  pairs.push([`next-app/16.0/${file}`, `next-app/16.5/${file}`])
}
for (const file of await list('vite-app/server')) {
  pairs.push([`vite-app/server/${file}`, `next-app/16.5/server/${file}`])
}

pairs.push(
  ['vite-app/server/identity.mjs', 'messaging-app/packages/shared/identity.mjs'],
  ['vite-app/src/hot-edit.jsx', 'messaging-app/packages/web/src/hot-edit.jsx'],
)

for (const [a, b] of pairs) {
  const [left, right] = await Promise.all([a, b].map((file) => readFile(join(fixtures, file), 'utf8')))
  if (left !== right) throw new Error(`${a} and ${b} differ`)
}
console.log(`ok: ${pairs.length} copied files match`)
