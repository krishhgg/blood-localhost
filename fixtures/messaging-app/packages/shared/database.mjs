// One small interface over SQLite and PostgreSQL. Statements use $1 parameters. `batch` is atomic.
import { existsSync, mkdirSync } from 'node:fs'
import { basename, dirname } from 'node:path'

const SCHEMA = [
  'create table users (id integer primary key, name text not null, email text not null)',
  `create table conversations (
     id integer primary key, user_id integer not null references users (id), title text not null)`,
  `create table messages (
     id text primary key, conversation_id integer not null references conversations (id),
     author text not null, body text not null, position integer not null)`,
  `create table jobs (
     id text primary key, user_id integer not null, status text not null, attempts integer not null,
     summary text, input_tokens integer, output_tokens integer, cost_microusd integer,
     position integer not null)`,
  'create table writes (id text primary key)',
  'create table fixture_owner (owner text primary key)',
]

export async function openDatabase({ databaseUrl, sqlitePath }) {
  const database = databaseUrl ? await openPostgres(databaseUrl) : await openSqlite(sqlitePath)
  const query = async (sql, params = []) => (await database.batch([[sql, params]]))[0]
  return {
    ...database,
    query,
    // 'ours' takes exactly one mark with this owner's name. 'empty' takes a database with nothing in it.
    async state(owner) {
      const relations = await database.relations()
      if (!relations.length) return 'empty'
      if (!relations.includes('fixture_owner')) return 'foreign'
      const marks = await query('select owner from fixture_owner')
      return marks.length === 1 && marks[0].owner === owner ? 'ours' : 'foreign'
    },
    // Tables and mark appear together or not at all. Fails if any of the tables exists by now.
    create: (owner) =>
      database.batch([
        ...SCHEMA.map((sql) => [sql, []]),
        ['insert into fixture_owner (owner) values ($1)', [owner]],
      ]),
  }
}

async function openSqlite(path) {
  const { DatabaseSync } = await import('node:sqlite')
  // Opened on first use, because opening a file that does not exist creates it.
  let db
  const open = () => {
    if (db) return db
    mkdirSync(dirname(path), { recursive: true })
    const opened = new DatabaseSync(path)
    try {
      opened.exec('pragma busy_timeout = 5000') // older Node.js 22 releases ignore the `timeout` option
    } catch (error) {
      opened.close()
      throw error
    }
    return (db = opened)
  }
  return {
    name: `sqlite:${basename(path)}`,
    relations: async () => {
      if (!existsSync(path)) return []
      return open().prepare('select name from sqlite_master').all().map(({ name }) => name)
    },
    async batch(statements) {
      open().exec('begin immediate')
      try {
        const rows = statements.map(([sql, params]) => {
          // Plain `?`, because some Node.js 22 releases do not bind numbered parameters by position.
          const values = []
          const text = sql.replace(/\$(\d+)/g, (_, n) => (values.push(params[n - 1]), '?'))
          return db.prepare(text).all(...values)
        })
        db.exec('commit')
        return rows
      } catch (error) {
        db.exec('rollback')
        throw error
      }
    },
    close: async () => db?.close(),
  }
}

async function openPostgres(connectionString) {
  const { default: pg } = await import('pg')
  const pool = new pg.Pool({ connectionString, max: 4, connectionTimeoutMillis: 5000 })
  pool.on('error', (error) => console.error('postgres connection lost:', error.message))
  const { rows } = await pool.query('select current_database() as name')
  return {
    name: `postgres:${rows[0].name}`,
    relations: async () => {
      const { rows } = await pool.query(
        `select c.relname as name from pg_class c join pg_namespace n on n.oid = c.relnamespace
         where n.nspname not like 'pg\\_%' and n.nspname <> 'information_schema'`,
      )
      return rows.map(({ name }) => name)
    },
    async batch(statements) {
      const client = await pool.connect()
      try {
        await client.query('begin')
        const results = []
        for (const [sql, params] of statements) results.push((await client.query(sql, params)).rows)
        await client.query('commit')
        return results
      } catch (error) {
        await client.query('rollback')
        throw error
      } finally {
        client.release()
      }
    },
    close: () => pool.end(),
  }
}
