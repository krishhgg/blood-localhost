// The folder name starts with %5F because Next.js treats a literal leading underscore as private.
import { readIdentity } from '../../server/identity.mjs'

export const dynamic = 'force-dynamic'

export const GET = async () => Response.json(await readIdentity(process.cwd()))
