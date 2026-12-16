"""HEXLINE bridge: one panel, two engines.

HEX (PasarGuard, Xray) stays the database of users. Every HEX user is mirrored
into NIGHTLINE (Xray + sing-box) and their NIGHTLINE links are added to the same
subscription page, so a single /sub/<token>/hexline URL serves every protocol
of both engines.

Runs inside HEX. Standard library only.

Environment:
  NIGHTLINE_URL        http://127.0.0.1:3000      NIGHTLINE panel (same container)
  NIGHTLINE_ADMIN      hexline                    owner account of NIGHTLINE
  NIGHTLINE_PASSWORD   <password>                 owner password (entrypoint generates one on the volume)
  HEXLINE_SYNC         1                          sync HEX users into NIGHTLINE (default on)
  HEXLINE_INTERVAL     120                        seconds between syncs
  HEXLINE_STATE        /var/lib/pasarguard/hexline.json
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

GB = 1024 ** 3
TIMEOUT = 20
# HEX statuses that must NOT be able to use the NIGHTLINE mirror either
BLOCKED_STATUSES = ('disabled', 'limited', 'expired')


class NightlineError(RuntimeError):
    pass


def _env(name, default=''):
    return os.environ.get(name, default).strip()


def _password():
    """NIGHTLINE_PASSWORD, else the one the entrypoint generated on the volume."""
    value = _env('NIGHTLINE_PASSWORD')
    if value:
        return value
    path = os.path.join(_env('HEX_DATA', '/var/lib/pasarguard'), 'nightline_admin_pass')
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def to_epoch(value):
    """Epoch seconds from an int/float epoch or an ISO-8601 string; 0 when unlimited/unknown.

    PasarGuard answers ``expire`` as an ISO string (older panels: epoch int), so both are accepted.
    """
    if value in (None, '', 0, '0', False):
        return 0
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) if value > 0 else 0
        text = str(value).strip()
        if text.replace('.', '', 1).isdigit():
            return float(text)
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


class NightlineClient:
    """Small HTTP client for NIGHTLINE's JSON API (cookie session)."""

    def __init__(self, base=None, admin=None, password=None):
        self.base = (base or _env('NIGHTLINE_URL', 'http://127.0.0.1:3000')).rstrip('/')
        self.admin = admin if admin is not None else _env('NIGHTLINE_ADMIN', 'hexline')
        self.password = password if password is not None else _password()
        self._cookie = ''
        self._state = None

    # -- transport -------------------------------------------------------------------------
    def call(self, method, path, body=None, retry=True):
        data = None
        headers = {'Accept': 'application/json'}
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        if self._cookie:
            headers['Cookie'] = self._cookie
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
                raw = res.read()
                for key, value in res.headers.items():
                    if key.lower() == 'set-cookie':
                        self._cookie = value.split(';', 1)[0]
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            if exc.code == 401 and retry and self.admin and self.password:
                self._cookie = ''
                self.login()
                return self.call(method, path, body, retry=False)
            raise NightlineError(f'{method} {path} -> HTTP {exc.code}: {raw[:200].decode(errors="replace")}')
        except (urllib.error.URLError, OSError) as exc:
            raise NightlineError(f'NIGHTLINE unreachable at {self.base}: {exc}')
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {'raw': raw.decode(errors='replace')}

    def setup(self):
        """First-time setup: create the admin account (only when NIGHTLINE asks for it)."""
        self.call('POST', '/api/setup', {'username': self.admin, 'password': self.password}, retry=False)

    def login(self, wait=0):
        """Sign in; create the owner account on first boot. ``wait`` = seconds to wait for NIGHTLINE to come up."""
        if not self.admin or not self.password:
            raise NightlineError('NIGHTLINE_ADMIN / NIGHTLINE_PASSWORD are not set')
        deadline = time.time() + wait
        last = None
        while True:
            try:
                self._cookie = ''
                self.call('POST', '/api/login', {'username': self.admin, 'password': self.password}, retry=False)
                if self._cookie:
                    return True
                last = NightlineError('login gave no session cookie')
            except NightlineError as exc:
                last = exc
                text = str(exc)
                if 'HTTP 409' in text:          # "setup required": create the owner, then log in again
                    try:
                        self.setup()
                        continue
                    except NightlineError as exc2:
                        last = exc2
                elif 'unreachable' not in text:  # 401 / 429 / ... will not fix itself by waiting
                    raise
            if time.time() >= deadline:
                raise NightlineError(f'NIGHTLINE not ready: {last}')
            time.sleep(2)

    def wait_ready(self, timeout=120):
        return self.login(wait=timeout)

    # -- data ------------------------------------------------------------------------------
    def state(self):
        self._state = self.call('GET', '/api/state')
        return self._state

    def users(self):
        state = self._state or self.state()
        return state.get('users') or []

    def find(self, name):
        for user in self.users():
            if user.get('name') == name:
                return user
        return None

    def create_user(self, name, quota_gb=None, days=None, note='HEXLINE mirror'):
        body = {'name': name, 'note': note[:200]}
        if quota_gb:
            body['quotaGb'] = quota_gb
        if days:
            body['days'] = days
        self.call('POST', '/api/users', body)
        self._state = None
        return self.find(name)

    def patch_user(self, user_id, **fields):
        self.call('PATCH', f'/api/users/{user_id}', fields)
        self._state = None

    def remove_user(self, user_id):
        self.call('DELETE', f'/api/users/{user_id}')
        self._state = None

    def set_public_host(self, host):
        self.call('POST', '/api/settings', {'publicHost': host})
        self._state = None

    # -- links -----------------------------------------------------------------------------
    def links(self, user):
        """NIGHTLINE config URIs for a user (the 'links' subscription format)."""
        token = user.get('subToken')
        if not token:
            return []
        text = self.call('GET', f'/sub/{token}/links')
        text = text.get('raw', '') if isinstance(text, dict) else str(text)
        out = []
        for line in text.splitlines():
            line = line.strip()
            if '://' in line and not line.startswith('#'):
                out.append(line)
        return out


