#!/usr/bin/env python3
"""Install or check the pinned visual-technical-documentation skill.

The skill's canonical source is its own repository. This tool only reads the
pin in codex/vtd-skill.json, fetches that exact tag, verifies it resolves to
the pinned commit and VERSION, then runs the skill's own installer.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HEX40 = re.compile(r"^[0-9a-f]{40}$")


class VtdError(Exception):
    pass


def load_pin(root: Path) -> dict:
    pin = json.loads((root / "codex/vtd-skill.json").read_text())
    for field in ("repository", "tag", "revision", "version"):
        if not isinstance(pin.get(field), str) or not pin[field]:
            raise VtdError(f"pin is missing {field}")
    if pin["repository"].startswith("-") or not pin["repository"].startswith("https://"):
        raise VtdError("pin repository must be an https URL")
    if not HEX40.match(pin["revision"]):
        raise VtdError("pin revision must be a full 40-hex commit")
    if pin["tag"] != "v" + pin["version"]:
        raise VtdError("pin tag and version disagree")
    return pin


def git(args, cwd=None) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise VtdError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def run_installer(src: Path, action: str, target: str, home: Path | None) -> str:
    cmd = [sys.executable, "-I", str(src / "scripts/install.py"), "--target", target]
    if home:
        cmd += ["--home", str(home)]
    done = subprocess.run([*cmd, action], capture_output=True, text=True)
    if done.returncode:
        raise VtdError(f"installer {action} failed: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout


def fetch(pin: dict, dest: Path, repository: str) -> Path:
    src = dest / "src"
    if repository.startswith("-"):
        raise VtdError("repository must not start with a dash")
    git(["clone", "--quiet", "--depth=1", "--branch", pin["tag"], "--", repository, str(src)])
    if git(["rev-parse", "HEAD"], cwd=src) != pin["revision"]:
        raise VtdError("fetched tag does not resolve to the pinned revision")
    version_file = src / "VERSION"
    if not version_file.is_file() or version_file.read_text().strip() != pin["version"]:
        raise VtdError("fetched VERSION does not match the pin")
    return src


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["install", "check"])
    ap.add_argument("--target", choices=["claude", "codex", "both"], default="both")
    ap.add_argument("--home", type=Path)
    ap.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--repository", help="override the pinned repository URL (tests, mirrors)")
    args = ap.parse_args()
    try:
        pin = load_pin(args.repo_root)
        if args.action == "install":
            with tempfile.TemporaryDirectory(prefix="vtd-fetch-") as tmp:
                src = fetch(pin, Path(tmp), args.repository or pin["repository"])
                print(run_installer(src, "install", args.target, args.home), end="")
            return 0
        # check: no network; compare installed version with the pin via the installed manifest.
        home = args.home or Path.home()
        hosts = {"claude": home / ".claude/skills", "codex": home / ".agents/skills"}
        drift = 0
        for host, base in hosts.items():
            if args.target not in (host, "both"):
                continue
            marker = base / "visual-technical-documentation" / ".vtd-install.json"
            try:
                version = json.loads(marker.read_text()).get("version")
            except (OSError, ValueError):
                version = None
            ok = version == pin["version"]
            drift += not ok
            print(f"{'IDENTICAL' if ok else 'DIFFERS'} {host} installed={version} pinned={pin['version']}")
        return 1 if drift else 0
    except VtdError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
