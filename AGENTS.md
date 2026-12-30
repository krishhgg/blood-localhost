# Agent instructions

Blood Localhost is written in Blood `0.0.23`.

## Core commands

```sh
blood test
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal
./scripts/ci/verify-formal-inventory.sh
blood check
blood lint
blood build -o bdev
```

## Pull request workflow

- Keep PRs small, focused, and independently verifiable.
- Run `blood check`, `blood lint`, `blood test`, and `./scripts/ci/verify-formal-inventory.sh` on every PR.
- Prove behavior against real binaries, real processes, and real fixtures before marking a PR ready.
- Never weaken tests, assertions, or formal properties to make a check pass.
- Do not commit secrets, local certificates, runtime state directories, or `.env` files.

## Verification skills

Project-local verification skills live under `.cursor/skills/`:

- End-to-end verification skill: `.cursor/skills/verify-blood-localhost/SKILL.md` (with feature map under `.cursor/skills/verify-blood-localhost/features/`).
- Formal verification skill: `.cursor/skills/verify-blood-localhost-formal/SKILL.md` (covering exact `pkg/verify` models of the pure `src/kernel/` reducer, which the live daemon does not call yet apart from two pure decision functions, for routing, single-flight wake, write safety, process identity, eviction, two-incarnation worker metrics, composed lifecycle, shared lifecycle decisions, apps that are running and not ready, memory nobody measured, apps whose root process ended first, temporal liveness, linearizability, predeclared reachability, and all 79 pinned mutants in `src/kernel/formal_tests.blood`).

Upkeep rules:

- When a PR adds, changes, or removes a user-facing feature, update `.cursor/skills/verify-blood-localhost/` and its feature map in the same PR.
- When a PR changes `src/kernel/` or any formally verified state machine or invariant, follow `.cursor/skills/verify-blood-localhost-formal/SKILL.md`, rerun `./scripts/ci/verify-formal-inventory.sh`, confirm all 79 pinned mutants fail with their expected `FailureId`, and advance the skill's sync commit only after confirming model-to-code fidelity.
- When a verification step fails, determine whether the app or the skill drifted, and fix the root cause.