class Mirror:
    """Keeps NIGHTLINE in step with HEX users, by name."""

    def __init__(self, hex_users, nightline, state_path=None, log=None):
        self.hex_users = list(hex_users)
        self.nl = nightline
        self.state_path = state_path if state_path is not None else _env('HEXLINE_STATE', '')
        self.log = log or (lambda *a: print('[hexline]', *a, flush=True))

    def load(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, mapping):
        if not self.state_path:
            return
        tmp = self.state_path + '.tmp'
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            with open(tmp, 'w') as f:
                json.dump(mapping, f, indent=1)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    @staticmethod
    def _quota_days(user):
        """(quota in GB or None, days left or None). A past expiry gives 0 days, not 'unlimited'."""
        try:
            quota = float(user.get('data_limit') or 0) / GB
        except (TypeError, ValueError):
            quota = 0
        expire = to_epoch(user.get('expire'))
        days = max(0, int((expire - time.time()) // 86400)) if expire else None
        return (round(quota, 3) if quota > 0 else None), days

    @staticmethod
    def _wanted_enabled(user):
        return str(user.get('status') or 'active').lower() not in BLOCKED_STATUSES

    def _sync_one(self, name, user, mapping):
        quota, _days = self._quota_days(user)
        expire = to_epoch(user.get('expire'))
        want_enabled = self._wanted_enabled(user)
        found = self.nl.find(name)
        if not found:
            created = self.nl.create_user(name, quota_gb=quota)
            if not created:
                return
            found = created
            mapping[name] = created.get('id')
            fields = {}
            if expire:
                fields['expiresAt'] = int(expire * 1000)
            if not want_enabled:
                fields['enabled'] = False
            if fields:
                self.nl.patch_user(created['id'], **fields)
            return
        mapping[name] = found.get('id')
        fields = {}
        have_quota = int(found.get('quotaBytes') or 0)
        want_quota = int(quota * GB) if quota else 0
        if have_quota != want_quota:
            fields['quotaGb'] = quota or 0
        have_exp = int(found.get('expiresAt') or 0)
        want_exp = int(expire * 1000) if expire else 0
        if abs(have_exp - want_exp) > 60_000:   # ignore sub-minute noise
            fields['expiresAt'] = want_exp or None
        is_enabled = bool(found.get('enabled', True))
        if want_enabled and not is_enabled:
            # NIGHTLINE switched this user off for ITS OWN quota: do not flip it back every round,
            # unless HEX just raised the quota (then the new limit deserves a fresh start).
            if found.get('disabledReason') != 'quota' or 'quotaGb' in fields:
                fields['enabled'] = True
        elif not want_enabled and is_enabled:
            fields['enabled'] = False
        if fields:
            self.nl.patch_user(found['id'], **fields)

    def run(self):
        """Create/refresh/disable/remove NIGHTLINE users. Returns {hex_name: nightline_id}."""
        previous = self.load()
        mapping = {}
        names = {}
        for user in self.hex_users:
            name = str(user.get('username') or '').strip()
            if name:
                names[name] = user
        for name, user in names.items():
            try:
                self._sync_one(name, user, mapping)
            except NightlineError as exc:    # one bad user never stops the others
                self.log(f'user {name!r} skipped: {exc}')
                if name in previous:
                    mapping[name] = previous[name]
        # users the mirror created earlier that no longer exist in HEX -> remove the mirror
        for name, uid in previous.items():
            if name in names or not uid:
                continue
            try:
                self.nl.remove_user(uid)
                self.log(f'removed mirror of deleted HEX user {name!r}')
            except NightlineError as exc:
                if '404' not in str(exc):
                    self.log(f'could not remove {name!r}: {exc}')
                    mapping[name] = uid      # try again next round
        self.save(mapping)
        return mapping


def main(argv=None):
    nl = NightlineClient()
    try:
        nl.login(wait=30)
        state = nl.state()
        print(json.dumps({
            'panel': state.get('app') or 'NIGHTLINE',
            'users': len(nl.users()),
            'inbounds': len(state.get('inbounds') or []),
        }, ensure_ascii=False, indent=1))
    except NightlineError as exc:
        print(f'[hexline] {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
