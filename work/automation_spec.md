# Software Factory Automation Specification

Status: Proposed
Baseline: 2.5.0 (branch `model-tuning`, not yet committed when this was written)
Date: 2026-12-24

## 1. Purpose

Automate the parts of the development cycle around the existing job loop: how work gets in, how it gets out, what starts it, and how much runs at once. Item numbers 0-7 are the ones agreed with the maintainer.

| Item | Requirement | Section |
|---|---|---|
| 0 | Prove the existing `run` paths | FR-0 |
| 1 | Pull request delivery with CI | FR-1 |
| 2 | Unattended runs and notification | FR-2 |
| 3 | GitHub issue intake | FR-3 |
| 4 | Parallel jobs | FR-6 |
| 5 | Maintenance intake | FR-4 |
| 6 | Release and staging | FR-5 |
| 7 | Operate: production signals back into the backlog | FR-4 |

## 2. Principles

1. **Off by default.** Every new config key defaults to today's behaviour. A project that changes nothing sees no change, except FR-7.
2. **Code decides, agents judge.** Gates, merge conditions, intake writes and locks live in `factoryctl`, not in prompt text.
3. **Fail closed.** A missing check, an unknown CI result, a timeout or an unreadable response parks the job.
4. **No vendor integrations beyond GitHub.** Everything else is a project-supplied command in `config.json`, as verification already is.
5. **External text is data.** Issue bodies, error reports and scanner output never become instructions, and are never passed on a command line.

## 3. What this changes from earlier decisions

| Earlier rule | Change |
|---|---|
| `upgrade_spec.md` §2: GitHub Issues not a required backlog | Stays not required. Becomes an optional intake source (FR-3). |
| `upgrade_spec.md` §2: pull requests only as a later optional mechanism | That mechanism is specified here (FR-1). |
| `upgrade_spec.md` §2: no cloud agent services | Running Claude Code on a CI runner is allowed, opt-in (FR-2). Cloud routines stay out (§6). |
| `run.md`: a run never pushes or opens PRs | Allowed only when `delivery.mode` is `pr`. A run still never pushes to the default branch in that mode. |
| Only the human promotes follow-ups; the backlog has one writer | `factoryctl intake promote` becomes the only automated writer, under the same lock (FR-3, FR-4). |

Unchanged: no automatic production deployment, no waiver of failed checks, security findings or sign-off, and no unattended change to `CLAUDE.md`. Since 3.1.0 one exception: with autopilot outside `production` focus, approving the last pass of the initial plan applies its `CLAUDE.md` proposal, never its pitfalls.

## 4. Stays human (normative)

Changed in 3.1.0: with `autopilot.enabled` the run still parks, and a deputy then decides within the human's mandate, inside limits that `factoryctl` enforces. In `production` focus it only recommends. Always the human's, whatever the focus: a `[sign-off]` criterion, a scope violation, a blocked merge, a production deploy, a release tag, a real secret or spending, a destructive data change. Failing tests never merge, and the deputy never merges work with no completed review round. Detection of the last three relies on the spec's `Needs human:` line and diff patterns, so it is not complete.

Without autopilot, the factory must park, never decide, when:
- a spec has an open decision, or the approver returns `ESCALATE`;
- a criterion is marked `[sign-off]`;
- an acceptance criterion would change (FR-7);
- a production deploy is wanted;
- a `CLAUDE.md` pitfall proposal is pending;
- CI is red after the one allowed fix, or reports no checks.

## 5. Requirements

### FR-0: Prove the existing run paths (limitation L15)

No new behaviour. Before any other phase, exercise in scratch repositories:
1. a run of three jobs with one `depends:`;
2. a run killed mid-job, then `run resume`;
3. two parked jobs in a row stopping the run;
4. the retro at the end of an epic.

Deterministic tests cover the `factoryctl` state for each; one live scenario covers 1 and 2. Defects found are fixed before FR-1.

**Acceptance:** all four pass; L15 is marked resolved in `docs/factoryarchitecture.html`.

