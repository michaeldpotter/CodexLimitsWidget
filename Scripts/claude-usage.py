#!/usr/bin/python3
"""Read Claude Code's interactive /usage display; never read its credentials."""
import codecs
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from zoneinfo import ZoneInfo

EPOCH = 978307200


class Screen:
    """Small VT reader for Claude's flat --ax-screen-reader output."""
    def __init__(self):
        self.rows = [[]]
        self.row = self.col = 0
        self.pending = ''

    def feed(self, text):
        text = self.pending + text
        self.pending = ''
        i = 0
        while i < len(text):
            c = text[i]
            if c == '\x1b':
                rest = text[i:]
                if len(rest) < 2:
                    self.pending = rest
                    break
                if rest[1] == '[':
                    m = re.match(r'\x1b\[([0-?]*)([ -/]*)([@-~])', rest)
                    if not m:
                        self.pending = rest
                        break
                    args, _, op = m.groups()
                    n = int(args or '1') if (args or '1').isdigit() else 1
                    if op == 'A': self.row = max(0, self.row - n)
                    elif op == 'B': self.row += n
                    elif op == 'C': self.col += n
                    elif op == 'D': self.col = max(0, self.col - n)
                    elif op == 'G': self.col = max(0, n - 1)
                    elif op in ('H', 'f'):
                        values = (args or '1;1').split(';')
                        self.row = max(0, int(values[0] or 1) - 1)
                        self.col = max(0, int(values[1] or 1) - 1) if len(values) > 1 else 0
                    elif op == 'K':
                        self.ensure()
                        if args == '2': self.rows[self.row] = []
                        else: self.rows[self.row] = self.rows[self.row][:self.col]
                    elif op == 'J' and args == '2':
                        self.rows = [[]]
                        self.row = self.col = 0
                    i += len(m[0]); continue
                if rest[1] == ']':
                    m = re.search(r'\x07|\x1b\\', rest)
                    if not m:
                        self.pending = rest
                        break
                    i += m.end(); continue
                if rest[1] in '()':
                    if len(rest) < 3:
                        self.pending = rest
                        break
                    i += 3; continue
                i += 2; continue
            if c == '\r': self.col = 0
            elif c == '\n': self.row += 1; self.col = 0
            elif c >= ' ' and c != '\x7f':
                self.ensure()
                row = self.rows[self.row]
                while len(row) <= self.col: row.append(' ')
                row[self.col] = c
                self.col += 1
            i += 1
        if self.row > 4000 or self.col > 10000 or len(self.pending) > 65536:
            raise ValueError('Terminal output exceeded bounds')

    def ensure(self):
        while len(self.rows) <= self.row: self.rows.append([])

    def text(self):
        return '\n'.join(''.join(row).rstrip() for row in self.rows)


def reset_date(text, now):
    match = re.match(r'Resets?\s+(.+?)\s*\(([^)]+)\)', text, re.I)
    if not match: raise ValueError('Unsupported reset date')
    value, zone = match.groups()
    local = dt.datetime.fromtimestamp(now, ZoneInfo(zone.strip()))
    match = re.fullmatch(r'(?:(.+?)\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)', value.strip(), re.I)
    if not match: raise ValueError('Unsupported reset time')
    date, clock = match.groups()
    clock = clock.replace(' ', '').upper()
    for fmt in ('%I:%M%p', '%I%p', '%H:%M'):
        try: clock = dt.datetime.strptime(clock, fmt).time(); break
        except ValueError: pass
    else: raise ValueError('Unsupported reset time')

    day = local.date()
    if date:
        date = re.sub(r'(^|\s)at$', '', date, flags=re.I).strip().lower()
    if date == 'tomorrow':
        day += dt.timedelta(days=1)
    elif date and date != 'today':
        date = date.replace(',', '')
        has_year = bool(re.search(r' \d{4}$', date))
        dated = date if has_year else f'{date} {local.year}'
        for fmt in ('%b %d %Y', '%B %d %Y'):
            try: day = dt.datetime.strptime(dated, fmt).date(); break
            except ValueError: pass
        else: raise ValueError('Unsupported reset day')
        if not has_year and day < local.date(): day = day.replace(year=day.year + 1)

    result = dt.datetime.combine(day, clock, tzinfo=local.tzinfo)
    if not date and result.timestamp() <= now: result += dt.timedelta(days=1)
    if result.timestamp() <= now: raise ValueError('Expired reset')
    return result.timestamp() - EPOCH


class UsageFormatError(ValueError):
    pass


def usage_sections(text):
    """Only associate data with its own heading, never another model or credits."""
    sections = {}
    current = None
    session_ends_at_week = False
    for line in text.splitlines():
        line = ' '.join(line.split())
        if not line: continue
        heading = re.sub(r'^[^\w]+', '', line)
        if re.match(r'Current session\b', heading, re.I):
            key = 'fiveHour'
        elif re.match(r'Current week\s*\(\s*all models\s*\)', heading, re.I):
            key = 'sevenDay'
            session_ends_at_week = current is not None and current is sections.get('fiveHour')
        elif re.match(r'Resets?\b', heading, re.I):
            if current is not None: current.append(heading)
            continue
        elif heading and heading[0].isalpha():
            # An unfamiliar text heading may start a different allowance.
            current = None
            continue
        else:
            if current is not None: current.append(line)
            continue
        if key in sections: raise UsageFormatError('Duplicate usage window')
        current = sections[key] = []
    return sections, session_ends_at_week


# A progress bar may repeat the percentage before the explicitly labeled value.
USAGE_LINE = re.compile(
    r'[^\w.,+−%-]*(?:(\d+(?:\.\d+)?) *% +)?'
    r'(\d+(?:\.\d+)?) *% *used\b[^%]*', re.I)


