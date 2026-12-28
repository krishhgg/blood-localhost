'use client'

import { useEffect, useState } from 'react'

export function Writes({ initial, basePath }) {
  const [count, setCount] = useState(initial)
  const [hydrated, setHydrated] = useState(false)
  useEffect(() => setHydrated(true), [])

  async function write() {
    const response = await fetch(`${basePath}/api/writes`, { method: 'POST' })
    setCount((await response.json()).count)
  }

  return (
    <p data-testid="page" data-ready={hydrated}>
      Writes <span data-testid="writes">{count}</span>{' '}
      <button type="button" data-testid="write" onClick={write}>
        Write once
      </button>
    </p>
  )
}
