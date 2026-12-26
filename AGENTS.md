# Agent instructions

Blood Localhost is written in Blood `0.0.23`.

## Core commands

```sh
blood test
blood check
blood lint
blood build -o bdev
```

## Pull request workflow

- Keep PRs small, focused, and independently verifiable.
- Run `blood check`, `blood lint`, and `blood test` on every PR.
- Prove behavior against real binaries, real processes, and real fixtures before marking a PR ready.
- Never weaken tests, assertions, or formal properties to make a check pass.
- Do not commit secrets, local certificates, runtime state directories, or `.env` files.

## Verification skills

Project-local verification skills live under `.cursor/skills/` once added:

- End-to-end verification skill: `.cursor/skills/verify-blood-localhost/SKILL.md` (with feature map under `.cursor/skills/verify-blood-localhost/features/`).
- Formal verification skill: `.cursor/skills/verify-blood-localhost-formal/SKILL.md` (covering core routing, single-flight wake, process identity, and eviction state machines).

Upkeep rules:

- When a PR adds, changes, or removes a user-facing feature, update `.cursor/skills/verify-blood-localhost/` and its feature map in the same PR.
- When a PR changes formally verified state machines or invariants, rerun the formal verification skill, confirm it still catches broken variants, and advance its sync commit only after confirming fidelity.
- When a verification step fails, determine whether the app or the skill drifted, and fix the root cause.
