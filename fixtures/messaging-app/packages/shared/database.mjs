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
  const hasOwner = async () => (await database.tables()).includes('fixture_owner')
  return {
    ...database,
    query,
    owner: async () => ((await hasOwner()) ? (await query('select owner from fixture_owner'))[0]?.owner : undefined),
    // Creates the tables in an empty database and marks it as created by this fixture. Refuses a
    // database that holds anything else.
    async claim(owner) {
      const statements = SCHEMA.map((sql) => [sql, []])
      if (!(await hasOwner())) {
        if ((await database.tables()).length) {
          throw new Error(`${database.name} holds tables that this fixture did not create`)
        }
        statements.push(
          ['create table fixture_owner (owner text primary key)', []],
          ['insert into fixture_owner (owner) values ($1)', [owner]],
        )
      }
      await database.batch(statements)
    },
  }
}

async function openSqlite(path) {
  const { DatabaseSync } = await import('node:sqlite')
  await mkdir(dirname(path), { recursive: true })
  const db = new DatabaseSync(path, { timeout: 5000 })
  return {
    name: `sqlite:${basename(path)}`,
    tables: async () => db.prepare('select name from sqlite_master').all().map(({ name }) => name),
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
  const pool = new pg.Pool({ connectionString, max: 4, connectionTimeoutMillis: 5000 })
  pool.on('error', (error) => console.error('postgres connection lost:', error.message))
  const { rows } = await pool.query('select current_database() as name')
  return {
    name: `postgres:${rows[0].name}`,
    tables: async () => {
      const { rows } = await pool.query(
        "select tablename as name from pg_tables where schemaname not in ('pg_catalog', 'information_schema')",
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
