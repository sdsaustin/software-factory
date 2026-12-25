<!-- Part of the factory skill (skills/factory/SKILL.md). Read in full when SKILL.md sends you here; every rule in SKILL.md still applies. -->

# Parallel run

`/factory run` when `factory/config.json` `run.parallel_jobs` is above 1. Everything in `run.md` holds (start, resume, intake, delivery, stop rules, safety check, final report) except what this file changes. Jobs run in **waves**: several build side by side, and then you record them **one at a time**.

**The one rule that keeps checks honest**: while any sub-orchestrator of a wave is running, you write nothing. No state, no commit, no merge, no apply, no retro.

## A wave
1. **Stop checks** first (`run.md`), then `factoryctl ready --batch <n>`, where `<n>` is `run.parallel_jobs`, or less if `--max-jobs` allows fewer. It prints the items that may run side by side (with a domain model: one per context, and an untagged or `_platform` item alone). `none` -> Stop.
2. For each item, one after another: pick the next free job number and `factoryctl job-new <id> --title "<title>" --item B<n>` (plus `--epic`). Then `factoryctl set 'run.active=["B<n>",...]' run.current=null`, and commit (`git add factory`, `git commit -m "factory: start wave"`).
3. Spawn one sub-orchestrator per job **in one message**, as in `run.md` step 2, telling each its job already exists (skip Loop step 0) and adding these rules:
   - Other jobs run at the same time in this checkout. Never `git add` or `git commit`. Never write `factory/inbox.md`, `inbox.json`, `followups.md`, `backlog.md` or `actions-applied.json`, and add no early sign-off entry: the outer orchestrator does all of that.
   - After you write a file in your job's folder yourself (`spec.md` amendments, `answers.md`, notes in `build.md`), run `python3 factory/factoryctl.py record <id> <file name>` at once, before anything else.
   - To park: only `transition <id> needs-human`, then return `<id> PARKED <reason>`. To finish: record the approver's decision and return `<id> APPROVED`.
4. Wait until **every** sub-orchestrator has returned. A missing result line is handled as in `run.md`, one job at a time.

## Recording a wave
One job at a time, in backlog order. A scope violation in one job never excuses another's.
- **PARKED / FAILED**: write its inbox entry (`inbox-format.md`), count it in `run.consecutive_failures`, commit.
- **APPROVED**: collect its follow-ups (`collect-followups.md`). Run `factoryctl fresh <id>`.
  - Fresh: merge and record as in `run.md` step 3 (or `deliver.md`), with the safety check.
  - Stale, because an earlier job of the wave landed: `factoryctl refresh <id>` (if it says the worktree is missing, `worktree create <id>` first). `NEXT: park <text>` -> `transition <id> needs-human --reason "<text>"` and treat as PARKED. `NEXT: verify, then ...` -> spawn **one** sub-orchestrator, alone, to resume job `<id>` in headless mode from `verify`: it verifies, runs a new review round only if `refresh` asked for one, then the approver. Then merge as above. Nothing else lands while it runs, so one refresh is enough.
  - In `pr` delivery, `deliver` printing `NEXT: reverify` is the same case: use `refresh`.
- After the last job: `factoryctl set run.active=[]`, then dashboard actions (**Apply**), the retro if due, and the parked-job re-check. Commit. Next wave.

Stop conditions are read between waves: a wave that has started is always finished. If you must stop inside one (the safety check, a refused merge, an error), first write an inbox entry for every parked job in `run.active` and leave `run.active` as it is.

## Resume
`run resume` with a non-empty `run.active`: first give every job there that is in `needs-human` its inbox entry, if it has none. Then, for each other id there, one at a time and alone, do what `run.md` **Resume** does for `run.current`. Then continue with waves.
