#!/usr/bin/env python3
"""Exercise the pinned visual-technical-documentation install and check offline."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
TOOL = SOURCE / "scripts/vtd-skill.py"
STUB = '''import argparse, json, pathlib
p = argparse.ArgumentParser(); p.add_argument("--target"); p.add_argument("--home"); p.add_argument("action")
a = p.parse_args()
for base in (".claude/skills", ".agents/skills"):
    d = pathlib.Path(a.home) / base / "visual-technical-documentation"; d.mkdir(parents=True)
    (d / ".vtd-install.json").write_text(json.dumps({"version": "0.1.0"}))
print("installed")
'''


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True, capture_output=True)


class VtdSkill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.upstream = root / "upstream"
        (self.upstream / "scripts").mkdir(parents=True)
        (self.upstream / "scripts/install.py").write_text(STUB)
        (self.upstream / "VERSION").write_text("0.1.0\n")
        git("init", "-q", cwd=self.upstream)
        git("add", ".", cwd=self.upstream)
        git("commit", "-qm", "init", cwd=self.upstream)
        git("tag", "v0.1.0", cwd=self.upstream)
        rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.upstream, capture_output=True, text=True).stdout.strip()
        self.repo = root / "repo"
        (self.repo / "codex").mkdir(parents=True)
        self.write_pin(rev)
        self.home = root / "home"
        self.home.mkdir()

    def write_pin(self, rev):
        (self.repo / "codex/vtd-skill.json").write_text(json.dumps(
            {"repository": "https://example.invalid/x.git", "tag": "v0.1.0", "revision": rev, "version": "0.1.0"}))

    def run_tool(self, action):
        return subprocess.run([sys.executable, str(TOOL), action, "--repo-root", str(self.repo), "--home", str(self.home),
                               "--repository", str(self.upstream)], capture_output=True, text=True)

    def test_install_then_check_identical(self):
        self.assertEqual(self.run_tool("check").returncode, 1)
        done = self.run_tool("install")
        self.assertEqual(done.returncode, 0, done.stderr)
        checked = self.run_tool("check")
        self.assertEqual(checked.returncode, 0, checked.stdout)
        self.assertIn("IDENTICAL claude", checked.stdout)

    def test_revision_mismatch_refuses_install(self):
        self.write_pin("0" * 40)
        done = self.run_tool("install")
        self.assertEqual(done.returncode, 2)
        self.assertIn("pinned revision", done.stderr)
        self.assertFalse((self.home / ".claude").exists())

    def test_rejects_dash_repository(self):
        done = subprocess.run([sys.executable, str(TOOL), "install", "--repo-root", str(self.repo), "--home", str(self.home),
                               "--repository=--upload-pack=x"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("dash", done.stderr)

    def test_rejects_short_revision(self):
        self.write_pin("abc123")
        self.assertEqual(self.run_tool("check").returncode, 2)


if __name__ == "__main__":
    unittest.main()
