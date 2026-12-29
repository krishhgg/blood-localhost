# Messaging fixture

A small messaging app made of several processes. It has a sidebar of conversations, a cache in front of it, a background job after a delete, and a stubbed model call with a known price. All people and messages are made up.

```sh
npm ci
REDIS_URL=redis://127.0.0.1:6379 PORT=4100 npm run dev
```

This uses SQLite. Set `DATABASE_URL` to use PostgreSQL. Tables and seed data are created on first start. `npm run reset` restores them and clears this app's Redis keys. Stop the app before running it.

The app marks an empty database and an empty Redis namespace as its own when it first uses them. After that, the API, the worker and `reset` only accept ones with exactly this worktree's mark, and refuse anything else before writing to it or taking a job from it. An existing but empty database counts as new. That includes a SQLite file of 0 bytes, which gets the app's tables.

## Processes

| Package | Role |
| --- | --- |
| `web` | Vite dev server for the React UI. Sends `/api` to the API. |
| `api` | HTTP API, database writes, sidebar cache, job creation |
| `worker` | Takes jobs from Redis, calls the model, stores the summary. Three attempts per job. |
| `model-stub` | Local stand-in for a paid model API |

`npm run dev` starts all four. `web` gets `PORT` or `--port`. The others take a free port and report it to the launcher. If one stops unexpectedly, the launcher stops the rest and exits with status 1. To run a process alone, use `npm start -w packages/api` and pass the URLs it needs.

Each process answers `/healthz` and `/__bdev_marker`. The web marker also lists the API, worker and model stub it is connected to under `services`, and takes the database, Redis and queue names from that API. A web server wired to another worktree's API therefore shows it.

## Settings

| Variable | Default |
| --- | --- |
| `PORT` | 5173 for `web` |
| `API_PORT`, `WORKER_PORT`, `MODEL_PORT` | A free port |
| `API_URL`, `WORKER_URL`, `MODEL_URL` | Set by the launcher |
| `DATABASE_URL` | Unset, which means SQLite |
| `SQLITE_PATH` | `.fixture-data/messaging-<marker>.sqlite` |
| `REDIS_URL` | None. The app does not start without it. |
| `FIXTURE_RUN` | `<marker>`. The mark that the API, the worker and `reset` all check. |
| `REDIS_NAMESPACE` | `messaging:<marker>` |
| `QUEUE_NAME` | `<namespace>:jobs`. Has to start with `<namespace>:`. |
| `DELETE_MODE` | `deleteMode` in `fixture.config.json` |
| `MODEL_FAIL_FIRST` | Unset. `1` fails the first attempt of every job, so the worker retries. |

`<marker>` is the worktree marker, so worktrees are separate unless a variable makes them share something. PostgreSQL is the exception. Give each worktree its own database.

## The delete bug

Open `/conversations/42` and delete it. The API always returns 200 and always removes the rows.

| `deleteMode` | Sidebar after the delete | After a refresh |
| --- | --- | --- |
| `bug` (default) | Still shows 42 | Still shows 42 |
| `cosmetic` | 42 is gone | 42 is back |
| `fixed` | 42 is gone | 42 is gone |

The sidebar is cached per user. The broken version clears the cache key for the conversation instead. The cosmetic fix only hides the row in the open tab. Commit a different `deleteMode` in `fixture.config.json` to give a branch its own fix.

Every delete queues a job that summarizes the remaining conversations. The stub charges 3 micro-dollars per input token and 15 per output token, where a token is a word. For the seed data after deleting 42, that is 34 input tokens, 3 output tokens and 147 micro-dollars. `GET /api/jobs` shows attempts and cost. `GET /v1/usage` on the stub shows its totals. A killed worker's job is picked up again when a worker starts, and an attempt whose result is already stored does not run again. If the worker is killed after the model has answered but before the result is stored, the call is repeated and charged again.

Hot-edit target: `packages/web/src/hot-edit.jsx`
