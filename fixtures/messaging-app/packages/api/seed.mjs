// Synthetic people and conversations. Conversation 42 is the one the delete scenario uses.
const users = [
  [1, 'Ana Example', 'ana@example.test'],
  [2, 'Ben Example', 'ben@example.test'],
]
const conversations = [
  [40, 1, 'Launch checklist', ['Is the checklist final?', 'Two items left.']],
  [41, 1, 'Office plants', ['The fern needs water.']],
  [42, 1, 'Old project notes', ['Can we delete this thread?', 'Yes, nothing here is needed.']],
  [43, 1, 'Lunch on Friday', ['Noodles or soup?', 'Soup, please.', 'Booked for noon.']],
  [50, 2, 'Invoice questions', ['Which month is missing?', 'March.']],
  [51, 2, 'Team photo', ['Tuesday works for everyone.']],
]

const statements = [
  ...users.map((row) => ['insert into users (id, name, email) values ($1, $2, $3)', row]),
  ...conversations.flatMap(([id, userId, title, messages]) => [
    ['insert into conversations (id, user_id, title) values ($1, $2, $3)', [id, userId, title]],
    ...messages.map((body, i) => [
      'insert into messages (id, conversation_id, author, body, position) values ($1, $2, $3, $4, $5)',
      [`seed-${id}-${i}`, id, users[(userId + i + 1) % 2][1], body, i],
    ]),
  ]),
]

export async function seedIfEmpty(db) {
  const [{ count }] = await db.query('select count(*) as count from users')
  if (Number(count) === 0) await db.batch(statements)
}

export async function reseed(db) {
  const tables = ['messages', 'conversations', 'users', 'jobs', 'writes']
  await db.batch([...tables.map((table) => [`delete from ${table}`, []]), ...statements])
}
