#!/usr/bin/env python3
"""Owner-run rollout of the personal-machine autonomy decision (SPE-119): bypassPermissions by default, with the read-only/ask hook.

  personal-autonomy-rollout.py plan      [--live F] [--hook-src F] [--hook-dest F] [--owner-file F]
  personal-autonomy-rollout.py apply     ... --expect-live-sha S --expect-hook-sha S [--backup-dir D] [--unmerged-ok]
  personal-autonomy-rollout.py verify    ...
  personal-autonomy-rollout.py rollback  ... [--backup-dir D]

The owner decided (2026-11-29, final) to maximise unattended operation of the personal Claude Code sessions. `apply` makes exactly these changes:
  1. permissions.defaultMode in the settings file becomes "bypassPermissions" (the previous value is recorded for rollback);
  2. the SPE-119 hook (.claude/hooks/routine-readonly-hook.py) is installed and wired as three PreToolUse groups. In bypassPermissions the hook
     still answers ASK (credential reads, process kills, recursive or forced deletes, force pushes, hard resets, ref deletes, gh pr merge,
     force/overwrite worktree variants); measured on Claude Code 2.1.328: explicit ask rules AND hook asks still stop the command, while an
     operation with no ask rule runs unprompted (git worktree add, rm -rf without the hook);
  3. an owner file (default ~/.config/coding-agent-environment/local/personal-autonomy.json) records the decision so sync-check.sh and
     permission-rollout.py treat the mode as intended instead of drift.
Nothing else changes: no allow/ask/deny rule, no existing hook, no env, no managed or organization setting. New sessions pick the mode up
from settings (a launcher that passes --permission-mode explicitly, such as the AI Manager console, keeps its own mode). A running session
reloads settings from the file watcher; whether a running session also switches its already-active mode is not documented, so sessions
that must change mode need a restart at a safe checkpoint.

`apply` refuses unless the live file and the hook file still hash to the pinned values, the hook is merged to origin/main (or --unmerged-ok on
a copy), and keeps a backup of the settings and a receipt. `rollback` restores defaultMode and removes the groups, the hook file (when apply
created it) and the owner file, keeping every unrelated later edit.
"""
import argparse
import json
import os
import sys
import time
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = spec_from_file_location("readonly_hook_install", ROOT / "scripts/readonly-hook-install.py")
inst = module_from_spec(_spec)
_spec.loader.exec_module(inst)
hr, rollout = inst.hr, inst.rollout

HOME = inst.HOME
OWNER_FILE = HOME / ".config/coding-agent-environment/local/personal-autonomy.json"
MODE = "bypassPermissions"
DECISION = {"schema": 1, "defaultMode": MODE, "decided": "2026-11-29", "scope": "personal Claude Code development sessions on this Mac",
            "hook": "routine-readonly-hook", "note": "owner decision, final; ask rules and hook asks still stop dangerous commands (measured)"}


def desired(live, command):
    new = inst.with_groups(live, command) if inst.state(live, command) == "absent" else json.loads(json.dumps(live))
    new.setdefault("permissions", {})["defaultMode"] = MODE
    return new


def active_receipt(backups):
    """The newest receipt that has not been rolled back (rollback renames its receipt), else None."""
    found = sorted(Path(backups).glob("receipt.personal-autonomy.*.json"), key=lambda r: r.stat().st_mtime)
    return (found[-1], json.loads(found[-1].read_text())) if found else (None, None)


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("plan", "apply", "verify", "rollback"))
    ap.add_argument("--live", default=str(inst.LIVE))
    ap.add_argument("--hook-src", default=str(inst.HOOK_SRC))
    ap.add_argument("--hook-dest", default=str(inst.HOOK_DEST))
    ap.add_argument("--owner-file", default=str(OWNER_FILE))
    ap.add_argument("--backup-dir", default=str(inst.BACKUPS))
    ap.add_argument("--expect-live-sha")
    ap.add_argument("--expect-hook-sha")
    ap.add_argument("--unmerged-ok", action="store_true")
    ap.add_argument("--allow-reformat", action="store_true")
    return ap


