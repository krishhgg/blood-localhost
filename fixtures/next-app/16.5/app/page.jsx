import { readIdentity } from '../server/identity.mjs'
import { countWrites } from '../server/writes.mjs'
import { HotEdit } from './hot-edit.jsx'
import { Writes } from './writes.jsx'

export const dynamic = 'force-dynamic'

export default async function Page() {
  const identity = await readIdentity(process.cwd())
  return (
    <main>
      <h1>Next.js fixture</h1>
      <HotEdit />
      <dl>
        <dt>Branch</dt>
        <dd data-testid="branch">{identity.branch ?? '(detached)'}</dd>
        <dt>Revision</dt>
        <dd data-testid="revision">{identity.revision}</dd>
        <dt>Worktree</dt>
        <dd data-testid="marker">{identity.marker}</dd>
      </dl>
      <Writes initial={await countWrites(process.cwd())} basePath={process.env.BASE_PATH ?? ''} />
    </main>
  )
}
