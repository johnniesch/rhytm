"""Small local persistence for the Hex admin UI: audit log, display settings, login throttling.

Everything lives in one SQLite file next to the PasarGuard data (``<HEX_DATA>/hex-panel.sqlite3``).
No secrets are ever written here: no passwords, no panel tokens, no config links.
"""
import os
import re
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

LOG_KEEP = 5000          # newest audit rows kept
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


def clean_text(value, limit=200):
    """Make attacker-controlled text safe for one log line."""
    return _CONTROL.sub(' ', str(value or ''))[:limit].strip()


class HexStore:
    def __init__(self, directory=None):
        base = Path(directory or os.getenv('HEX_DATA', '/var/lib/pasarguard'))
        try:
            base.mkdir(parents=True, exist_ok=True)
            probe = base / '.hex-write-test'
            probe.write_text('x')
            probe.unlink()
        except OSError:
            # Unwritable volume: keep working (logs just won't survive a restart).
            base = Path(tempfile.mkdtemp(prefix='hex-store-'))
        self.path = base / 'hex-panel.sqlite3'
        self.lock = threading.Lock()
        self._writes = 0
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        with self.lock:
            self.db.executescript(
                'CREATE TABLE IF NOT EXISTS panel_log('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL,'
                'actor TEXT, message TEXT NOT NULL);'
                'CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);'
            )
            self.db.commit()

    # ---- audit log -------------------------------------------------------------------------
    def log(self, message, level='info', actor=''):
        level = level if level in ('info', 'warn', 'error') else 'info'
        row = (datetime.now().isoformat(timespec='seconds'), level, clean_text(actor, 64), clean_text(message, 400))
        with self.lock:
            self.db.execute('INSERT INTO panel_log(ts, level, actor, message) VALUES (?,?,?,?)', row)
            self._writes += 1
            if self._writes % 200 == 0:
                self.db.execute('DELETE FROM panel_log WHERE id <= (SELECT MAX(id) FROM panel_log) - ?', (LOG_KEEP,))
            self.db.commit()

    def entries(self, limit=200, query=''):
        """Newest ``limit`` rows, returned oldest-first (the log view scrolls to the bottom)."""
        query = (query or '').strip().lower()
        with self.lock:
            rows = self.db.execute(
                'SELECT ts, level, actor, message FROM panel_log ORDER BY id DESC LIMIT ?', (limit * 3,)
            ).fetchall()
        out = []
        for ts, level, actor, message in rows:
            if query and query not in f'{message} {actor}'.lower():
                continue
            out.append({'ts': ts or '', 'level': level or 'info', 'actor': actor or '', 'message': message or ''})
            if len(out) >= limit:
                break
        out.reverse()
        return out

    def totals(self):
        with self.lock:
            total = self.db.execute('SELECT COUNT(*) FROM panel_log').fetchone()[0]
            warn = self.db.execute("SELECT COUNT(*) FROM panel_log WHERE level='warn'").fetchone()[0]
            error = self.db.execute("SELECT COUNT(*) FROM panel_log WHERE level='error'").fetchone()[0]
        return {'total': total, 'warn': warn, 'error': error}

    # ---- display settings --------------------------------------------------------------------
    def get(self, key, default=''):
        with self.lock:
            row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def set(self, key, value):
        with self.lock:
            self.db.execute('INSERT INTO settings(key, value) VALUES (?,?) '
                            'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))
            self.db.commit()


class LoginGuard:
    """Sliding-window limiter: per client and one global ceiling (blunts spoofed forwarding headers)."""

    def __init__(self, max_fails=8, window=600, global_max=60):
        self.max_fails, self.window, self.global_max = max_fails, window, global_max
        self.fails = {}
        self.lock = threading.Lock()

    def _prune(self, key, now):
        recent = [t for t in self.fails.get(key, []) if now - t < self.window]
        if recent:
            self.fails[key] = recent
        else:
            self.fails.pop(key, None)
        return recent

    def retry_after(self, key):
        """Seconds until the client may try again, 0 when allowed."""
        now = time.monotonic()
        with self.lock:
            for k, limit in ((key, self.max_fails), ('*', self.global_max)):
                recent = self._prune(k, now)
                if len(recent) >= limit:
                    return max(1, int(self.window - (now - recent[0])))
        return 0

    def fail(self, key):
        now = time.monotonic()
        with self.lock:
            for k in (key, '*'):
                self.fails.setdefault(k, []).append(now)
            if len(self.fails) > 5000:       # never grow without bound
                for k in list(self.fails):
                    self._prune(k, now)

    def success(self, key):
        with self.lock:
            self.fails.pop(key, None)