def plan(args):
    raw_bytes, raw, live = hr.load_settings(args.live)
    command = inst.command_for(args.hook_dest)
    hook_bytes = Path(args.hook_src).read_bytes()
    new = desired(live, command)
    print(json.dumps({"live_sha": hr.sha_bytes(raw_bytes), "hook_sha": hr.sha_bytes(hook_bytes), "defaultMode_before": (live.get("permissions") or {}).get("defaultMode"),
                      "defaultMode_after": MODE, "hook_state": inst.state(live, command), "owner_file": args.owner_file,
                      "result_sha": hr.sha_bytes(hr.serialise(new, raw).encode()), "unrelated_keys_untouched": sorted(k for k in live if k != "hooks"),
                      "merged_to_origin_main": rollout.baseline_not_merged(Path(args.hook_src)) is None}, indent=2))
    return 0


def apply(args):
    live_p, src, dest, owner = Path(args.live), Path(args.hook_src), Path(args.hook_dest), Path(args.owner_file)
    message = hr.redirected(live_p, dest, owner)
    if message:
        print(message)
        return 4
    raw_bytes, raw, live = hr.load_settings(live_p)
    command = inst.command_for(dest)
    st = inst.state(live, command)
    if st == "conflict":
        print("REFUSING: the settings already hold a different %s entry" % inst.HOOK_NAME)
        return 2
    hook_bytes = src.read_bytes()
    hook_sha, live_sha = hr.sha_bytes(hook_bytes), hr.sha_bytes(raw_bytes)
    if (live.get("permissions") or {}).get("defaultMode") == MODE and st == "installed" and dest.exists() and rollout.sha(dest) == hook_sha and owner.exists() and json.loads(owner.read_text()) == DECISION:
        print("already deployed; nothing changed")
        return 0
    if not args.unmerged_ok:
        why = rollout.baseline_not_merged(src)
        if why:
            print("REFUSING: %s. Deploy only a merged hook file (or --unmerged-ok on a copy)." % why)
            return 7
    if args.expect_hook_sha != hook_sha or args.expect_live_sha != live_sha:
        print("REFUSING: --expect-live-sha / --expect-hook-sha do not match the files now on disk (live %s, hook %s); re-run plan and review" % (live_sha, hook_sha))
        return 3
    if hr.serialise(live, raw) != raw and not args.allow_reformat:
        print("REFUSING: re-serialising the settings would change unrelated formatting; pass --allow-reformat")
        return 8
    new_text = hr.serialise(desired(live, command), raw)
    backups = Path(args.backup_dir)
    backups.mkdir(parents=True, exist_ok=True)
    lock = hr.take_lock(backups)
    if lock is None:
        print("REFUSING: another apply holds the lock in %s" % backups)
        return 11
    try:
        stamp = time.time_ns()
        backup = backups / ("settings.personal-autonomy.%d.json" % stamp)
        rollout.write_new(backup, raw_bytes, 0o600)
        prior_path, prior = active_receipt(backups)
        carry = prior if prior and (live.get("permissions") or {}).get("defaultMode") == MODE else None  # a re-apply keeps the ORIGINAL before-state
        hook_backup = None
        if dest.exists():
            hook_backup = backups / ("%s.%d" % (inst.HOOK_NAME, stamp))
            rollout.write_new(hook_backup, dest.read_bytes(), 0o600)
        owner_backup = None
        if owner.exists():
            owner_backup = backups / ("owner.%d" % stamp)
            rollout.write_new(owner_backup, owner.read_bytes(), 0o600)
        receipt_body = {"settings_backup": str(backup), "hook_backup": str(hook_backup) if hook_backup else None, "hook_created": hook_backup is None, "hook_sha": hook_sha,
                        "live_sha_before": live_sha, "defaultMode_before": (live.get("permissions") or {}).get("defaultMode"), "had_groups_before": st == "installed",
                        "owner_file_created": not owner.exists(), "owner_backup": str(owner_backup) if owner_backup else None,
                        "result_sha": hr.sha_bytes(new_text.encode())}
        if carry:
            for k in ("defaultMode_before", "had_groups_before", "owner_file_created", "owner_backup", "hook_created", "hook_backup", "settings_backup"):
                receipt_body[k] = carry.get(k)
        receipt = backups / ("receipt.personal-autonomy.%d.json" % stamp)
        rollout.write_new(receipt, json.dumps(receipt_body, indent=2).encode(), 0o600)  # before any live change: a later failure is still rollback-able
        hr.install_bytes(dest, hook_bytes, 0o755)  # the hook file first: a group must never point at a missing file
        try:
            hr.replace_if_unchanged(live_p, new_text.encode(), raw_bytes)
        except hr.SettingsChanged:
            print("REFUSING: the live file changed immediately before the replace; hook file installed, settings untouched; re-run plan")
            return 5
        owner.parent.mkdir(parents=True, exist_ok=True)
        hr.install_bytes(owner, (json.dumps(DECISION, indent=2) + "\n").encode(), 0o600)
        print("APPLIED personal-autonomy; receipt %s; result_sha %s" % (receipt, hr.sha_bytes(live_p.read_bytes())))
        return 0
    finally:
        os.close(lock)


