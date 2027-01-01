<!-- Part of the factory skill (skills/factory/SKILL.md). Read in full when SKILL.md sends you here; every rule in SKILL.md still applies. -->

# Autopilot

`/factory autopilot` sets a project up so that `python3 factory/autopilot.py` can run it with nobody at the keyboard. This command is the one conversation with the human; it starts nothing itself.

## Setup
1. Refuse if `delivery.mode` is `pr` (autopilot merges locally only) or `factory/autopilot.py` is missing (`/software-factory:init` adds it).
2. **One grill**: invoke Skill `software-factory:grill` seeded with the human's description (write it verbatim to `docs/vision-input.md` if there is no plan yet), log `docs/grill-log.md`, intent doc `docs/intent.md`. Besides what the planner needs, settle: the focus (`demo`, `mvp`, `hardened-mvp`, `production`; say what each one leaves out), the goal, the must-haves, what they do not care about, what must always reach them, and the total budget in USD. Never propose a budget as settled: the human names the number.
3. Write `docs/mandate.md` from the template `<plugin>/templates/mandate.md`, in the human's words, with exactly one `Budget (USD): <number>` line. Show it and change it until they say yes. If the `## Software factory` section of `CLAUDE.md` does not mention `docs/mandate.md`, add there: `When docs/mandate.md exists, read it too: the human's goal, must-haves and what they do not care about. Only the human changes it.`
4. Set `focus` and `autopilot.enabled` (true) in `factory/config.json`, changing no other key.
5. No plan and an empty backlog: `factoryctl set 'plan={"mode":"product","feature":null,"pass":1,"status":"running"}'`. The planner's first pass then reads `docs/intent.md`; there is no second grill.
6. Check with `factoryctl doctor`, offer to commit `docs/ factory/ CLAUDE.md` (`factory: autopilot`), offer the merge permission of init step 6, and tell them to start it with `python3 factory/autopilot.py`. Say that it spends up to the budget, and that `[sign-off]` criteria, scope violations, blocked merges, destructive data changes, secrets, spending, releases and deploys still come to them.

## What the deputy's actions are
`actions.jsonl` records with `"by":"deputy"` are queued by `autopilot.py` and applied as `apply.md` says. A deputy's decision is never the human's: never record it as `APPROVE (human)`, under `## Human amendments` or `## Human rework`, or as a sign-off. `factoryctl` refuses what the deputy may not do; report a refusal and leave the job parked, never work around it. Never edit `docs/mandate.md`, `focus` or `autopilot` yourself outside this setup: autopilot stops when they change.
