"""Background job: mirror HEX users into NIGHTLINE every HEXLINE_INTERVAL seconds.

Started by entrypoint.sh inside the HEX container. The HEX side is read through
the PasarGuard API with an owner token that THIS job mints itself (same method as
bootstrap.py) and renews whenever the panel answers 401, so the sync keeps
working after the first token has expired (it used to stop after ~24 h).
"""
import os
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, '/code/hex_bridge')

from hexline import Mirror, NightlineClient, NightlineError  # noqa: E402
from pasarguard_client import BackendError, PasarGuardClient  # noqa: E402

TOKEN_PY = """
import asyncio
from app.db.base import GetDB
from app.db.crud.admin import get_owner
from app.utils.jwt import create_admin_token
async def main():
    async with GetDB() as db:
        o = await get_owner(db)
        if o is None:
            print("NOOWNER"); return
        try:
            tok = await create_admin_token(o.id, o.username, o.hashed_password)
        except TypeError:
            tok = await create_admin_token(o.id, o.username)
        print("TOKEN=" + tok)
asyncio.run(main())
"""

_token = {'value': '', 'at': 0.0}


def env(name, default=''):
    return os.environ.get(name, default).strip()


def log(*a):
    print('[hexline-sync]', *a, flush=True)


def mint_token():
    out = subprocess.run([sys.executable, '-c', TOKEN_PY], cwd='/code', capture_output=True, text=True, timeout=90)
    for line in out.stdout.splitlines():
        if line.startswith('TOKEN='):
            return line[6:].strip()
    raise RuntimeError('owner token unavailable: ' + (out.stdout + out.stderr)[-300:])


def get_token(force=False):
    explicit = env('HEX_TOKEN') or env('HEX_API_TOKEN')
    if explicit:
        return explicit
    if force or not _token['value'] or time.time() - _token['at'] > 20 * 60:
        try:
            _token['value'], _token['at'] = mint_token(), time.time()
        except Exception as exc:  # fall back to the token bootstrap wrote, then to nothing
            path = env('HEX_TOKEN_FILE', '/run/hex/api-token')
            if os.path.exists(path):
                _token['value'], _token['at'] = open(path).read().strip(), time.time()
            else:
                raise RuntimeError(str(exc))
    return _token['value']


def hex_users():
    client = PasarGuardClient(env('HEX_BACKEND_URL', 'http://127.0.0.1:8000'))
    try:
        return client.list_all_users(get_token())
    except BackendError:                      # expired token: mint a new one once and retry
        return client.list_all_users(get_token(force=True))


def public_host():
    for key in ('PUBLIC_DOMAIN', 'RAILWAY_PUBLIC_DOMAIN', 'RENDER_EXTERNAL_HOSTNAME', 'KOYEB_PUBLIC_DOMAIN'):
        if env(key):
            return env(key).replace('https://', '').replace('http://', '').strip('/')
    return ''


def once(nl):
    nl.login(wait=60)
    host = public_host()
    if host:                                   # NIGHTLINE builds its links from this host
        try:
            state = nl.state()
            current = ((state.get('settings') or {}).get('publicHost') or '').strip()
            if not current:
                nl.set_public_host(host)
                log('public host set in NIGHTLINE:', host)
        except NightlineError as exc:
            log('public host not set:', exc)
    return len(Mirror(hex_users(), nl, log=log).run())


def main():
    interval = max(15, int(env('HEXLINE_INTERVAL', '120') or 120))
    if env('HEXLINE_SYNC', '1') == '0':
        log('disabled by HEXLINE_SYNC=0')
        return 0
    log(f'mirroring HEX users into NIGHTLINE every {interval}s')
    nl = NightlineClient()
    while True:
        try:
            count = once(nl)
            log(f"{count} users mirrored at {time.strftime('%H:%M:%S')}")
        except (NightlineError, BackendError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            log(exc)
        except Exception:  # keep the loop alive whatever the backend does
            traceback.print_exc()
        time.sleep(interval)


if __name__ == '__main__':
    raise SystemExit(main())