def parse_screen(text, now):
    if 'refreshing' in text.lower(): raise ValueError('Still refreshing')
    sections, session_ends_at_week = usage_sections(text)
    result = {'updatedAt': now - EPOCH}
    for key, hours in [('fiveHour', 5), ('sevenDay', 168)]:
        lines = sections.get(key, [])
        values = []
        resets = []
        for line in lines:
            if re.match(r'Resets?\b', line, re.I):
                resets.append(line)
            elif re.search(r'% *used\b', line, re.I):
                match = USAGE_LINE.fullmatch(line)
                if not match or (match[1] and float(match[1]) != float(match[2])):
                    raise UsageFormatError('Invalid percentage')
                values.append(float(match[2]))
        if len(values) != 1 or not 0 <= values[0] <= 100:
            raise UsageFormatError('Missing or ambiguous usage percentage')
        percent = values[0]
        reset = None
        if len(resets) == 1:
            try:
                candidate = reset_date(resets[0], now)
                if candidate - result['updatedAt'] <= hours * 3600 + 60:
                    reset = candidate
            except (ValueError, KeyError, OverflowError):
                pass  # An unknown date or timezone does not invalidate utilization.
        window = {'utilization': percent, 'resetsAt': reset}
        # Only the bare zero-percent display is evidence of an idle session.
        if key == 'fiveHour' and percent == 0 and reset is None and not (session_ends_at_week and len(lines) == 1):
            window['resetUnavailable'] = True
        result[key] = window
    return result


def fetch(workdir, executable, timeout=50):
    fd, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 80, 160, 0, 0))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('ANTHROPIC_', 'CLAUDE_', 'AWS_', 'AZURE_', 'GOOGLE_'))}
    env.update(TERM='xterm-256color', LANG='en_US.UTF-8', LC_ALL='en_US.UTF-8', DISABLE_AUTOUPDATER='1')
    try:
        process = subprocess.Popen([executable, '--safe-mode', '--tools', '', '--permission-mode', 'dontAsk', '--ax-screen-reader'],
                                   cwd=workdir, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    except Exception:
        os.close(fd)
        raise
    finally:
        os.close(slave)
    pid = process.pid
    screen = Screen()
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    deadline = time.monotonic() + timeout
    sent = refreshing = trusted = False
    total = 0
    recent = ''
    last_output = time.monotonic()
    try:
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0.2)[0]:
                data = os.read(fd, 65536)
                if not data: raise ValueError('CLI exited')
                total += len(data)
                if total > 1048576: raise ValueError('Too much output')
                chunk = decoder.decode(data)
                recent = (recent + chunk)[-65536:]
                if sent and 'refreshing' in recent.lower(): refreshing = True
                screen.feed(chunk)
                last_output = time.monotonic()
                text = screen.text()
                if not trusted and 'Enter y/n:' in text and str(workdir) in text and 'Accessing workspace:' in text:
                    os.write(fd, b'y\r'); trusted = True
                if not sent and re.search(r'\n\$\s*$', text):
                    os.write(fd, b'/usage\r'); sent = True
                if sent and 'refreshing' in text.lower(): refreshing = True
            text = screen.text()
            if sent and refreshing and 'refreshing' not in text.lower() and time.monotonic() - last_output > 1:
                return parse_screen(text, time.time())
        raise TimeoutError(f'Usage refresh did not complete (sent={sent}, refreshing={refreshing}, trusted={trusted})')
    finally:
        # Terminate the isolated CLI session and any children even on timeout.
        try: os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError: pass
        try: process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try: os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError: pass
            try: process.wait(timeout=2)
            except subprocess.TimeoutExpired: pass
        os.close(fd)


def account_status(executable):
    """Read only sign-in state and the plan allowlist from Claude's supported account-status command."""
    try:
        status = subprocess.run([executable, 'auth', 'status', '--json'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        account = json.loads(status.stdout)
        if isinstance(account, dict):
            if account.get('loggedIn') is False: return False, None
            if status.returncode == 0 and account.get('loggedIn') is True:
                plan = account.get('subscriptionType')
                return True, plan if plan in ('pro', 'max', 'team', 'enterprise') else None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None, None


def refresh_error(error, executable):
    if not executable: return 'Claude Code missing'
    if account_status(executable)[0] is False: return 'Sign in to Claude Code'
    if isinstance(error, TimeoutError): return 'Refresh timed out'
    if isinstance(error, UsageFormatError): return 'Format changed'
    return 'Refresh failed'


def main():
    destination = Path(sys.argv[1])
    background = sys.argv[2] == 'poll'
    workdir = Path.home() / 'Library/Application Support/AI Usage/ClaudeUsage'
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (workdir / 'usage.lock').open('a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        try: previous = json.loads(destination.read_text())
        except (OSError, ValueError): previous = {}
        if background and previous.get('nextAttempt', 0) > time.time(): return
        try:
            executable = next((p for p in [str(Path.home()/'.local/bin/claude'), '/opt/homebrew/bin/claude', '/usr/local/bin/claude'] if os.access(p, os.X_OK)), None)
            if not executable: raise FileNotFoundError('Claude Code missing')
            result = fetch(workdir, executable)
            _, plan = account_status(executable)
            if plan is not None: result['plan'] = plan
        except Exception as error:
            result = {k: previous[k] for k in ('fiveHour', 'sevenDay', 'updatedAt', 'plan') if k in previous}
            result.update(error=refresh_error(error, executable), nextAttempt=time.time() + 900)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix='.claude-usage-')
        try:
            with os.fdopen(fd, 'w') as output: json.dump(result, output)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)
        print('Claude usage updated.' if 'error' not in result else result['error'])
        return 1 if 'error' in result else 0


if __name__ == '__main__': sys.exit(main() or 0)