def verify(args):
    raw_bytes, raw, live = hr.load_settings(args.live)
    command, dest = inst.command_for(args.hook_dest), Path(args.hook_dest)
    problems = []
    if (live.get("permissions") or {}).get("defaultMode") != MODE:
        problems.append("permissions.defaultMode is %r" % (live.get("permissions") or {}).get("defaultMode"))
    if inst.state(live, command) != "installed":
        problems.append("hook groups: %s" % inst.state(live, command))
    if not dest.exists() or rollout.sha(dest) != hr.sha_bytes(Path(args.hook_src).read_bytes()):
        problems.append("hook file missing or different from %s" % args.hook_src)
    if not Path(args.owner_file).exists():
        problems.append("owner file missing")
    print("VERIFIED personal-autonomy (bypassPermissions + 3 hook groups + owner file)" if not problems else "PROBLEMS: " + "; ".join(problems))
    return 1 if problems else 0


def rollback(args):
    backups = Path(args.backup_dir)
    receipt_path, receipt = active_receipt(backups)
    if receipt is None:
        print("REFUSING: no receipt in %s" % backups)
        return 2
    live_p, dest, owner = Path(args.live), Path(args.hook_dest), Path(args.owner_file)
    raw_bytes, raw, live = hr.load_settings(live_p)
    command = inst.command_for(dest)
    if inst.state(live, command) == "conflict":
        print("REFUSING: the settings hold a %s entry that is not exactly what apply wrote; fix it by hand, nothing was changed" % inst.HOOK_NAME)
        return 2
    new = json.loads(json.dumps(live))
    if not receipt.get("had_groups_before") and inst.state(live, command) == "installed":
        new = inst.without_groups(new, command)
    perms = new.setdefault("permissions", {})
    if perms.get("defaultMode") == MODE:  # a mode the owner changed since apply is left alone
        before = receipt.get("defaultMode_before")
        if before is None:
            perms.pop("defaultMode", None)
        else:
            perms["defaultMode"] = before
    else:
        print("defaultMode is %r now (not the one apply set); left as it is" % perms.get("defaultMode"))
    if new != live:
        hr.replace_if_unchanged(live_p, hr.serialise(new, raw).encode(), raw_bytes)
        print("restored defaultMode and removed the hook groups; every other setting kept as it is now")
    if receipt.get("hook_backup"):
        hr.install_bytes(dest, Path(receipt["hook_backup"]).read_bytes(), 0o755)
    elif receipt.get("hook_created") and dest.exists() and rollout.sha(dest) == receipt["hook_sha"]:
        dest.unlink()
        print("removed %s" % dest)
    if receipt.get("owner_backup"):
        hr.install_bytes(owner, Path(receipt["owner_backup"]).read_bytes(), 0o600)
    elif receipt.get("owner_file_created") and owner.exists():
        owner.unlink()
        print("removed %s" % owner)
    receipt_path.rename(str(receipt_path) + ".rolledback")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return {"plan": plan, "apply": apply, "verify": verify, "rollback": rollback}[args.mode](args)
    except hr.SettingsError as exc:
        print("REFUSING: %s" % exc)
        return 10


if __name__ == "__main__":
    sys.exit(main())
