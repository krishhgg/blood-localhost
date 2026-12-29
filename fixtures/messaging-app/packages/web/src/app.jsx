import { useEffect, useState } from 'react'
import { HotEdit } from './hot-edit.jsx'

async function request(method, url, body) {
  const response = await fetch(url, {
    method,
    headers: body && { 'content-type': 'application/json' },
    body: body && JSON.stringify(body),
  })
  if (!response.ok) throw new Error(`${method} ${url} returned ${response.status}`)
  return response.json()
}

const selectedId = Number(/^\/conversations\/(\d+)$/.exec(location.pathname)?.[1]) || null

export function App() {
  const [data, setData] = useState(null)
  const [selected, setSelected] = useState(null)
  const [error, setError] = useState(null)

  const run = (task) => () => task().catch((reason) => setError(reason.message))
  const update = (part) => setData((current) => ({ ...current, ...part }))

  useEffect(() => {
    run(async () => {
      const [identity, session, conversations, { count }] = await Promise.all(
        ['/__bdev_marker', '/api/session', '/api/conversations', '/api/writes'].map((url) => request('GET', url)),
      )
      setData({ identity, session, conversations, writes: count })
      if (selectedId) setSelected(await request('GET', `/api/conversations/${selectedId}`))
    })()
  }, [])

  const switchUser = (userId) =>
    run(async () => {
      await request('POST', '/api/session', { userId })
      location.assign('/')
    })()

  const write = run(async () => update({ writes: (await request('POST', '/api/writes')).count }))

  const remove = run(async () => {
    await request('DELETE', `/api/conversations/${selected.id}`)
    // The cosmetic fix hides the row in this tab only. The cached list still has it.
    const conversations =
      data.session.deleteMode === 'cosmetic'
        ? data.conversations.filter(({ id }) => id !== selected.id)
        : await request('GET', '/api/conversations')
    update({ conversations })
    setSelected(null)
  })

  return (
    <main data-testid="page" data-ready={data !== null && (selectedId === null || selected !== null || error !== null)}>
      <h1>Messaging fixture</h1>
      <HotEdit />
      {error && <p role="alert">{error}</p>}
      {data && (
        <>
          <p>
            <span data-testid="branch">{data.identity.branch ?? '(detached)'}</span>{' '}
            <span data-testid="revision">{data.identity.revision}</span>{' '}
            <span data-testid="marker">{data.identity.marker}</span>
          </p>
          <label>
            Signed in as{' '}
            <select value={data.session.user.id} onChange={(event) => switchUser(Number(event.target.value))}>
              {data.session.users.map(({ id, name }) => (
                <option key={id} value={id}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <nav aria-label="Conversations">
            <ul>
              {data.conversations.map(({ id, title }) => (
                <li key={id} data-testid={`conversation-${id}`}>
                  <a href={`/conversations/${id}`}>{title}</a>
                </li>
              ))}
            </ul>
          </nav>
          <p>
            Writes <span data-testid="writes">{data.writes}</span>{' '}
            <button type="button" data-testid="write" onClick={write}>
              Write once
            </button>
          </p>
        </>
      )}
      {selected && (
        <article data-testid="conversation">
          <h2>{selected.title}</h2>
          {selected.messages.map(({ id, author, body }) => (
            <p key={id}>
              <b>{author}</b> {body}
            </p>
          ))}
          <button type="button" data-testid="delete" onClick={remove}>
            Delete conversation
          </button>
        </article>
      )}
    </main>
  )
}
