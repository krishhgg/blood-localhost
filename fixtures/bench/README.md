# Bench

Runs dev-server tools side by side on the [fixtures](..) and records how long people wait and what the tools cost. It uses real dev servers, real Git worktrees and a real Chromium.

The latest measurement: [29 December 2026](results/2026-12-29.md).

| Tool | Version | Sleep and wake |
| --- | --- | --- |
| `direct`, the dev script on its own port | – | Unsupported |
| [Portless](https://www.npmjs.com/package/portless) | 0.19.0 | Unsupported |
| [pwt](https://www.npmjs.com/package/@jonasporto/pwt) | 0.4.0 | `pwt sleep`, then the next page load |

If a tool cannot do something, that is recorded as `unsupported`. Nothing is emulated for it. Blood Localhost is not measured yet.

## Running it

It needs Linux, because it measures processes through `/proc`, plus Node.js 24 and Git.

```sh
cd fixtures/bench
npm ci --ignore-scripts
npx playwright install chromium --only-shell
node run.mjs
node summary.mjs results/<file>.jsonl
```

This compares all tools with 1 and 8 worktrees on `vite-app`. On a quiet machine it takes about an hour. On a shared one it uses the quiet moments and may need up to a day.

| Option | Default | |
| --- | --- | --- |
| `--tools` | `direct,portless,pwt` | |
| `--worktrees` | `1,8` | |
| `--modes` | `awake,sleep` | `awake` is the control without sleep |
| `--fixture` | `vite-app` | or `next-app/16.0`, `next-app/16.5` |
| `--channel` | | `chrome` uses an installed Chrome |
| `--out` | `results/<time>.jsonl` | must not exist yet |
| `--resume` | | the raw file of a measurement that was interrupted. Repeat its other options |
| `--busy-file` | | a file that exists only while a run is measured, so that others can hold back heavy work |
| `--trial` | | allows `--rounds`, `--warm`, `--edits` and `--idle-seconds`, starts on a busy machine and counts every run |

A trial shows that everything works. Its summary says that it is not a result. The exit code is 1 if a valid run failed or the measurement is incomplete, and in a trial also if an invalid run failed. Ctrl-C stops the servers first.

## The rules

They are in [`rules.mjs`](rules.mjs), and the runner applies them by itself. They were written down and committed before the first real measurement, and [changed once](#what-changed-after-the-first-measurement) after it. The dates in Git are our own statement, and an outside reader cannot prove the order from them. A pilot helped to choose the limits, and none of its numbers are published. If a rule has to change, all cells start again. There is no option to change a rule, except in a trial.

A first start was stopped after one valid run, because the machine was too busy to finish in one go. Only waiting, repeating and resuming changed after that. The limits did not. That run does not count, and nobody looked at its values. All cells started again from zero.

A cell is one tool with one number of worktrees in one mode. "Others" is everything on the machine that does not belong to the run: not the tool, its servers, Chromium or the bench. A tool can therefore never make its own run invalid by using a lot of CPU. Memory is different: the limits for available memory and swapping look at the whole machine. On a machine with little memory, a heavy tool could make its own runs invalid.

A process belongs to the run if the bench started it, directly or through other processes, or if it carries the session's ID in its environment. This was checked by watching every process that each tool starts, also when pwt puts a server to sleep and wakes it: the monitor counted none of them as others, while a process that was detached with an empty environment on purpose did show up.

**Before a run starts**, over the last 10 seconds:

- others use at most 25% of all CPU cores on average
- at least 16 GB of memory is available

Every run waits for its own quiet moment. The whole measurement has 24 hours, including all waiting and interruptions. After that it ends as incomplete.

**A run is invalid** if any of these is true between setup and the end of teardown:

| Rule | Why |
| --- | --- |
| Others used more than 25% of the CPU on average | In the pilot, pages loaded 10 to 20% slower above about this level |
| Others used more than 50% over any 5 seconds | A short burst can hit one step and disappear in the average |
| Less than 12 GB of memory available at any moment | In the pilot, the runs that went wrong this way had 8 to 31 GB left at one end and swapped heavily |
| The machine swapped more than 25 MB | Swapped servers look small and answer late |
| A changed file took more than 5 ms to be reported, before or after the steps | The edit times would describe the machine. It is normally 0.2 to 0.4 ms |
| Chromium dropped a request because a network interface appeared or disappeared (`ERR_NETWORK_CHANGED`) | Someone started or stopped a container, for example. The page can stay empty, and that is not the tool's fault |
| More than 3 seconds without a reading of the machine | Nobody knows what happened |
| The process table could not be read after the teardown, in a run that had not failed | Nobody knows whether the teardown was clean. Whatever is left is still removed |

The runner reads the machine once a second. None of the rules looks at how fast or small the tool was.

**Repeats.** After an invalid run the runner waits for 10 new quiet seconds and repeats the run. After 5 invalid runs in a row the cell goes to the end of its round, so that the others can go on. A run that has already broken a rule is cut short. A tool that fails in a valid run is not repeated: that is a result, and it is counted.

**Interruptions.** `--resume` goes on with the same plan and keeps the finished runs. The run that was interrupted starts again, also if Ctrl-C came during its teardown. A run that had already failed keeps that result, and so does one whose teardown was over. The runner refuses if the machine, a version, an option, a rule, the measuring code or its commit is different. Every record holds that commit.

**Rounds.** Every cell needs 10 valid runs. Each round holds every cell once, so a slow hour affects all tools alike. The order inside each round is shuffled with the fixed seed 1.

**What is reported.** The samples of one run are alike, so every run counts once, with its median. The reported number is the median of the 10 runs. Next to it are:

- the likely range, from the second lowest to the second highest run. It holds the true median with 98% confidence, whatever the distribution looks like
- the lowest and the highest run
- the p95 of all single samples, if there are at least 20

The summary also shows how long each cell waited and how many runs of each tool were invalid. Fast tools have shorter runs, and a short run is less likely to be disturbed. If a tool lost clearly more runs than the others (Fisher's exact test, below 5%, counting only modes that every tool can do), the summary says so, because its valid runs are then a selected set.

One tool is called better than another only if their likely ranges do not overlap. For times, the medians also have to be at least 5 ms apart, because the page is checked about every 4 ms.

Nothing is dropped silently. Every run is in the raw file, and the summary lists each invalid one with its reason.

### Why 10 runs

Memory is the reason. A run gives one independent memory reading. Reading more often within a run does not help, because a server settles at one size and stays there: in the pilot, the two windows of a run usually differed by less than 2% and never by more than 7%, but equal runs with one worktree differed by up to 18%. The pilot had 3 runs per cell, and no range can be given for so few. Six are the least for 95% confidence, but then one odd run stretches the range. With 10, the range can leave out the lowest and the highest run.

## What a run does

Every run builds a new repository with one worktree per app and installs the dependencies, neither of which is timed. The main checkout is not served. Every tool gets the same command, `npm run dev`, and the same small environment. Variables such as `DATABASE_URL` in your shell are not passed on. The steps are the same too:

| Step | Metric | From, to |
| --- | --- | --- |
| Set up | `setup_ms` | The tool's one-time work: configuration, starting its proxy |
| Start, one worktree after another | `start_ms` | Command, usable page. The tool is asked for the address before |
| Load each page 10 more times | `warm_ms` | Navigation, usable page |
| Edit a source file 5 times per worktree | `edit_ms` | Save, new text in the open page |
| Close the pages and wait | `idle` | Memory and CPU over 10 seconds |
| Sleep and wait | `sleep_ms`, `asleep` | The tool's command; memory and CPU |
| Open the sleeping page | `wake_ms` | Navigation, usable page |
| Tear down | `teardown_ms` | The tool's own commands, until they return. Only written if every step worked within 90 seconds, no process was left, and Ctrl-C had not come |

In the `awake` control, everything stays up for a second window (`left awake`) and the pages are then opened again (`revisit_ms`). Compare `wake_ms` with that.

A page is usable when the app has rendered with its own data. Every page load must show the right branch, commit, worktree and source text. A wrong one ends the run as `wrong-branch`. Processes that outlive the teardown fail the run.

Only one thing is measured at a time.

## Memory and CPU

Both come from `/proc` and are counted the same way for every tool. Each process inherits the run's ID from its environment, and the dev command also marks its own processes as `workload`. The rest of the run's processes are the tool, reported as `supervisor` in the raw file and `tool` in the summary. `whole` is both together. The browser and the bench are not counted.

- Memory is PSS plus swapped-out PSS. Shared pages are divided between the processes that use them, and swapping does not look like a saving. RSS is in the raw file.
- Compare `whole`, not `tool`. A tool that runs on the same Node.js file as the apps shares that file with them, so `tool` looks smaller than for a tool that is a program of its own. It also rises when the apps end, without the tool growing.
- PSS also divides a program file between strangers. If another project runs the same `node` file, every server here looks up to 25 MB smaller. The bench therefore gives its runs a copy of Node.js of their own. The pilot did not, which is a second reason not to use its memory numbers.
- CPU is a share of one core over the quiet window. A process that starts and exits inside the window is missed.

## What changed after the first measurement

The measurement of 29 December 2026 used the code before these changes. Its raw file cannot be continued, and its numbers must not be mixed with later ones.

| Change | Why it is fair to every tool |
| --- | --- |
| A run in which Chromium dropped a request with `ERR_NETWORK_CHANGED` is invalid | The browser and the machine cause this, never the tool. The rule is the same for all and does not look at a time or a size |
| A run that had not failed is invalid if the process table could not be read after its teardown | The machine causes this, never the tool. The rule is the same for all |
| `pwt` stops all its servers at once in the teardown | `direct` and `portless` already did. Changes `teardown_ms` of `pwt` |
| Every tool is asked for the address before `start_ms` begins | `pwt` answers with a command of about 50 ms, `portless` has a fixed name, and `direct` looks for a free port. None of that is starting a server |
| `pwt` gets free ports instead of always the same ones | The other two already got free ports. The dev command is the same |
| A run begins with a new reading of the machine | The first reading could cover the end of `npm ci`. The installs are the same for every tool |

## Limits

- Linux only.
- pwt is put to sleep by command. Its idle timer is off, so the time a real user waits before it sleeps is not measured.
- Portless runs on plain HTTP with `--unprivileged`, which installs no certificate and needs no `sudo`. Its default is HTTPS.
- The machine may be shared. The rules keep out the busy moments, not every influence of other work.
- The rule for `ERR_NETWORK_CHANGED` sees dropped requests only. A hot-reload socket that is closed for the same reason is not seen.
- pwt 0.4.0 refuses to stop a server for about half a second after a wake. Every tool gets the same one-second pause before teardown, outside the measurement.
- `start_ms` samples in one run are not alike: the eighth server starts with seven already running.

## Raw results

One JSON object per line:

- `session`: machine, tool versions, rules and options. No host name, user name or path.
- `sample`: one timing. `command_ms` and `healthy_ms` split up a start. `waiting_pages` counts the pages a tool showed before the app, such as pwt's boot page.
- `processes`: memory and CPU for one window.
- `resume`: a continued measurement.
- `run`: what the tool did (`status`), whether the run counts (`valid`, `invalid_because`), restarts nobody asked for, page errors, and every reading of the machine.
- `end`: whether the measurement is complete.

## Adding a tool

Write an adapter in `adapters/` and add it to `ADAPTERS` in `run.mjs`. It has a `name`, a `version()`, an `unsupported` list, and a `setup()` that returns:

- `url(worktree)`: the address of the app, asked before the clock starts
- `start(worktree)`: runs the tool's command
- `sleep(worktree)`: only if the tool can sleep. Loading the URL must wake it
- `teardown(failed)`: stops everything with the tool's own commands, all worktrees at once. It calls `failed(error)` as soon as a step fails and goes on, so that a later Ctrl-C does not hide the failure

Visits, edits, measurements and rules are shared, so an adapter cannot change them.

`npm test` checks the bench itself. It feeds the rules made-up readings on both sides of every limit, checks that an interrupted plan goes on exactly as it would have, and that a wrong branch, a leftover process and a sleep that does nothing each fail a run.
