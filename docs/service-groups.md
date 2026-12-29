# Service groups

A service group is the set of services that one worktree runs together, such as a web app, an API and a background worker. You declare it in `bdev.json` at the root of the worktree.

**Groups do not run yet.** Blood Localhost can parse and check the file, plan the startup order and resolve URLs (`src/groups/`). No `bdev` command or daemon route uses that code yet.

The shape is published in [contracts/bdev-group-v1.schema.json](../contracts/bdev-group-v1.schema.json), with examples in [contracts/examples/groups](../contracts/examples/groups).

```json
{
  "schema": "bdev-group/v1",
  "services": [
    {
      "name": "web",
      "kind": "web",
      "adapter": "vite",
      "command": ["npm", "run", "dev"],
      "cwd_rel": "apps/web",
      "depends_on": ["api"],
      "env": { "VITE_API_URL": "${api.http_url}" }
    },
    {
      "name": "api",
      "kind": "api",
      "adapter": "custom",
      "command": ["npm", "run", "api"],
      "readiness": { "type": "http", "path": "/healthz" },
      "env": { "DATABASE_URL": "postgres://app:${env.DB_PASSWORD}@127.0.0.1/app_${group.key}" }
    },
    {
      "name": "worker",
      "kind": "worker",
      "adapter": "custom",
      "command": ["npm", "run", "worker"],
      "depends_on": ["api"],
      "readiness": { "type": "log_line", "contains": "worker ready" },
      "jobs": { "type": "command", "command": ["npm", "run", "--silent", "jobs:running"] }
    }
  ]
}
```

Unknown keys, repeated keys and `null` are errors. Each error names the file, the place and the fix:

```text
bdev.json: services[0].depends_on: dependency cycle: web -> api -> web [DEPENDENCY_CYCLE]
  fix: remove one of these dependencies. A service can use another's URL in "env" without depending on it
```

## Services

- `name` becomes the start of the hostname. Use lowercase letters, digits and single hyphens, up to 30 characters. `p`, `default`, `bdev`, `self`, `group` and `env` are reserved.
- `cwd_rel` is a directory under the worktree root, without `..`. Symlinks are not checked yet. The daemon must resolve them and call `cwd_is_inside` before it starts the service.
- `depends_on` lists services that must be ready first. Services whose dependencies are all ready start together. Shutdown uses the reverse order.
- `preferred_port` is a hint, except with the `raw` adapter, where it is the port the command binds.
- `web` and `api` services are ready when an HTTP check passes. A worker does not listen, so it must declare `log_line` or `stays_alive`.

## Running jobs

A worker must declare `jobs`. A `web` or `api` service can declare it too, if it runs jobs in its own process.

- `command` prints the number of running jobs as one decimal number and exits 0. If it fails, times out or prints anything else, the count is unknown.
- `unreported` means that the count is always unknown, so the service is never evicted automatically.

An unknown count blocks eviction. It is never treated as zero.

## References in `env`

| Reference | Value |
|---|---|
| `${api.http_url}`, `${api.https_url}` | The preview URL of `api` in this group. |
| `${api.direct_url}` | The loopback address of `api`, without the proxy. |
| `${group.key}` | A name that differs in every group: `g` and 20 lowercase hex digits. |
| `${env.NAME}` | The variable `NAME` from your own environment. |

Write `$$` for a plain `$`.

Use `http_url` unless the proxy is a problem. It stays the same when a port conflict moves the service. A `direct_url` goes stale then, and every service that uses it needs a restart.

A reference does not create a dependency. This lets `api` name `web` as an allowed origin while `web` depends on `api`.

## Passwords

`bdev.json` is committed, so a password in it is an error. Write `${env.DB_PASSWORD}` and set `DB_PASSWORD` in your environment. Every text in the file is checked with these rules. White space means any Unicode white space, such as a no-break space.

