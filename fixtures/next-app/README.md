# Next.js fixtures

The same App Router page on two Next.js versions, because the hot-reload path changed between them. See the [shared contract](../README.md) for the routes they answer.

| Folder | Next.js | Hot-reload path |
| --- | --- | --- |
| `16.0` | 16.0.11 | `/_next/webpack-hmr` |
| `16.5` | 16.5.3 | `/_next/hmr` |

- Hot-edit target: `app/hot-edit.jsx`
- `BASE_PATH=/app` moves the app under `/app`. `/healthz` and `/__bdev_marker` answer at the root as well.
- `ASSET_PREFIX=/cdn` moves the assets and the hot-reload socket under `/cdn`. When both are set, the socket uses the asset prefix.
- Set `NEXT_TELEMETRY_DISABLED=1` to turn off Next.js telemetry.
