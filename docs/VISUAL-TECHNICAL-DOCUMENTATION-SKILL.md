# visual-technical-documentation skill (pinned install)

The skill is developed and released in its own repository,
`Chisanan232/visual-technical-documentation` (private, MIT; no public publication
without founder approval). This repository holds only the pin and the install tool;
the skill source is never copied here.

| Item | Value |
|---|---|
| Pin | `codex/vtd-skill.json` (repository, tag, full commit, version) |
| Install | `scripts/profile-install.sh --vtd install [--target claude\|codex\|both] [--home DIR]` |
| Check (offline) | `scripts/profile-install.sh --vtd check` exits 1 on drift |
| Hosts | Claude Code `~/.claude/skills/`, Codex `~/.agents/skills/` |

`install` clones the pinned tag and verifies it by full commit before anything runs; it refuses to continue unless it resolves to the pinned
commit and `VERSION`, then runs the skill's own installer (ownership marker, atomic
upgrade, `rollback`). It needs read access to the private repository through the
machine's normal git credentials (for example `gh auth setup-git`).

Upgrade: release a new tag in the skill repository, then update the pin in a reviewed PR.
Rollback: run the skill installer's `rollback`, or restore the previous pin and re-run `install`.
Another machine (for example the Intel Mac) installs by pulling this repository and running
the same command; a founder-approved step is needed before the first install there.
