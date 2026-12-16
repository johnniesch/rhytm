"""HEXLINE merged subscription: HEX links + NIGHTLINE links in one body.

Mounted as /sub/<token>/hexline. nginx forwards the token to the HEX owner
service (bootstrap.py), which calls merge() with its own subscription fetch,
so the HEX part is identical to the normal subscription and the NIGHTLINE part
is only appended.

The NIGHTLINE mirror of a HEX user has the same username. The name is taken
from the PasarGuard ``/sub/<token>/info`` answer, so the plain link
``/sub/<token>/hexline`` is enough. A ``?name=`` parameter is deliberately
ignored: honouring it would let any valid token read another user's links.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hexline import NightlineClient, NightlineError  # noqa: E402

KEEP_HEADERS = ('subscription-userinfo', 'profile-update-interval', 'profile-title',
                'support-url', 'profile-web-page-url', 'announce', 'content-type')


def name_for_token(token):
    """Username that owns a HEX subscription token ('' when it cannot be found)."""
    base = os.environ.get('HEX_BACKEND_URL', 'http://127.0.0.1:8000').rstrip('/')
    sub = os.environ.get('SUBSCRIPTION_PATH', 'sub').strip('/')
    url = f"{base}/{sub}/{urllib.parse.quote(token, safe='')}/info"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'Accept': 'application/json'}), timeout=10) as res:
            data = json.loads(res.read() or b'{}')
        return str(data.get('username') or '')
    except (urllib.error.URLError, OSError, ValueError):
        return ''


def nightline_links(name):
    """NIGHTLINE URIs for the mirror user called ``name`` ([] on any failure)."""
    if not name:
        return []
    try:
        nl = NightlineClient()
        nl.login(wait=3)
        user = nl.find(name)
        return nl.links(user) if user else []
    except NightlineError as exc:
        print(f'[hexline] NIGHTLINE part skipped: {exc}', file=sys.stderr)
        return []


def merge(token, fetch_hex, ua='', name=''):
    """(status, headers, body) for /sub/<token>/hexline.

    fetch_hex(token, ua) -> (links, headers) is HEX's own subscription fetch.
    """
    links, hdr = fetch_hex(token, ua)
    if links is None:
        return 404, {}, b'not found'
    extra = nightline_links(name_for_token(token))   # ``name`` (query) is ignored on purpose
    seen, merged = set(), []
    for link in list(links) + extra:           # never repeat a link
        if link not in seen:
            seen.add(link)
            merged.append(link)
    keep = {k: v for k, v in hdr.items() if k.lower() in KEEP_HEADERS and k.lower() != 'content-type'}
    keep['Content-Type'] = 'text/plain; charset=utf-8'
    keep['Cache-Control'] = 'no-store'
    body = base64.b64encode('\n'.join(merged).encode())
    return 200, keep, body