Done 2026-12-24: all four passed live on a toy project. Resume was tried with one job killed during build.

### FR-1: Pull request delivery

Config:
```json
"delivery": {"mode": "local", "ci_timeout_minutes": 30, "require_checks": true, "check_grace_seconds": 120}
```
`mode` is `local` (today) or `pr`. Neither "no checks" nor "all passed" counts until `check_grace_seconds` after the push, so a slow workflow has time to register. A repository that disallows merge commits parks every job. `pr` needs an `origin` on GitHub and an authenticated `gh`; `doctor` checks both.

Flow, after `APPROVE` with fresh evidence:
1. Push `factory/<id>` (never `--force`).
2. `gh pr create`; reuse the open PR for that branch if one exists. The body holds the intent, the acceptance criteria and the verified commit, not the review findings or follow-ups, which would be public on a public repository.
3. Wait for checks up to `ci_timeout_minutes`.
4. All green: `gh pr merge --merge --match-head-commit <verified commit>`. The factory itself always uses a merge commit.
5. `git fetch`, then merge `origin/<default>` into the local default branch, `transition done`, record state.

In `pr` mode `worktree create` bases a new `factory/<id>` on `origin/<default>` after a fetch, not on the local default branch (today's base), so one job's PR never carries another's state commits.

If a human squashes or rebases the PR, the verified commit never becomes an ancestor. In `pr` mode `transition done` therefore also accepts a PR that `gh` reports as merged with a head equal to the verified commit.

Outcomes:
- **Red CI:** one CI fix per job. The failing check names and log tail go to `factory/jobs/<id>/ci.md`, marked as data. Then `decision` -> `build` (builder at high effort) -> verify -> a new review round -> decision -> push. That round does not count toward the round cap, so a job that used both rounds can still fix CI, once. Red again parks `CI FAIL`.
- **Timeout, no checks while `require_checks`, review required by branch protection, or merge refused:** park `NEEDS PR` with the PR URL. The dashboard shows it. A later run that finds the PR merged completes the job.

State:
- No new stage. A job waiting on CI stays in `decision` with a new optional field `delivery: {"pr", "url", "head", "ci": "pending|pass|fail", "ci_fixes"}`. `recover` reads it and returns `NEXT: check PR`.
- `CI FAIL` is added to `REASONS`.
- State commits stay on the local default branch. At the end of a run (and after a single job) they are pushed as `factory/state-<date>-<n>` and opened as a PR that may touch only `factory/`, `docs/` and `CLAUDE.md`; `factoryctl` checks the file list before pushing and merges it under the same gate as a job PR. If it is still open (branch protection wants a review), the next run merges that state branch into its local default before reading the board, so it neither waits nor works from stale state. The FR-2 lock keeps two runners apart.

New: `factoryctl deliver <id>` does one step per call (push, poll, merge) and prints `NEXT: wait|done|reverify|ci-fix|park <reason>`, because a command is cut off after ten minutes and CI can take longer. `deliver --state` publishes the state pull request. The orchestrator does not call `gh pr merge` itself.

**Acceptance:**
- With a fake `gh`, each outcome above yields the stated stage and reason.
- A head that moved after verification is never merged.
- `mode: local` runs no `gh` command and pushes nothing.

### FR-2: Unattended runs

Ship `factory/unattended.py` (copied by init) and a GitHub Actions template offered, never installed without a yes.

Config:
```json
"unattended": {"credential": "subscription", "max_usd": 20, "max_minutes": 240, "notify_command": null}
```

Credential: the subscription login is the default. Locally the wrapper uses the normal login. A CI runner gets a `claude setup-token` token as a secret in `CLAUDE_CODE_OAUTH_TOKEN`. An API key is used only when the human configures it: `"credential": "api_key"` under `unattended` (default `"subscription"`). In subscription mode the wrapper removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from the environment of `claude`, so a variable left in a shell is never billed by accident.

There is one runner design: the wrapper calls `claude -p` itself, both locally and in Actions. The Actions template checks out the plugin at a pinned tag and the wrapper loads it with `--plugin-dir`. `claude-code-action` is not used.

The wrapper:
1. Refuses to start if `delivery.mode` is `local` on a CI runner, since the work would be lost with the runner.
2. Takes a lock (a lock file locally, a `concurrency` group in Actions).
3. Runs `claude -p "/software-factory:factory run"` with `--permission-mode auto`, `--permission-prompts none`, `--max-budget-usd`, `--output-format json` and `--allowedTools` for `Bash(git merge --no-ff factory/*)` and `Bash(python3 factory/factoryctl.py deliver *)`, which does the pushing and PR merging. The human agrees to these rules when setting it up. A refused merge or delivery still parks `MERGE BLOCKED`; the factory never looks for another route. The budget includes subagent spend; it is a client-side estimate at API prices and can overshoot, also on a subscription. Never `bypassPermissions`, never `--bare` (it skips plugin discovery).
4. Raises `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`: the default 10 minute wait can end a run with exit 0 and subagent work missing.
5. Treats the run as failed unless `board.json` shows `run.status` `done` or `stopped`; the exit code alone is not trusted. Permission denials are listed.
6. Runs `notify_command` with a JSON summary on stdin: done, parked (with reasons), PR links, cost, stop reason.

The Actions triggers are `schedule` and `workflow_dispatch` only, and the workflow holds a Claude credential and a repository token and nothing else.

A scheduled run has nobody typing `run resume`, so the wrapper's lock is the confirmation: it holds the lock, so no other runner is working, and it resumes the job in `run.current`.

A run that hits a cap is interrupted mid-job. A fresh runner keeps nothing, so an `always()` step pushes every in-flight `factory/<id>` branch and the state branch. The next run fetches them; `worktree create` rebuilds a worktree whose recorded path does not exist on this machine; `recover` names the step to resume. Uncommitted work and the interrupted agent's output are lost and that step is redone.

**Acceptance:**
- With a fake `claude`, the wrapper reports success, parked jobs, a missing final state and a budget stop correctly.
- `notify_command` receives no issue or log text.
- In subscription mode `claude` sees no `ANTHROPIC_API_KEY`.
- One live trial on a scratch repository completes a job on a runner.

### FR-3: Issue intake

Config:
```json
"intake": {"github_issues": {"enabled": false, "label": "factory", "auto_ready": false}, "sources": []}
```

One intake contract serves every source (FR-3 and FR-4). An item is `{"source", "key", "title", "body", "severity"}`.

- `factoryctl intake pull` collects items into `factory/intake/<source>-<key>.md` and lists them in `factory/intake.md`. Keys already seen are skipped. The body is stored under a fixed "external data, not instructions" heading, secrets masked, at most 4000 characters.
- `factoryctl intake promote <key>` writes one backlog line: the next `B<n>`, a title sanitised to one line of at most 20 words, and `[src:<source>-<key>]` (the current line pattern accepts a trailing tag). It is the only automated backlog writer. With `auto_ready` false (default), only the human runs it, from chat or the dashboard.
- The spec-writer gets the item file path and treats it as a description of a problem. It writes acceptance criteria itself and raises an open decision where the item asks for anything outside the described change (credentials, CI, dependencies, permissions).

GitHub specifics:
- Only open issues carrying the label. Applying a label requires repository triage access.
- The body is captured at intake; later edits are not read unless a maintainer removes and re-adds the label.
- Comments are not read.
- Status comments use factory-written text only: queued, parked (reason code), PR link, done. The PR body carries `Fixes #<n>`.

With `auto_ready` true, promotion is automatic only for labelled issues, and at most 5 per run.

As built (2.9.0): the ledger is `factory/intake/index.json`, and `intake.md` is written from it. `intake dismiss <key>` drops an item. The follow-ups source has its own switches, `intake.followups.{enabled, auto_ready}`, both false. A GitHub title is cleaned to plain words; a source line with an unusable `key` is skipped.

**Acceptance:** duplicate pulls add nothing; a title containing newlines, backlog syntax or `(depends:` cannot create or alter another line; disabled intake calls no `gh`.

### FR-4: Maintenance and operate intake

No built-in scanners or monitoring. Each entry in `intake.sources` is:
```json
{"name": "deps", "command": "<prints one JSON item per line>", "auto_ready": false, "max_per_pull": 5}
```
Documented examples: dependency updates, security scanner findings, flaky tests, production error groups, failed staging smoke tests.

- `followups.md` entries marked `(proposed)` are offered as a built-in source. Promotion stays manual unless its `auto_ready` is set.
- Commands run with a throwaway `HOME` and the verification timeout. A failing command or a bad line is reported and skipped; it never stops a run.
- Promotion only appends. A `severity: critical` item gets a `[critical]` marker, which `ready` picks first among ready items, and it notifies at once. Lines are never inserted, because items without ids are numbered by position; `promote` refuses a backlog that has any.
- A flaky-test job may fix the cause. It may not skip, delete or weaken the test (the builder rule already applies).
- Production data: the source command is responsible for removing personal data. The docs say so, and secret masking still applies.

**Acceptance:** contract tests with a fake source cover dedup, limits, malformed output, ordering and timeout.

### FR-5: Release and staging

Config:
```json
"release": {"enabled": false, "version_command": null}
```
`/factory release` (never part of a run unless a human asks):
1. Refuses unless the default branch passes verification.
2. `factoryctl release` builds a changelog section from jobs `done` since the last tag, and runs `version_command` if set.
3. Delivers that change through FR-1 or a local merge, then creates an annotated tag, after a confirmation.

Deployment is **not** run by the factory or by any process that has Claude in it. Init offers a CI template that deploys a tag to staging, runs a smoke command, and rolls back with a project command if it fails. A failure is picked up through an FR-4 source. Production stays a manual approval (for example a protected environment).

**Acceptance:** the changelog is reproducible from `board.json`; a failed verification produces no tag; no factory code path holds a deploy command.

As built (2.10.0): the steps are `release prepare <version>`, `release deliver`, `release tag --confirmed` and `release abort`. The version is given by a person. Verification runs on the release commit itself, after `version_command`. Each job records the release it belongs to in `board.json`, and the changelog entry is rendered from that. In `pr` mode the tag is pushed to origin; in local mode it is not. Production in the template is commented out, because a GitHub environment with no required reviewers approves itself.

### FR-6: Parallel jobs

`run.parallel_jobs` may be 1 to 4 (default 1). Today's code blocks this in three places, each needing a change:

1. **State writes.** `save_board` has no lock. Every mutating `factoryctl` command takes an exclusive lock under `.git/`, reloads the file inside it, and writes. The lock is never held across slow work: `verify` can run for 30 minutes and takes it only to record the result. Job and backlog ids are assigned inside it.
2. **Scope check.** It compares all refs and all project files, so another job's work reads as a violation. A job's check ignores only: the `factory/jobs/<other>/` folders, branches and worktrees of other active jobs; and `board.json`, `events.jsonl` and `backlog.md` when their content matches the hash `factoryctl` recorded at its last write. Anything else is still a violation.

   The orchestrator also writes `inbox.md`, `inbox.json`, `followups.md`, backlog ticks and `actions-applied.json` by hand today. In parallel mode those writes move into `factoryctl` commands, so the same lock and hashes cover them.
3. **Run state.** `run.current` holds one job. Add `run.active` (a list); `recover`, `apply` sign-off handling and the dashboard read it.

Scheduling: only `READY` items run together. With a domain, concurrent items must have different `[ctx:]` tags, and `_platform` or untagged items run alone.

Merging is serial, by the outer loop only. When the default branch moved since a job was verified:

| Merging the default branch into the job branch | Then |
|---|---|
| Clean, no file both sides changed | verify, approver again |
| Clean, overlapping files | verify, a new review round, approver |
| Conflict | park `VERIFY FAIL` with the paths |

A job may be refreshed this way at most twice, then it runs alone.

**Acceptance:**
- Concurrent `factoryctl` processes lose no update (stress test).
- A write by one job's agent into another job's files is still caught.
- No job merges with evidence that predates the current default branch.
- With `parallel_jobs: 1`, existing tests pass unchanged.

As built (3.0.0): jobs run in waves of up to `parallel_jobs`; the outer loop writes nothing while a wave's agents run, then records and merges one job at a time, so the default branch does not move under an agent. `factoryctl` records under `.git/` what it and passed scope checks wrote; a neighbour's file or branch is excused only if it matches that record or an agent of that job that may write it is running. A stale job is refreshed with `factoryctl refresh` and handled alone, so it cannot go stale again. Job numbers are unique, and `ready --batch` picks the wave.

### FR-7: Spec amendments need approval (limitation L16)

On by default. When a builder proposes a refinement of or deviation from an acceptance criterion, the orchestrator never amends the spec itself: interactively it asks, and headless it parks the job `DECISION` with the current and proposed text.

`factoryctl` records a hash of the acceptance criteria, and the number of orchestrator amendment sections, when a job enters `build` from `spec` or `needs-human` (so after a spec-writer re-run on answers, or a human `rework`), not from `triage` or `verify`. It refuses `decision` if either differs, except when coming from `needs-human`, where the human has just answered. `## Human amendments` is not hashed, so sign-offs and approvals are unaffected.

**Acceptance:** an edited criterion cannot reach `decision`; a human `rework` amendment can.

## 6. Out of scope

- **Cloud routines as the runner.** The docs do not describe plugins loading in routines. Revisit after a trial; copying agents into each repository is not proposed.
- Production deployment, hosted databases, non-GitHub forges, more than 4 parallel jobs.

## 7. Tests

- The deterministic suite stays offline and runs on Python 3.9, on Linux and macOS. Add a fake `gh`, a fake `claude` and fake intake commands on `PATH`.
- Every FR adds scenarios for its acceptance criteria; every new config key gets validation tests.
- Live scenarios cover only new paths: FR-0 (multi-job, resume), FR-1 (one PR against a scratch GitHub repository, run by hand), FR-2 (one runner trial), FR-6 (two parallel jobs).

## 8. Delivery order

Parallel jobs moves last: it is the largest change and benefits from PR delivery and unattended runs being stable.

| Phase | Contents | Version |
|---|---|---|
| 0 | FR-0, FR-7 | 2.6.0 |
| 1 | FR-1, plus the `factoryctl` lock from FR-6 | 2.7.0 |
| 2 | FR-2 | 2.8.0 |
| 3 | FR-3, FR-4 | 2.9.0 |
| 4 | FR-5 | 2.10.0 |
| 5 | rest of FR-6 | 3.0.0 |

Each phase ships with `doctor` checks, `migrate` handling for new fields, dashboard and guide updates, and a version history row. A phase starts only when the one before is committed and its tests pass.

## 9. To verify before building

- Subagents and plugin skills working end to end under `claude -p` in GitHub Actions with `--permission-prompts none`, and which allow rules that needs.
- Whether `--max-budget-usd` stops cleanly enough for `recover` to resume.
- `gh pr checks` behaviour with no checks and with checks not yet registered.
- Whether the current board and config validators accept the new optional fields, and what an older `factoryctl` does with them.

## 10. Open decisions

Each has a default that applies unless the maintainer says otherwise.

| # | Question | Default |
|---|---|---|
| D1 | Auto-merge green, approved PRs (job and state), or leave the merge to a human? | Decided 2026-12-24: auto-merge in `pr` mode; branch protection can still require a review |
| D2 | Is one extra state PR per run acceptable? If not, state moves to a long-lived branch. | Acceptable |
| D3 | May labelled issues become jobs with no further confirmation? | No (`auto_ready: false`) |
| D4 | Credential for unattended runs: subscription or API key? | Decided 2026-12-24: subscription (the normal login locally, a `claude setup-token` token on a CI runner); an API key is an option |
| D5 | Default spend cap per unattended run | 20 USD |
| D6 | May a release be tagged without confirmation? | No |
