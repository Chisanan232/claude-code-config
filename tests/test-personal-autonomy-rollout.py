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
