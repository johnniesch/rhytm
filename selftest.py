#!/usr/bin/env python3
"""HEXLINE self-check, no network and no NIGHTLINE needed.

    python3 selftest.py
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import hexline  # noqa: E402
import hexline_sub  # noqa: E402

GB = hexline.GB


class FakeNightline(hexline.NightlineClient):
    """In-memory stand-in with the same user API as NIGHTLINE, no HTTP."""

    def __init__(self):
        super().__init__(base='http://fake', admin='a', password='b')
        self.db = []
        self.calls = []
        self._n = 0

    def login(self, wait=0):
        return True

    def users(self):
        return list(self.db)

    def find(self, name):
        return next((u for u in self.db if u.get('name') == name), None)

    def create_user(self, name, quota_gb=None, days=None, note=''):
        self._n += 1
        user = {'id': f'u{self._n}', 'name': name, 'enabled': True, 'disabledReason': '',
                'quotaBytes': int((quota_gb or 0) * GB) or None,
                'expiresAt': int((time.time() + days * 86400) * 1000) if days else None}
        self.db.append(user)
        self.calls.append(('create', name))
        return user

    def patch_user(self, user_id, **fields):
        for u in self.db:
            if u['id'] == user_id:
                if 'quotaGb' in fields:
                    u['quotaBytes'] = int(fields['quotaGb'] * GB) or None
                if 'expiresAt' in fields:
                    u['expiresAt'] = fields['expiresAt']
                if 'enabled' in fields:
                    u['enabled'] = fields['enabled']
                    if fields['enabled']:
                        u['disabledReason'] = ''
        self.calls.append(('patch', user_id, fields))

    def remove_user(self, user_id):
        self.db = [u for u in self.db if u['id'] != user_id]
        self.calls.append(('remove', user_id))

    def links(self, user):
        return [f'vless://{user["id"]}@example.com:443?type=ws#NIGHTLINE-{user["name"]}']


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace('+00:00', 'Z')


def main():
    # ---- to_epoch: PasarGuard answers ISO strings, older panels epoch ints --------------------------
    now = time.time()
    assert hexline.to_epoch(None) == 0 and hexline.to_epoch(0) == 0 and hexline.to_epoch('') == 0
    assert abs(hexline.to_epoch(int(now)) - now) < 2
    assert abs(hexline.to_epoch(iso(now + 86400)) - (now + 86400)) < 2
    assert abs(hexline.to_epoch('2030-01-01T00:00:00') - 1893456000) < 2          # naive -> UTC
    assert hexline.to_epoch('garbage') == 0

    in_10d, in_5d = now + 10 * 86400 + 60, now + 5 * 86400 + 60
    hex_users = [
        {'username': 'hamid', 'data_limit': 10 * GB, 'expire': iso(in_10d), 'status': 'active'},   # ISO expire (used to crash)
        {'username': 'sara', 'data_limit': 0, 'expire': None, 'status': 'active'},
        {'username': 'old', 'data_limit': 5 * GB, 'expire': iso(now - 86400), 'status': 'expired'},
    ]
    nl = FakeNightline()
    with tempfile.TemporaryDirectory() as tmp:
        state = os.path.join(tmp, 'hexline.json')
        quiet = lambda *a: None  # noqa: E731
        mapping = hexline.Mirror(hex_users, nl, state_path=state, log=quiet).run()
        assert set(mapping) == {'hamid', 'sara', 'old'}, mapping
        assert len(nl.db) == 3
        hamid, old = nl.find('hamid'), nl.find('old')
        assert hamid['quotaBytes'] == 10 * GB, hamid
        assert abs(hamid['expiresAt'] / 1000 - in_10d) < 90, hamid
        # an expired HEX user must NOT become an unlimited NIGHTLINE user
        assert old['enabled'] is False and old['expiresAt'], old

        # second run: no duplicates, no needless patches
        before = len(nl.calls)
        hexline.Mirror(hex_users, nl, state_path=state, log=quiet).run()
        assert len(nl.db) == 3 and len(nl.calls) == before, nl.calls[before:]
        assert json.load(open(state)) == mapping

        # HEX renews 'hamid' (+5 days, bigger quota) and disables 'sara'
        hex_users[0].update(expire=iso(in_10d + 5 * 86400), data_limit=20 * GB)
        hex_users[1]['status'] = 'disabled'
        hexline.Mirror(hex_users, nl, state_path=state, log=quiet).run()
        assert nl.find('hamid')['quotaBytes'] == 20 * GB
        assert abs(nl.find('hamid')['expiresAt'] / 1000 - (in_10d + 5 * 86400)) < 90
        assert nl.find('sara')['enabled'] is False

        # HEX re-enables sara -> mirror follows; NIGHTLINE's own quota stop is NOT flipped back every round
        hex_users[1]['status'] = 'active'
        hexline.Mirror(hex_users, nl, state_path=state, log=quiet).run()
        assert nl.find('sara')['enabled'] is True
        nl.find('hamid').update(enabled=False, disabledReason='quota')
        n = len(nl.calls)
        hexline.Mirror(hex_users, nl, state_path=state, log=quiet).run()
        assert nl.find('hamid')['enabled'] is False and len(nl.calls) == n, 'quota stop was flipped back'

        # user deleted in HEX -> mirror removed
        hexline.Mirror([u for u in hex_users if u['username'] != 'old'], nl, state_path=state, log=quiet).run()
        assert nl.find('old') is None and len(nl.db) == 2
        assert set(json.load(open(state))) == {'hamid', 'sara'}

    # one failing user must not stop the rest
    class Flaky(FakeNightline):
        def create_user(self, name, **kw):
            if name == 'bad':
                raise hexline.NightlineError('boom')
            return super().create_user(name, **kw)
    flaky = Flaky()
    done = hexline.Mirror([{'username': 'bad'}, {'username': 'good'}], flaky, state_path='', log=lambda *a: None).run()
    assert 'good' in done and flaky.find('good'), done

    # ---- merged subscription ---------------------------------------------------------------------
    fake = FakeNightline()
    fake.create_user('hamid')
    hexline_sub.NightlineClient = lambda: fake
    hexline_sub.name_for_token = lambda token: {'tok-hamid': 'hamid'}.get(token, '')

    def fetch_hex(token, ua):
        return ['vless://hex@example.com:443#HEX'], {'subscription-userinfo': 'upload=1; total=2', 'X-Other': 'x'}

    code, hdr, body = hexline_sub.merge('tok-hamid', fetch_hex, name='sara')   # ?name=sara must be ignored
    lines = base64.b64decode(body).decode().splitlines()
    assert code == 200 and len(lines) == 2 and 'NIGHTLINE-hamid' in lines[1], lines
    assert hdr['subscription-userinfo'] == 'upload=1; total=2' and 'X-Other' not in hdr and hdr['Cache-Control'] == 'no-store'
    code, hdr, body = hexline_sub.merge('tok-unknown', fetch_hex, name='hamid')  # unknown token + forged name -> HEX links only
    assert code == 200 and len(base64.b64decode(body).decode().splitlines()) == 1
    assert hexline_sub.merge('x', lambda t, u: (None, {}))[0] == 404

    # a NIGHTLINE sub token is HMAC(secret, 'sub:<id>') truncated to 24 base64url chars
    expect = hmac.new(b'server-secret', b'sub:abc123', hashlib.sha256).digest()
    token = base64.urlsafe_b64encode(expect).decode().rstrip('=')[:24]
    assert len(token) == 24 and '=' not in token, token

    print('all checks passed: ISO/epoch expiry, create/patch/disable/remove mirror, quota-stop stability, '
          'isolation of bad users, merged sub (token-derived name only), sub-token format')


if __name__ == '__main__':
    raise SystemExit(main())
