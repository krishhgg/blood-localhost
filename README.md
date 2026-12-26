# Blood Localhost

Open the branch you mean. Keep the rest of your projects available without running every dev server all day.

Blood Localhost (`bdev`) is a native [Blood](https://github.com/anomalyco/blood) runtime for managing multi-worktree local development environments with stable URLs, automatic port assignment, live previews, process tree supervision, automatic sleep and wake, memory budgets, environment isolation, a local web preview grid, a JSON CLI, and an MCP server.

## Capabilities

- **Stable worktree routing.** Separates stable worktree and preview identities from branch display names. Routes HTTP, streaming responses, and hot-reload WebSockets over loopback (`*.localhost`) with optional local HTTPS via explicit certificate trust.
- **Framework adapters and port safety.** Launches Vite, Next.js, and custom commands with free port allocation, process identity validation, readiness checks, collision protection against unrelated processes, and a passthrough mode to run commands unchanged.
- **Process ownership and logs.** Tracks the launched process tree, start time, RSS memory, CPU usage, and streaming logs with monotonic cursors. Never signals processes it did not launch.
- **Automatic sleep, wake, and memory budgets.** Evicts the least recently used eligible idle server under idle timeout or memory pressure while respecting pins, active requests, running jobs, and stateful sockets. Coalesces concurrent wake requests into a single startup without blindly retrying ambiguous writes.
- **Service groups and isolation.** Runs multi-service groups per worktree with intra-group URL resolution, hardcoded endpoint and origin diagnostics, and strict isolated mode requiring distinct browser contexts, database identities, Redis namespaces, and queue destinations.
- **Local preview grid UI, CLI, JSON, and MCP.** Shares one control and data model across the browser UI, CLI (`--json`), HTTP API, and stdio MCP server, plus a published machine-readable readiness and identity contract for companion tools.

## Requirements

- [Blood](https://github.com/anomalyco/blood) `0.0.23` (`blood --version`)
- Clang 16+ (Xcode Command Line Tools on macOS arm64, Clang on Linux x86-64 / arm64)

## Development

```sh
blood check
blood lint
blood test
blood build -o bdev
./bdev --version
```

## License

MIT. See [LICENSE](LICENSE).
