# Fixtures

Small real apps for testing Blood Localhost. They run the actual framework dev servers from pinned versions, so a passing test says something about the framework and not about a stand-in.

| Fixture | What it is |
| --- | --- |
| [`vite-app`](vite-app) | React on Vite 8.4.6 |
| [`next-app/16.0`](next-app) | Next.js 16.0.11, hot reload at `/_next/webpack-hmr` |
| [`next-app/16.5`](next-app) | Next.js 16.5.3, hot reload at `/_next/hmr` |

Run one from its own folder:

```sh
npm ci
PORT=4100 npm run dev
# or
npm run dev -- --port 4100
```

Node.js 22.12 or later and Git are required. Each fixture has to live inside a Git checkout, because it reports the branch it is serving.

## What every fixture does

- Listens on `127.0.0.1` only, on `PORT` or on the framework's `--port` flag.
- `GET /healthz` returns 200.
- `GET /__bdev_marker` returns the identity of the checkout, read at request time:

  ```json
  {
    "branch": "main",
    "revision": "<commit>",
    "marker": "wt-<hash>",
    "pid": 4242,
    "database": null,
    "redisNamespace": null,
    "queue": null
  }
  ```

  `marker` is a hash of the worktree's location. It stays the same across restarts and differs between worktrees and between copies of a repository. The last three fields name the resources in use and are `null` for a fixture without them. Credentials are never included.
- `POST /api/writes` appends one line to `.fixture-data/writes.jsonl` and returns the new count. `GET /api/writes` returns the count. The file survives restarts, so a request that was delivered twice or lost is visible afterwards.
- One file is the hot-edit target. It renders `edit-0` in an element with `data-testid="hot-edit"`. Change the text and the open page updates without a reload.
- The page sets `data-ready="true"` on `data-testid="page"` once it is interactive.
- `SIGTERM` ends the server and every child process.

The dev scripts start with `exec`. Without it, npm on Debian and Ubuntu signals the shell around the dev server, the shell exits, and the server keeps running.

## Checking them

[`verify`](verify) copies a fixture into a temporary repository, adds a second worktree, installs from the lockfile, and checks everything above against both servers in Chromium.

```sh
cd fixtures/verify
npm ci
npx playwright install chromium --only-shell
node verify.mjs vite-app
node verify.mjs next-app/16.5 --base-path /app --asset-prefix /cdn
node check-copies.mjs
```

Add `--evidence out.json` to save the results, or `--channel chrome` to use an installed Chrome. The fixtures are self-contained, so a few files exist more than once. `check-copies.mjs` fails when the copies drift apart.

Everything here was written for this repository and is covered by its [license](../LICENSE). Dependencies are installed from npm and are not included.