- **Setting.** The key is exactly `password`, `passwd` or `passphrase`, in any case, followed directly by `=`. It starts the text, or follows white space, `&`, `;`, `?`, `,`, a quote or `--`. After a letter, `_`, a single `-` or anything else, it is part of another key, such as `require_password`. The value runs to the next white space, `&` or `;`, and includes any quotes and commas. It must be empty or exactly one `${env.NAME}`, and one matching pair of quotes around it is allowed.
- **URL.** A URL starts after `://` and ends at white space or a quote. Only the part before the first `/`, `?` or `#` can hold credentials. If it has an `@`, the password is the text between the first `:` and the `@`. It must be empty or exactly one `${env.NAME}`. More than one `@` is an error. If it has no `@`, each port must be a number, empty, `*` or a variable such as `$PORT`. A `${...}` counts as digits, so `${env.PORT}` and `30${N}` are accepted, but `${N}x` is not. This is strict because other text there can be a password with an unencoded `/`. One of `,` `;` `<` `>` `(` `)` `.` `|` `&` or a backtick ends a port. A `.` directly after the `:` and before an ASCII letter or digit or `_` is an error, because it can be the start of a password. This also refuses unusual text such as `http://localhost:.example`, or `http://localhost:${PORT:-:.a}/` in a command.
- **Dollar signs.** In a service's `env` values and a resource's `locator` and `namespace`, `$$` means `$`, and a port is checked as the service receives it. So `$$PORT` and `$${PORT}` are accepted as ports there. Everywhere else, such as in `command` or in a resource's `env`, `$$` stays as written and is refused as a port. A password is always checked as written: `$${env.NAME}` is plain text, not a reference, so it is refused.
- **Variable name.** A variable whose name ends in `PASSWORD`, `PASSWD` or `PASSPHRASE` must be empty or exactly one `${env.NAME}`. This also covers the `env` and `namespace_env` of a resource, so neither can have such a name.

These rules catch mistakes. They are not a security boundary, and they cannot recognise every secret. For example, they miss an API key under another name, `DB_PASSWORD=...` inside a command, `password = ...` with spaces, and a URL password that contains an unencoded `/`, `?` or `#` and looks like a port before it, such as `1234/x`, `$x/y`, `${x}/y`, `[1a]/x` or `;x/y`.

## Isolation

Every worktree has the same `bdev.json`, so a fixed database, Redis or queue address is shared by all of them. The `isolation` block names the resources that the services use. Your project creates them. Blood Localhost only compares them and passes on their addresses:

```json
"isolation": {
  "mode": "strict",
  "resources": [
    {
      "name": "main-db",
      "kind": "database",
      "used_by": ["api", "worker"],
      "env": "DATABASE_URL",
      "locator": "postgres://app:${env.DB_PASSWORD}@127.0.0.1/app_${group.key}"
    }
  ],
  "not_used": ["browser_context", "redis_namespace", "queue_destination"]
}
```

To give each group its own resource:

- Put `${group.key}` in the database name, the Redis `namespace` or the queue `namespace`. It is not allowed in the host or port.
- For SQLite or a browser profile, use a path relative to the worktree, such as `file:data/dev`. It needs no reference.
- For a file outside the worktree, put `${group.key}` in the absolute path.

`${group.key}` only names a database. Something in the project must still create it. Hooks that create and remove resources are planned for a later version.

A relative `file:` path always starts from the worktree root, even when the service has another `cwd_rel`. The service receives the absolute path, so both mean the same file. A path cannot contain `..`. As with `cwd_rel`, the daemon must resolve symlinks in a relative path and call `cwd_is_inside`.

`env` names the variable that receives the locator in each `used_by` service, and `namespace_env` the one that receives the namespace. Neither can be `PORT`.

A locator can use `${env.NAME}` in the user name, the password and the query values of a URL. Each one fills a single value, so its text must be percent-encoded. White space and control characters are refused everywhere, `@`, `:`, `/`, `?` and `#` in the user name and password, and `&`, `;`, `=`, `#`, `?` and `@` in a query value. A `file:` locator cannot use `${env.NAME}`.

In `standard` mode, shared resources are allowed, and `find_overlaps` reports them. In `strict` mode, a resource that every group would share is an error, and each of the four kinds must be declared or listed in `not_used`.

Resources are compared by what they point to, not by their text. `postgres://localhost/app` and `postgresql://me@127.0.0.1:5432/app` are the same database. An address with more than one reading, such as `127.1`, is refused. Query settings that name another server or database, such as `host`, `dbname` or `socketPath`, are refused. Settings that choose a part of the database, such as `currentSchema`, are allowed but not compared: two groups with different schemas in one database still count as sharing it. A match means that both use the same database, Redis keys, queue or file. No match means only that there is **no known sharing**, because two host names or a symlink can lead to the same place. A live check is planned.
