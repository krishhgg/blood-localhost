import { countWrites, recordWrite } from '../../../server/writes.mjs'

export const dynamic = 'force-dynamic'

export const GET = async () => Response.json({ count: await countWrites(process.cwd()) })
export const POST = async () => Response.json(await recordWrite(process.cwd()), { status: 201 })
