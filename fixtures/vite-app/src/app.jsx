import { useEffect, useState } from 'react'
import { HotEdit } from './hot-edit.jsx'

const getJson = (url, options) => fetch(url, options).then((response) => response.json())

export function App() {
  const [identity, setIdentity] = useState(null)
  const [writes, setWrites] = useState(null)

  useEffect(() => {
    getJson('/__bdev_marker').then(setIdentity)
    getJson('/api/writes').then(({ count }) => setWrites(count))
  }, [])

  const ready = identity !== null && writes !== null
  return (
    <main data-testid="page" data-ready={ready}>
      <h1>Vite fixture</h1>
      <HotEdit />
      {ready && (
        <dl>
          <dt>Branch</dt>
          <dd data-testid="branch">{identity.branch ?? '(detached)'}</dd>
          <dt>Revision</dt>
          <dd data-testid="revision">{identity.revision}</dd>
          <dt>Worktree</dt>
          <dd data-testid="marker">{identity.marker}</dd>
          <dt>Writes</dt>
          <dd data-testid="writes">{writes}</dd>
        </dl>
      )}
      <button
        type="button"
        data-testid="write"
        onClick={() => getJson('/api/writes', { method: 'POST' }).then(({ count }) => setWrites(count))}
      >
        Write once
      </button>
    </main>
  )
}
