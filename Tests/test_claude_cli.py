"""Regression checks for the CLI display parser; no account or network needed."""
import importlib.util
from pathlib import Path
import unittest
import tempfile
import time
import os
import json
import subprocess

spec = importlib.util.spec_from_file_location('collector', Path(__file__).resolve().parents[1] / 'Scripts/claude-usage.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)

DISPLAY = '''Session
Total cost: $0.0000
Current session
0% 0% used
Resets 1am (America/Chicago)
Current week (all models)
15% 15% used
Resets Sep 29 at 1:59am (America/Chicago)
Usage credits
Usage credits are off
Esc to cancel'''

class Checks(unittest.TestCase):
    def test_pty_refresh_and_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'fake-claude'
            executable.write_text('#!/usr/bin/python3\nimport sys,time\nprint("\\n$",flush=True)\nassert input().strip()=="/usage"\nprint("Refreshing…",flush=True)\ntime.sleep(.2)\nprint("\\x1b[2J\\x1b[H"+' + repr(DISPLAY.replace('Esc to cancel', '')) + ',flush=True)\ntime.sleep(20)\n')
            executable.chmod(0o700)
            result = c.fetch(Path(directory), str(executable), timeout=4)
            self.assertEqual(result['sevenDay']['utilization'], 15)
            executable.write_text('#!/usr/bin/python3\nimport time\ntime.sleep(20)\n')
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                c.fetch(Path(directory), str(executable), timeout=.3)
            self.assertLess(time.monotonic() - start, 5)

    def test_progress_and_idle_session(self):
        display = """Current session
0% used
Resets 1am (America/Chicago) · 8m of 5h
Current week (all models)
15% used
Resets Sep 29 at 1:59am (America/Chicago) · day 6 of 7
Esc to close"""
        expected = c.parse_screen(DISPLAY, 1790211600)
        self.assertEqual(c.parse_screen(display, 1790211600), expected)
        idle = display.replace('Resets 1am (America/Chicago) · 8m of 5h\n', '')
        expected['fiveHour']['resetsAt'] = None
        self.assertEqual(c.parse_screen(idle, 1790211600), expected)
        with self.assertRaises(ValueError):
            c.parse_screen(idle.replace('0% used', '1% used'), 1790211600)

    def test_subscription_plan_from_cli_status(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'fake-claude'
            for status, expected in [
                ({'loggedIn': True, 'subscriptionType': 'team', 'email': 'not-for-snapshot'}, 'team'),
                ({'loggedIn': True, 'subscriptionType': 'pro'}, 'pro'),
                ({'loggedIn': True, 'subscriptionType': 'max'}, 'max'),
                ({'loggedIn': True, 'subscriptionType': 'enterprise'}, 'enterprise'),
                ({'loggedIn': False, 'subscriptionType': 'pro'}, None),
                ({'loggedIn': True, 'subscriptionType': 'unknown'}, None),
                ({'loggedIn': True, 'subscriptionType': {'name': 'pro'}}, None),
                ({}, None),
            ]:
                executable.write_text('#!/usr/bin/python3\nimport sys\nassert sys.argv[1:]==["auth","status","--json"]\nprint(' + repr(json.dumps(status)) + ')\n')
                executable.chmod(0o700)
                self.assertEqual(c.subscription_plan(str(executable)), expected)
            executable.write_text('#!/bin/sh\nprintf "invalid json"\n')
            self.assertIsNone(c.subscription_plan(str(executable)))
            executable.write_text('#!/bin/sh\nexit 1\n')
            self.assertIsNone(c.subscription_plan(str(executable)))

    def test_collector_saves_plan_without_account_details(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            executable = home / '.local/bin/claude'
            executable.parent.mkdir(parents=True)
            executable.write_text(
                '#!/usr/bin/python3\nimport sys,time,json\n'
                'if sys.argv[1:]==["auth","status","--json"]:\n'
                ' print(json.dumps({"loggedIn":True,"subscriptionType":"team","email":"private@example.invalid"}));sys.exit()\n'
                'print("\\n$",flush=True)\nassert input().strip()=="/usage"\n'
                'print("Refreshing…",flush=True)\ntime.sleep(.2)\n'
                'print("\\x1b[2J\\x1b[H"+' + repr(DISPLAY) + ',flush=True)\ntime.sleep(20)\n')
            executable.chmod(0o700)
            destination = home / 'snapshot.json'
            result = subprocess.run(['/usr/bin/python3', str(Path(c.__file__)), str(destination), 'refresh'],
                                    env={**os.environ, 'HOME': str(home)}, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            saved = json.loads(destination.read_text())
            self.assertEqual(saved['plan'], 'team')
            self.assertIn('fiveHour', saved)
            self.assertIn('sevenDay', saved)
            self.assertNotIn('private@example.invalid', destination.read_text())
            self.assertNotIn('email', saved)

    def test_windows(self):
        result = c.parse_screen(DISPLAY, 1790211600)
        self.assertEqual(result['sevenDay']['utilization'], 15)
        self.assertEqual(result['fiveHour']['utilization'], 0)
        self.assertGreater(result['fiveHour']['resetsAt'], result['updatedAt'])
        self.assertEqual(set(result), {'updatedAt', 'fiveHour', 'sevenDay'})

    def test_reject_incomplete(self):
        for value in [DISPLAY + '\nRefreshing…', DISPLAY.replace('15% used','115% used'), DISPLAY.replace('Current session', 'Other'), DISPLAY.replace('1am', 'garbage')]:
            with self.assertRaises(ValueError): c.parse_screen(value, 1790211600)

    def test_terminal_redraw_and_split_sequences(self):
        screen = c.Screen()
        for part in ['Current week\r\n14% used\r\nRefreshing…', '\x1b[', '2K\rUsage credits', '\x1b[1A\r\x1b[2K15% used']:
            screen.feed(part)
        self.assertIn('15% used', screen.text())
        self.assertNotIn('14% used', screen.text())
        self.assertNotIn('Refreshing', screen.text())

    def test_control_sequences_not_saved(self):
        screen = c.Screen()
        for part in ['\x1b]0;private ', 'title\x07', '\x1b[31mhello\x1b[0m']:
            screen.feed(part)
        self.assertEqual(screen.text(), 'hello')

if __name__ == '__main__': unittest.main()
