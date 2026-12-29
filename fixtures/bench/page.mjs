import { Agent, get } from 'node:http'
import { setTimeout as delay } from 'node:timers/promises'

const CHECK_EVERY_MS = 1 // in the page. Chromium stretches this to about 4 ms.

// One small pool of kept-alive connections for all requests that do not come from the browser.
const agent = new Agent({ keepAlive: true, maxSockets: 8 })

export function getStatus(url, timeoutMs = 60_000) {
  const { hostname, port, host, pathname } = new URL(url)
  return new Promise((resolve, reject) => {
    // Browsers send *.localhost to loopback. The system resolver may not know those names.
    const address = hostname.endsWith('localhost') ? '127.0.0.1' : hostname
    const request = get({ agent, host: address, port, path: pathname, headers: { host }, timeout: timeoutMs }, (response) => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', (chunk) => (body += chunk))
      response.on('end', () => resolve({ status: response.statusCode, body }))
      response.on('error', reject)
    })
    request.on('timeout', () => request.destroy(new Error(`no answer from ${url}`)))
    request.on('error', reject)
  })
}

// Asks again quickly: a tool that holds the request answers at once, so a slow loop would only
// add time to the tools that refuse it until the server is up.
export async function waitUntilHealthy(url, signal, timeoutMs = 60_000) {
  const deadline = performance.now() + timeoutMs
  let last
  while (performance.now() < deadline) {
    signal?.throwIfAborted()
    try {
      const { status } = await getStatus(url)
      if (status === 200) return
      last = `status ${status}`
    } catch (error) {
      last = error.message
    }
    await delay(5)
  }
  throw new Error(`${url} did not become healthy: ${last}`)
}

export class WrongBranchError extends Error {}

// Every page load of a run goes through here, so none can skip the branch check.
export async function visit(page, app, timeout = 60_000) {
  const statuses = []
  const record = (response) => {
    if (response.request().isNavigationRequest() && response.frame() === page.mainFrame()) statuses.push(response.status())
  }
  page.on('response', record)
  const began = performance.now()
  let ms
  let shown
  try {
    await page.goto(app.url, { waitUntil: 'commit', timeout })
    // A locator would back off to checking twice a second.
    const handle = await page.waitForFunction(
      () => {
        const text = (id) => document.querySelector(`[data-testid=${id}]`)?.textContent
        if (!document.querySelector('[data-testid=page][data-ready=true]')) return null
        return { branch: text('branch'), revision: text('revision'), marker: text('marker'), text: text('hot-edit') }
      },
      undefined,
      { polling: CHECK_EVERY_MS, timeout },
    )
    ms = performance.now() - began
    shown = await handle.jsonValue()
  } finally {
    page.off('response', record)
  }
  app.marker ??= shown.marker
  const right =
    shown.branch === app.branch &&
    shown.revision === app.revision &&
    shown.marker === app.marker &&
    shown.text === app.text
  if (!right) {
    const { branch, revision, marker, text } = app
    throw new WrongBranchError(`expected ${JSON.stringify({ branch, revision, marker, text })}, got ${JSON.stringify(shown)}`)
  }
  // Documents before the last one are waiting pages that the tool showed first.
  return { ms, waiting_pages: statuses.length - 1, statuses }
}

export async function waitForText(page, text, timeout = 60_000) {
  await page.waitForFunction(
    (wanted) => document.querySelector('[data-testid=hot-edit]')?.textContent === wanted,
    text,
    { polling: CHECK_EVERY_MS, timeout },
  )
}
