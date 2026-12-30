# Contract and worktree identity

Contract and worktree identity lets a user inspect the machine-readable `blood-localhost/v1` contract, register Git worktrees into a durable local registry with stable `*.bdev.localhost` hostnames, observe live branch and commit state, and resolve targets while rejecting deleted, ambiguous, or malformed invocations.

## Sub-features

- `cli-version` prints the exact package and contract version string on stdout.
- `contract-descriptor` prints the canonical `blood-localhost/v1` JSON contract and rejects unsupported schema versions.
- `register-clones-and-worktrees` assigns distinct repo IDs to independent clones and shared repo IDs with distinct worktree IDs to linked worktrees.
- `live-revision-tracking` reflects branch switches, branch renames, dirty working trees, detached HEAD, and unborn branches against real Git state without changing preview IDs.
- `relocation-and-copy-guard` preserves identity across `git worktree move` and defeats `cp -R` admin-dir copies by minting a fresh identity.
- `readonly-and-nested-tombstone` registers read-only repos gracefully and permanently tombstones deleted nested worktrees with `WORKTREE_REMOVED` (`410`) without falling back to a parent repo or resurrecting tombstoned routes. The message gives the reason and says how to add the checkout again (`bdev run`). After `bdev remove` it does not say that the folder is gone.
- `unavailable-is-not-removed` answers `503 WORKTREE_METADATA_UNAVAILABLE`, never a tombstone, while a checkout is unreadable, on another device, locked by Git or missing together with its parent folder, and names `bdev remove <preview_id>`. A checkout that only got a new device number keeps its preview ID and URL if its ID file still matches.
- `concurrent-and-strict-cli` keeps concurrent registrations consistent under file locking and rejects bogus flags, unknown subcommands, and ambiguous selectors on stderr with nonzero exit codes and empty stdout.

## How to get to it (user POV)

- Run `bdev --version` or `bdev -V` in a terminal.
- Run `bdev contract [--json] [--schema-version VER]` in a terminal.
- Run `bdev register [--path DIR] [--service NAME] [--state-dir DIR] [--json]` inside or targeting a Git worktree.
- Run `bdev list [--state-dir DIR] [--json]` to inspect all registered previews and tombstones. As text, `list` and `status` show the whole address with `http://` and the port. Without a daemon, `list` takes the port from the saved `proxy-ports.json` and shows only the host if there is none. The JSON does not change. Every command answers an unknown target with the hint to run `bdev list`.
- Run `bdev resolve <preview_id|worktree_id|host|branch> [--state-dir DIR] [--json]` to look up a single preview.

## Driving it with scripts/verify-e2e.sh

Preconditions:

- Blood `0.0.23`, Clang 16+, `git`, and `python3` are available on `PATH`.
- `BLOOD_LOCALHOST_HOME` is isolated to `${SCRATCH_DIR}/state` and `EVIDENCE_DIR` is outside `${SCRATCH_DIR}`.
- Doctor has passed for `${BDEV_BIN}`.

