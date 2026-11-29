#!/usr/bin/env python3
"""scripts/personal-autonomy-rollout.py on a copy: plan, pinned apply, verify, idempotence, rollback, drift refusal."""
import hashlib
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("par", ROOT / "scripts/personal-autonomy-rollout.py")
par = importlib.util.module_from_spec(spec)
spec.loader.exec_module(par)
HOOK = ROOT / ".claude/hooks/routine-readonly-hook.py"
SETTINGS = {"permissions": {"allow": ["A"], "ask": ["B"], "deny": [], "defaultMode": "auto"}, "env": {"K": "V"}, "model": "m",
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook claude"}]}]}}


def sha(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


class OwnerFileTrust(unittest.TestCase):
    """permission-rollout.personal_autonomy_mode: a regular user-owned file that is not group/world writable, hook wired three times, env var only disables."""

    def setUp(self):
        import os
        spec2 = importlib.util.spec_from_file_location("pr2", ROOT / "scripts/permission-rollout.py")
        self.pr = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(self.pr)
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.old = {k: os.environ.get(k) for k in ("HOME", "CODING_AGENT_PERSONAL_AUTONOMY_FILE")}
        os.environ["HOME"] = str(self.home)
        os.environ.pop("CODING_AGENT_PERSONAL_AUTONOMY_FILE", None)
        self.f = self.home / ".config/coding-agent-environment/local/personal-autonomy.json"
        self.f.parent.mkdir(parents=True)
        self.f.write_text(json.dumps({"defaultMode": "bypassPermissions"}))
        self.f.chmod(0o600)
        g = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/routine-readonly-hook.py"}]}
        self.live = {"hooks": {"PreToolUse": [g, g, g]}}

    def tearDown(self):
        import os
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_trusted(self):
        self.assertEqual(self.pr.personal_autonomy_mode(self.live), "bypassPermissions")

    def test_untrusted_variants(self):
        import os
        self.f.chmod(0o664)
        self.assertIsNone(self.pr.personal_autonomy_mode(self.live))
        self.f.chmod(0o600)
        self.assertIsNone(self.pr.personal_autonomy_mode({"hooks": {"PreToolUse": []}}))
        two = {"hooks": {"PreToolUse": self.live["hooks"]["PreToolUse"][:2]}}
        self.assertIsNone(self.pr.personal_autonomy_mode(two))
        target = self.home / "real.json"
        target.write_text(self.f.read_text())
        self.f.unlink()
        self.f.symlink_to(target)
        self.assertIsNone(self.pr.personal_autonomy_mode(self.live))
        self.f.unlink()
        self.f.write_text(json.dumps({"defaultMode": "bypassPermissions"}))
        self.f.chmod(0o600)
        os.environ["CODING_AGENT_PERSONAL_AUTONOMY_FILE"] = str(self.f)  # the variable can only switch it off
        self.assertIsNone(self.pr.personal_autonomy_mode(self.live))


class Rollout(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.live = self.t / "settings.json"
        self.live.write_text(json.dumps(SETTINGS, indent=2) + "\n")
        self.base = ["--live", str(self.live), "--hook-src", str(HOOK), "--hook-dest", str(self.t / "hooks" / HOOK.name),
                     "--owner-file", str(self.t / "owner" / "p.json"), "--backup-dir", str(self.t / "bk"), "--unmerged-ok"]

    def pins(self):
        return ["--expect-live-sha", sha(self.live), "--expect-hook-sha", sha(HOOK)]

    def test_full_cycle(self):
        before = json.loads(self.live.read_text())
        self.assertEqual(par.main(["apply", *self.base, "--expect-live-sha", "0" * 64, "--expect-hook-sha", sha(HOOK)]), 3)
        self.assertEqual(json.loads(self.live.read_text()), before)
        self.assertEqual(par.main(["plan", *self.base]), 0)
        self.assertEqual(par.main(["apply", *self.base, *self.pins()]), 0)
        new = json.loads(self.live.read_text())
        self.assertEqual(new["permissions"]["defaultMode"], "bypassPermissions")
        self.assertEqual(new["permissions"]["ask"], ["B"])  # no rule removed
        self.assertEqual(new["permissions"]["allow"], ["A"])
        self.assertEqual((new["env"], new["model"]), (before["env"], before["model"]))
        self.assertEqual(len(new["hooks"]["PreToolUse"]), 4)
        self.assertEqual(new["hooks"]["PreToolUse"][0], before["hooks"]["PreToolUse"][0])
        self.assertEqual(par.main(["verify", *self.base]), 0)
        self.assertEqual(par.main(["apply", *self.base, *self.pins()]), 0)  # idempotent
        self.assertEqual(len(json.loads(self.live.read_text())["hooks"]["PreToolUse"]), 4)
        later = json.loads(self.live.read_text())
        later["model"] = "changed-later"
        self.live.write_text(json.dumps(later, indent=2) + "\n")
        self.assertEqual(par.main(["rollback", *self.base]), 0)
        back = json.loads(self.live.read_text())
        self.assertEqual(back["permissions"]["defaultMode"], "auto")
        self.assertEqual(back["model"], "changed-later")  # unrelated later edit kept
        self.assertEqual(len(back["hooks"]["PreToolUse"]), 1)
        self.assertFalse((self.t / "hooks" / HOOK.name).exists() or (self.t / "owner" / "p.json").exists())
        self.assertEqual(par.main(["verify", *self.base]), 1)

    def test_reapply_keeps_the_original_before_state_for_rollback(self):
        self.assertEqual(par.main(["apply", *self.base, *self.pins()]), 0)
        hook = self.t / "hooks" / HOOK.name
        hook.write_text("# old\n")  # forces a second, non-idempotent apply
        self.assertEqual(par.main(["apply", *self.base, "--expect-live-sha", sha(self.live), "--expect-hook-sha", sha(HOOK)]), 0)
        self.assertEqual(par.main(["rollback", *self.base]), 0)
        back = json.loads(self.live.read_text())
        self.assertEqual(back["permissions"]["defaultMode"], "auto")
        self.assertEqual(len(back["hooks"]["PreToolUse"]), 1)
        self.assertFalse((self.t / "owner" / "p.json").exists())

    def test_rollback_leaves_a_mode_the_owner_changed_and_restores_a_prior_owner_file(self):
        owner = self.t / "owner" / "p.json"
        owner.parent.mkdir()
        owner.write_text('{"mine": 1}\n')
        self.assertEqual(par.main(["apply", *self.base, *self.pins()]), 0)
        later = json.loads(self.live.read_text())
        later["permissions"]["defaultMode"] = "plan"
        self.live.write_text(json.dumps(later, indent=2) + "\n")
        self.assertEqual(par.main(["rollback", *self.base]), 0)
        self.assertEqual(json.loads(self.live.read_text())["permissions"]["defaultMode"], "plan")
        self.assertEqual(owner.read_text(), '{"mine": 1}\n')

    def test_a_receipt_exists_before_the_live_change(self):
        owner_dir = self.t / "owner"
        owner_dir.write_text("not a directory")  # makes the owner-file write fail after the settings replace
        with self.assertRaises(Exception):
            par.main(["apply", *self.base, *self.pins()])
        self.assertTrue(list((self.t / "bk").glob("receipt.personal-autonomy.*.json")))
        self.assertEqual(par.main(["rollback", *self.base]), 0)
        self.assertEqual(json.loads(self.live.read_text())["permissions"]["defaultMode"], "auto")

    def test_live_change_since_plan_is_refused(self):
        pins = self.pins()
        changed = json.loads(self.live.read_text())
        changed["model"] = "x"
        self.live.write_text(json.dumps(changed, indent=2) + "\n")
        self.assertEqual(par.main(["apply", *self.base, *pins]), 3)
        self.assertEqual(json.loads(self.live.read_text())["permissions"]["defaultMode"], "auto")
        self.assertFalse((self.t / "hooks" / HOOK.name).exists())


if __name__ == "__main__":
    unittest.main()
