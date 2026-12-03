#!/usr/bin/env python3
"""The observer records prompts and results, never decides, and never claims consent."""
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('ask_observe', ROOT / 'scripts/ask-observe.py')
ao = module_from_spec(spec)
spec.loader.exec_module(ao)

CMD = {'command': 'git -C /scratch worktree prune --dry-run --expire=1111.seconds.ago'}
OTHER = {'command': 'git -C /scratch worktree prune --dry-run --expire=2222.seconds.ago'}


class Observe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['ASK_OBSERVE_DIR'] = os.path.join(self.tmp.name, 'o')

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, event, tool_input=CMD, session='s1', **extra):
        payload = {'hook_event_name': event, 'session_id': session, 'tool_name': 'Bash', 'tool_input': tool_input, **extra}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ao.main(['hook'], stdin=io.StringIO(json.dumps(payload)))
        return code, out.getvalue()

    def rows(self):
        return ao.read(ao.observe_dir())

    def test_command_key_ignores_description_and_hides_command(self):
        a = ao.sanitize({"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": CMD["command"], "description": "one"}}, "t")
        b = ao.sanitize({"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": CMD["command"], "description": "two"}}, "t")
        c = ao.sanitize({"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": CMD["command"] + " x"}}, "t")
        self.assertEqual(a["command_key"], b["command_key"])
        self.assertNotEqual(a["key"], b["key"])  # full-input key still differs
        self.assertNotEqual(a["command_key"], c["command_key"])
        self.assertNotIn(CMD["command"], json.dumps({k: v for k, v in a.items() if k != "preview"}))
        self.assertRegex(a["command_key"], r"^[0-9a-f]{16}$")
        lone = ao.sanitize({"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "echo \ud800"}}, "t")
        self.assertRegex(lone["command_key"], r"^[0-9a-f]{16}$")  # a lone surrogate must not drop the event
        self.assertNotIn("command_key", ao.sanitize({"hook_event_name": "PermissionRequest", "tool_name": "Read", "tool_input": {"file_path": "/x"}}, "t"))

    def test_hook_prints_nothing_and_exits_zero_so_it_cannot_decide(self):
        for event in ('PermissionRequest', 'PostToolUse', 'PostToolUseFailure'):
            self.assertEqual(self.hook(event), (0, ''))

    def test_garbage_input_is_harmless(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ao.main(['hook'], stdin=io.StringIO('not json')), 0)
            self.assertEqual(ao.main(['hook'], stdin=io.StringIO('[1]')), 0)
        self.assertEqual((out.getvalue(), self.rows()), ('', []))

    def test_unrelated_events_are_not_recorded(self):
        self.hook('PreToolUse')
        self.hook('Notification', notification_type='idle_prompt')
        self.assertEqual(self.rows(), [])

    def test_permission_prompt_notification_is_recorded(self):
        self.hook('Notification', tool_input=None, notification_type='permission_prompt')
        self.assertEqual(self.rows()[0]['notification_type'], 'permission_prompt')

    def test_files_are_private_and_no_tool_use_id_is_invented(self):
        self.hook('PermissionRequest')
        path = os.path.join(ao.observe_dir(), 'events.jsonl')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertIsNone(self.rows()[0]['tool_use_id'])

    def test_no_argument_text_is_persisted_so_no_secret_shape_can_leak(self):
        # Secret-shaped values are assembled at run time so this file holds no literal that a secret scanner could mistake for a credential.
        secrets = ['postgresql://app:' + 'Hunter2' + 'pw@db/x', 'gh' + 'p_' + 'ABCDEF0123456789abcdef', 'sk-' + 'live-0123456789', 'AK' + 'IA' + '0123456789ABCDEF',
                   'Authorization: Bearer ' + 'abc123', 'GITHUB_' + 'PAT=zzz999', 'plain-' + 'password-value']
        for secret in secrets:
            self.hook('PermissionRequest', tool_input={'command': f'psql {secret}'})
            self.hook('PostToolUse', tool_input={'command': f'export X={secret}'})
            self.hook('PermissionRequest', tool_input={'file_path': f'/tmp/{secret}', 'url': f'https://u:{secret}@h/'})
        raw = Path(ao.observe_dir(), 'events.jsonl').read_text()
        for secret in secrets:
            self.assertNotIn(secret, raw)
        for row in self.rows():
            self.assertIn(row['preview'], ('other', ''))

    def test_the_preview_is_only_the_program_name(self):
        self.hook('PermissionRequest', tool_input={'command': '/usr/bin/git ' + 'x' * 5000})
        self.assertEqual(self.rows()[0]['preview'], 'git')
        self.hook('PermissionRequest', tool_input={'command': 'weird;name --x'})
        self.assertEqual(self.rows()[1]['preview'], 'other')
        self.hook('PermissionRequest', tool_input={'command': './gh' + 'p_ABCDEF0123456789 --x'})
        self.assertEqual(self.rows()[2]['preview'], 'other')  # a token-shaped first word is never stored


class Categorize(Observe):
    def cat(self, command):
        return ao.categorize(command)

    def test_operation_categories_without_arguments(self):
        cases = {
            "python3 - <<'EOF'\nprint(1)\nEOF": ("python", ["compound", "heredoc"]),
            "rtk python3 mod.py": ("python", []),
            "uv run python -c 'print(1)'": ("python", []),
            "git commit -m 'secret token sk-123'": ("git:commit", []),
            "cd /x && git status": ("git:status", ["compound"]),
            "git -C /scratch worktree prune --dry-run": ("git:worktree:prune", []),
            "rtk git worktree remove /x": ("git:worktree:remove", []),
            "rtk proxy cargo test": ("rtk:proxy", []),
            "gh pr merge 5 --repo a/b": ("gh:pr:merge", []),
            "echo hi | cat": ("echo", ["pipe"]),
            "FOO=bar ./weird-tool --x": ("other", []),
            "ls > out.txt": ("ls", ["redirect"]),
            "ls > /dev/null": ("ls", []),
        }
        for command, (cat, shape) in cases.items():
            got = self.cat(command)
            self.assertEqual((got["category"], got["shape"]), (cat, shape), command)

    def test_edge_inputs_never_raise_and_are_bounded(self):
        import time
        for bad in ("", "   ", "FOO=bar", "cd", "cd x", "cd x &&", "rtk", "uv", 5, None, ["a"]):
            self.assertIn("category", self.cat(bad))
        started = time.time()
        self.assertEqual(self.cat("A=1 " * 100000 + "git status")["category"], "other")
        self.assertLess(time.time() - started, 1.0)
        self.assertEqual(self.cat("ls &> out.txt")["shape"], ["redirect"])

    def test_secret_in_env_prefix_or_cd_path_is_not_recorded(self):
        self.hook('PermissionRequest', {'command': 'TOKEN=sk-SECRET-9 cd /Users/me/private && git push origin x'})
        blob = json.dumps(self.rows())
        self.assertNotIn('SECRET', blob)
        self.assertNotIn('/Users/me', blob)

    def test_record_carries_category_and_mode_but_no_argument_text(self):
        self.hook('PermissionRequest', {'command': "git commit -m 'token sk-SECRET-123 /Users/me/private'"}, permission_mode='auto')
        blob = json.dumps(self.rows())
        self.assertNotIn('SECRET', blob)
        self.assertNotIn('/Users/me', blob)
        row = self.rows()[0]
        self.assertEqual((row['category'], row['mode'], row['rtk']), ('git:commit', 'auto', False))

    def test_unknown_mode_is_dropped(self):
        self.hook('PermissionRequest', CMD, permission_mode='anything-free-form')
        self.assertIsNone(self.rows()[0]['mode'])

    def test_report_exposes_category(self):
        self.hook('PermissionRequest', {'command': 'rtk proxy cargo test'}, permission_mode='default')
        entry = ao.report(self.rows(), ao.now())[0]
        self.assertEqual((entry['category'], entry['mode']), ('rtk:proxy', 'default'))


class Report(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['ASK_OBSERVE_DIR'] = os.path.join(self.tmp.name, 'o')

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, event, at, tool_input=CMD, session='s1'):
        return {'at': at, 'event': event, 'session': session, 'tool': 'Bash', 'key': ao.input_key(tool_input), 'preview': tool_input['command']}

    def test_prompt_with_no_result_is_pending_denied_or_expired_and_says_how_long(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z')]
        entry = ao.report(rows, '2026-11-10T02:20:00Z')[0]
        self.assertEqual((entry['outcome'], entry['waiting_s']), ('PROMPTED_NO_RESULT', 1200))

    def test_prompt_then_result_is_executed_after_prompt(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z'), self.row('PostToolUse', '2026-11-10T02:30:00Z')]
        self.assertEqual(ao.report(rows, '2026-11-10T03:00:00Z')[0]['outcome'], 'RAN_AFTER_OPEN_PROMPT')

    def test_result_for_a_different_command_never_closes_the_prompt(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z'), self.row('PostToolUse', '2026-11-10T02:01:00Z', OTHER)]
        outcomes = [e['outcome'] for e in ao.report(rows, '2026-11-10T02:02:00Z')]
        self.assertEqual(outcomes, ['PROMPTED_NO_RESULT', 'RAN_WITHOUT_PROMPT'])

    def test_result_in_a_different_session_never_closes_the_prompt(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z'), self.row('PostToolUse', '2026-11-10T02:01:00Z', session='s2')]
        self.assertEqual(ao.report(rows, '2026-11-10T02:02:00Z')[0]['outcome'], 'PROMPTED_NO_RESULT')

    def test_one_result_closes_one_prompt_so_a_duplicate_event_cannot_close_two(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z'), self.row('PermissionRequest', '2026-11-10T02:00:05Z'),
                self.row('PostToolUse', '2026-11-10T02:01:00Z'), self.row('PostToolUse', '2026-11-10T02:01:00Z')]
        outcomes = [e['outcome'] for e in ao.report(rows, '2026-11-10T02:02:00Z')]
        self.assertEqual(outcomes, ['RAN_AFTER_OPEN_PROMPT', 'RAN_AFTER_OPEN_PROMPT'])
        self.assertEqual(len(outcomes), 2)

    def test_failure_after_prompt_and_unprompted_run_are_distinguished(self):
        rows = [self.row('PermissionRequest', '2026-11-10T02:00:00Z'), self.row('PostToolUseFailure', '2026-11-10T02:01:00Z'),
                self.row('PostToolUse', '2026-11-10T02:03:00Z', OTHER)]
        outcomes = [e['outcome'] for e in ao.report(rows, '2026-11-10T02:04:00Z')]
        self.assertEqual(outcomes, ['FAILED_AFTER_OPEN_PROMPT', 'RAN_WITHOUT_PROMPT'])


class Storage(Observe):
    def test_the_input_hash_is_keyed_per_install_and_the_key_is_private(self):
        a = ao.input_key(CMD)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(ao.observe_dir(), '.hmac-key')).st_mode), 0o600)
        self.assertEqual(a, ao.input_key(CMD))
        os.remove(os.path.join(ao.observe_dir(), '.hmac-key'))
        self.assertNotEqual(a, ao.input_key(CMD))  # a different install key gives a different hash: it cannot be precomputed

    def test_the_log_rotates_to_one_previous_generation(self):
        self.hook('PermissionRequest')
        path = os.path.join(ao.observe_dir(), 'events.jsonl')
        with open(path, 'a') as fh:
            fh.write('x' * (ao.MAX_BYTES + 1) + '\n')
        self.hook('PermissionRequest', OTHER)
        self.assertTrue(os.path.exists(path + '.1'))
        self.assertLess(os.path.getsize(path), 1000)


class KeyCreation(Observe):
    def test_concurrent_first_use_yields_one_complete_key(self):
        import threading
        keys = []
        threads = [threading.Thread(target=lambda: keys.append(ao.input_key(CMD))) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(len(Path(ao.observe_dir(), '.hmac-key').read_bytes()), 32)
        self.assertEqual([p.name for p in Path(ao.observe_dir()).iterdir() if p.name.endswith('.tmp')], [])


class NoDecisionPath(unittest.TestCase):
    def test_source_never_emits_a_permission_decision(self):
        text = (ROOT / 'scripts/ask-observe.py').read_text()
        for word in ('permissionDecision', 'hookSpecificOutput', '"behavior"', 'updatedInput'):
            self.assertNotIn(word, text.split('"""', 2)[2])


if __name__ == '__main__':
    unittest.main()