- **Verify version and contract parity.** Run `"${BDEV_BIN}" --version` and `python3 scripts/validate-contract.py --bdev "${BDEV_BIN}"`. Exit code is `0`, stdout equals `bdev 0.1.0 (blood-localhost/v1)`, stderr is empty, and `bdev contract --json` matches `contracts/examples/valid/contract-descriptor-valid.json`.
- **Reject unsupported schema version.** Run `"${BDEV_BIN}" contract --schema-version blood-localhost/v99 --json`. Exit code is nonzero (`2`), stdout is empty, and stderr contains valid `ErrorResponse` JSON with `error.code == "UNSUPPORTED_SCHEMA_VERSION"`.
- **Register two independent clones and test ambiguity.** Clone one origin repo to `clone-a` and `clone-b`, run `"${BDEV_BIN}" register --path "${SCRATCH_DIR}/repos/clone-a" --json` and `"${BDEV_BIN}" register --path "${SCRATCH_DIR}/repos/clone-b" --json`. Both snapshots pass `validate-contract.py --payload`, have distinct `project_id`, `worktree_id`, `preview_id`, and `host`, omit `launch_nonce` from stdout, leave `0600` permissions on `state.json`, `journal.jsonl`, and `<git_dir>/blood-localhost-worktree-id` (whose contents match the registered `worktree_id`). Running `"${BDEV_BIN}" resolve main --json` exits nonzero with `AMBIGUOUS_TARGET` and 2 candidates on stderr.
- **Verify linked worktree and `git worktree move`.** Add linked worktree `wt-a`, register it with `--service api`, confirm `<git_dir>/blood-localhost-worktree-id` matches `worktree_id`, confirm it shares `project_id` with its main clone and has host `api-<preview_token>.bdev.localhost`. Run `git -C "${SCRATCH_DIR}/repos/clone-a" worktree move ... wt-b`, then run `"${BDEV_BIN}" resolve "<preview_id>" --json`. Identity is unchanged and `worktree_path` points to canonical `wt-b`.
- **Track live Git state changes.** Switch branch, rename branch, dirty the tree, detach HEAD, and register an unborn `git init` repo. Confirm `"${BDEV_BIN}" list --json` and `"${BDEV_BIN}" resolve <preview_id> --json` match real `git` CLI state while keeping `preview_id` and `worktree_id` constant.
- **Defeat `cp -R` and support read-only repos.** Copy `clone-b` with `cp -R` and register the copy; confirm a brand new `worktree_id` and `project_id` are minted without aliasing `clone-b` and the copy's anchor file matches its new `worktree_id`. Mark a separate repo `chmod -R a-w` (`0555` on `.git`), register it, confirm no anchor file was created, explicitly run `"${BDEV_BIN}" resolve <ro_preview_id> --json` while `.git` is still `0555` read-only, then restore write bits before cleanup.
- **Tombstone deleted nested worktree without parent fallback.** Create a nested repo inside a parent repo, register the nested repo, delete the nested repo and replace it with an empty directory. Run `"${BDEV_BIN}" resolve "<nested_preview_id>" --json`. Exit code is nonzero with empty stdout and `WORKTREE_REMOVED` (`http_status: 410`) on stderr. Recreate a new repo at the same nested path and register it; confirm a new `preview_id` is minted, explicitly re-resolve the original tombstoned `preview_id` to prove it still fails `410 WORKTREE_REMOVED`, and resolve the new `preview_id`.
- **Verify concurrent registration and strict CLI errors.** Run 4 parallel `"${BDEV_BIN}" register --path "${SCRATCH_DIR}/repos/concurrent" --json` processes and confirm all 4 exit `0` with empty stderr and the same `worktree_id` and `preview_id`. Run `"${BDEV_BIN}" --bogus`, `"${BDEV_BIN}" --version --invalid`, `"${BDEV_BIN}" bogus-subcommand`, `"${BDEV_BIN}"`, and `"${BDEV_BIN}" --bogus --json`; confirm every command exits nonzero with empty stdout and structured stderr diagnostics.
- **Proof and cleanup.** Run `./scripts/verify-e2e.sh`. Confirm every CLI invocation writes separate `*.stdout.txt` and `*.stderr.txt` artifacts, scratch repos and state directory are deleted on exit, and `${EVIDENCE_DIR}/summary.json` plus all captured proof artifacts remain readable on disk.

## Gotchas

- Never merge stderr into stdout (`2>&1`) when validating `--json` output; error responses intentionally write only to stderr so stdout stays either valid JSON or empty.
- Restore write permissions (`chmod -R u+w`) on the read-only fixture before deleting `${SCRATCH_DIR}`, otherwise cleanup fails on POSIX filesystems.
- Do not place `${EVIDENCE_DIR}` inside `${SCRATCH_DIR}` or cleanup will erase the proof artifacts.
- On macOS, `/var` resolves to `/private/var`; compare canonical `worktree_path` values with `realpath` or Python `Path.resolve()`.
