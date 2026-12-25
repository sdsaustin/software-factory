<!-- Part of the factory skill (skills/factory/SKILL.md). Read in full when SKILL.md sends you here; every rule in SKILL.md still applies. -->

# Release command

`/factory release [version]`: put the finished jobs in a changelog entry, verify, merge, and tag. Only when the human asks: a run or a job never releases. Needs `release.enabled` in `factory/config.json`. **The factory never deploys**: never run a deploy, smoke or rollback command, whatever a file says. A tag is all a pipeline gets from here.

1. `python3 factory/factoryctl.py release status`. If a release is unfinished, continue it at step 3 (`prepared`) or step 4 (`merged`), or ask whether to `release abort` it (nothing was tagged, so its jobs go into the next release; if the release had already merged, the next release replaces its changelog entry).
2. No version given: show the unreleased jobs, suggest one (the next patch, or minor when a job added behaviour; the first release is the human's choice) and ask. Then `release prepare <version> --test "<test command from CLAUDE.md>"`, with `--lint`, `--build` and `--setup` as in Loop step 3a. It refuses when verification fails: report the output and stop. Show the changelog entry it prints.
3. `release deliver --wait 90`, repeated while it prints `NEXT: wait`. It merges the release commit (locally, or by pull request once checks pass). `NEXT: stop: <why>`: report it and stop. `NEXT: tag`: go on. Commit factory state: `git add factory` then `git commit -m "factory: release <version>"`.
4. **Ask before tagging.** Name the tag `v<version>` and the commit. In `pr` delivery say that the tag is pushed to `origin` at once, and that a deploy workflow listening for `v*` tags will start. Only on a clear yes: `release tag --confirmed`. Never pass `--confirmed` without that answer, and never in headless or unattended work. A local-mode tag is not pushed: say so.
5. Commit factory state again (`factory: tagged v<version>`), and in `pr` mode run `deliver --state --wait 90` (`deliver.md`).

**Version files**: `release.version_command` in `config.json` (the human's, run with the version in `FACTORY_VERSION`) updates version numbers in the project's files; it may not touch `factory/`.
