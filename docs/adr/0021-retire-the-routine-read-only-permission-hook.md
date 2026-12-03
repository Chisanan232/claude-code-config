# ADR-0021: Permanently Retire the Routine Read-only Permission Hook

## Status

Accepted (founder decision, 2026-12-03; HORO-2679 comment 31514, HORO-2886). RETIRED / DO_NOT_ADOPT.

## Context

SPE-119 introduced `routine-readonly-hook.py`, a custom PreToolUse hook (merged through PR #342), to let provably read-only commands run without a
prompt and to answer `ask` for credential reads, process kills, recursive deletes, worktree changes and `gh pr merge`. The aim was fewer routine
prompts without weakening the dangerous cases. PR #345 later remediated a set of false positives found in real use.

Runtime evidence on 2026-12-03 (ask-observe prompts joined to the hook's own decision log by session and time) attributed 275 of 294 permission
prompts since 2026-12-02T16:00Z (94%) to the hook's `ask`: dangerous-keyword 134, credential-path 75, `gh pr merge` 35, `rm -rf` 12, `pkill` 8,
other 11. This is attribution, not a claim that every one was a false positive: the `gh pr merge` asks, for example, enforced a deliberate gate.
Every ask also printed the same credential-store text whatever the reason. A keyword scan over command text cannot tell a quoted word or a python
heredoc body from an executed operation, so each fix (PR #345, then a further exception-based redesign that was never merged) added rules while the
interruptions continued. Unit tests and headless probes passed throughout; the interactive Remote Control experience stayed unacceptable.

The founder accepted the operational risk of autonomous local engineering (scripts, heredocs, compound commands, `rm`, `kill`, cleanup) in the
personal development environment and chose autonomy over pre-execution custom prompts.

## Decision

Permanently retire the hook. Remove its registrations from the personal Claude Code settings, delete its implementation, its installer
(`scripts/readonly-hook-install.py`), the personal-autonomy rollout script that installed it, their tests and its documentation from this repository,
and drop the hook-count condition from `sync-check.sh` and `permission-rollout.py`. Git history and earlier evidence are preserved.
Unchanged: native and managed permission controls, `permissions.ask` and `permissions.deny` rules, python-exec-policy, the ask-observe observer,
resource admission, independent review, the owner-merge runner and gate, and release and publication authorization.

No further repair, redesign, benchmark or replacement is justified, and none is authorized.

## Lessons

- Do not duplicate native permission controls without demonstrated incremental value.
- Do not add broad keyword-based or path-based custom permission classifiers that interrupt authorized engineering work.
- Passing unit tests and headless probes does not establish an acceptable interactive user experience.
- Shared development-environment changes must demonstrate actual benefit before broad rollout.
- Prefer autonomy, maintainability, simplicity and evidence-driven decisions; abandon an unsuccessful design instead of accumulating exceptions.
- Do not reintroduce this component or an equivalent architecture without a new explicit founder decision.

## Consequences

Dangerous local operations are no longer pre-screened by a custom hook; native permission rules and ask rules remain. Recovery relies on commits,
backups and operation logs, which do not cover uncommitted files, local databases, credentials or running processes. Agents keep exercising
engineering judgment about targets and other sessions' resources.
