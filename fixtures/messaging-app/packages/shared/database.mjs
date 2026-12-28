// One small interface over SQLite and PostgreSQL. Statements use $1 parameters. `batch` is atomic.
import { mkdir } from 'node:fs/promises'
import { basename, dirname } from 'node:path'

const SCHEMA = [
  'create table if not exists users (id integer primary key, name text not null, email text not null)',
  `create table if not exists conversations (
     id integer primary key, user_id integer not null references users (id), title text not null)`,
  `create table if not exists messages (
     id text primary key, conversation_id integer not null references conversations (id),
     author text not null, body text not null, position integer not null)`,
  `create table if not exists jobs (
     id text primary key, user_id integer not null, status text not null, attempts integer not null,
     summary text, input_tokens integer, output_tokens integer, cost_microusd integer,
     position integer not null)`,
  'create table if not exists writes (id text primary key)',
]

export async function openDatabase({ databaseUrl, sqlitePath }) {
  const database = databaseUrl ? await openPostgres(databaseUrl) : await openSqlite(sqlitePath)
  const query = async (sql, params = []) => (await database.batch([[sql, params]]))[0]
  return { ...database, query, migrate: () => database.batch(SCHEMA.map((sql) => [sql, []])) }
}

async function openSqlite(path) {
  const { DatabaseSync } = await import('node:sqlite')
  await mkdir(dirname(path), { recursive: true })
  const db = new DatabaseSync(path, { timeout: 5000 })
  db.exec('pragma journal_mode = wal')
  return {
    name: `sqlite:${basename(path)}`,
    async batch(statements) {
      db.exec('begin immediate')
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
    close: async () => db.close(),
  }
}

async function openPostgres(connectionString) {
  const { default: pg } = await import('pg')
  const pool = new pg.Pool({ connectionString, max: 4 })
  pool.on('error', (error) => console.error('postgres connection lost:', error.message))
  const { rows } = await pool.query('select current_database() as name')
  return {
    name: `postgres:${rows[0].name}`,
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
