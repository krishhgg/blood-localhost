# Fixtures

Small real apps for testing Blood Localhost. They run the actual framework dev servers from pinned versions, so a passing test says something about the framework and not about a stand-in.

| Fixture | What it is |
| --- | --- |
| [`vite-app`](vite-app) | React on Vite 8.4.6 |
| [`next-app/16.0`](next-app) | Next.js 16.0.11, hot reload at `/_next/webpack-hmr` |
| [`next-app/16.5`](next-app) | Next.js 16.5.3, hot reload at `/_next/hmr` |
| [`messaging-app`](messaging-app) | Web, API and worker as separate processes, on SQLite or PostgreSQL, with Redis |

Run one from its own folder:

```sh
npm ci
PORT=4100 npm run dev
```

`npm run dev -- --port 4100` does the same.

Node.js 22.13 or later and Git are required. Each fixture has to live inside a Git checkout, because it reports the branch it is serving.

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
- `POST /api/writes` records one write and returns the new count. `GET /api/writes` returns the count. The record is a line in `.fixture-data/writes.jsonl`, or a database row in `messaging-app`. It survives restarts, so a request that was delivered twice or lost is visible afterwards.
- One file is the hot-edit target. It renders `edit-0` in an element with `data-testid="hot-edit"`. Change the text and the open page updates without a reload.
- The page sets `data-ready="true"` on `data-testid="page"` once it is interactive.
- `SIGTERM` ends the server and every child process.

These apps bind `127.0.0.1` and insist on the requested port by themselves. A passing run therefore does not prove that Blood Localhost passes a host or strict-port flag. That needs its own test.

### Why there are two dev scripts

The `dev` scripts start with `exec`, so the dev server replaces the shell that npm starts and receives `SIGTERM` itself. Without it, npm on Debian and Ubuntu signals only the shell, the shell exits, and the server keeps running.

Most projects do not write `exec`. Each fixture therefore also has `dev:no-exec`, the script an ordinary project would have. Use `dev` when a test needs a fixture that always cleans up after itself. Use `dev:no-exec` to prove that a supervisor stops the whole process group and not just the process it launched.

## Checking them

[`verify`](verify) copies a fixture into a temporary repository, adds a second worktree, installs from the lockfile, and checks everything above against both servers in Chromium.

```sh
cd fixtures/verify
npm ci
npx playwright install chromium --only-shell
node verify.mjs vite-app
node verify.mjs next-app/16.5 --base-path /app --asset-prefix /cdn
node verify.mjs messaging-app --redis-url redis://127.0.0.1:6379
node verify.mjs messaging-app --redis-url redis://127.0.0.1:6379 \
  --postgres-url postgres://user:password@127.0.0.1:5432/postgres
node check-copies.mjs
```

`messaging-app` needs `--redis-url`. With `--postgres-url` it uses PostgreSQL, otherwise SQLite. The servers come from these flags only. `DATABASE_URL`, `REDIS_URL` and similar variables in your shell are not passed on.

A run creates databases and Redis keys whose names start with `fixture_` and a random ID, and removes only those. Anything it could not remove is printed as `NOT REMOVED` and fails the run. Ctrl-C or `SIGTERM` stops the servers and runs the same cleanup. A second one of either exits at once and leaves running servers, databases and keys behind, and so can Ctrl-C or `SIGTERM` in the two scripts below. Use disposable servers.

Two more scripts check the checker. `services-check.mjs` checks that existing data survives, and that nothing is left behind when a server is unreachable:

```sh
CHECK_REDIS_URL=redis://127.0.0.1:6379 \
  CHECK_POSTGRES_URL=postgres://user:password@127.0.0.1:5432/postgres \
  node --test services-check.mjs
```

`breaks.mjs` breaks a copy of a fixture in 20 ways. Each must fail at the check meant for it:

```sh
node breaks.mjs --redis-url redis://127.0.0.1:6379
```

Add `--evidence out.json` to save the results, or `--channel chrome` to use an installed Chrome. The fixtures are self-contained, so a few files exist more than once. `check-copies.mjs` fails when the copies drift apart.

[`bench`](bench) uses the same fixtures to compare dev-server tools: waiting times, memory and CPU.

Everything here was written for this repository and is covered by its [license](../LICENSE). Dependencies are installed from npm and are not included.
