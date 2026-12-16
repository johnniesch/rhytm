"""NIGHTLINE inside the HEX admin UI.

One login, one look: the HEX session is the only login. This module

  * adds the page   /dash/nightline        (HEX shell + the NIGHTLINE panel in a frame)
  * proxies         /dash/nl/<anything>    to the NIGHTLINE panel on 127.0.0.1:3000

The proxy signs in to NIGHTLINE with the container's own owner account, keeps that
session on the server (the browser never sees NIGHTLINE's cookie or password) and
rewrites NIGHTLINE's absolute paths (/api/..., /app.js, /fonts/...) so the whole
UI lives under /dash/nl/. A theme sheet (hexline-nl-theme.css) re-skins it in HEX colours.
"""
import re
import sys
import threading
import urllib.error
import urllib.request

from flask import Response, abort, jsonify, redirect, render_template, request

sys.path.insert(0, '/code')
try:                                    # normal case: hexline.py sits next to bootstrap.py
    from hexline import NightlineClient, NightlineError
except ImportError:                     # running from the source tree
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from hexline import NightlineClient, NightlineError

# absolute URLs NIGHTLINE's own files use; everything else (full https:// links, #anchors) is left alone
_ABS = re.compile(r'''(?P<q>["'`(])/(?P<p>api/|api["'`]|style\.css|extra\.css|app\.js|js/|fonts/|sub/|u/|sprite\.svg|assets/|health)''')
_TEXT = ('text/html', 'text/css', 'application/javascript', 'text/javascript')
_BLOCKED_PREFIX = ('/api/admin/password',)      # the proxy logs in with this account: HEX owns the credentials
_FAKE_OK = ('/api/login', '/api/logout', '/api/setup')
_HOP = {'content-length', 'transfer-encoding', 'connection', 'content-encoding', 'set-cookie', 'server', 'date'}


def register(app, P, current, store=None):
    lock = threading.Lock()
    client = NightlineClient()
    prefix = f'{P}/nl'

    def rewrite(text):
        return _ABS.sub(lambda m: f"{m.group('q')}{prefix}/{m.group('p')}", text)

    def upstream(method, path, body, headers, retry=True):
        with lock:
            if not client._cookie:
                client.login(wait=5)
            cookie = client._cookie
        req = urllib.request.Request(client.base + path, data=body, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        req.add_header('Cookie', cookie)
        req.add_header('Accept-Encoding', 'identity')
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                return res.status, dict(res.headers.items()), res.read()
        except urllib.error.HTTPError as exc:
            data = exc.read()
            if exc.code == 401 and retry:           # session expired: sign in again once
                with lock:
                    client._cookie = ''
                return upstream(method, path, body, headers, retry=False)
            return exc.code, dict(exc.headers.items()), data

    def same_origin():
        site = request.headers.get('Sec-Fetch-Site', '')
        if site:
            return site in ('same-origin', 'none')
        origin = request.headers.get('Origin', '')
        return (not origin) or origin.split('://', 1)[-1].split('/')[0] == request.host

    @app.route(f'{P}/nightline')
    def nightline_page():
        if not current():
            return redirect(f'{P}/login')
        return render_template('nightline.html', P=P, skin_css='glass-soft.css')

    @app.route(f'{prefix}/', defaults={'rest': ''}, methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
    @app.route(f'{prefix}/<path:rest>', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
    def nightline_proxy(rest):
        if not current():
            if request.method == 'GET' and not rest.startswith(('api/', 'fonts/', 'assets/')):
                return redirect(f'{P}/login')
            return jsonify(error='unauthorized'), 401
        path = '/' + rest
        if request.method != 'GET' and not same_origin():
            abort(403)
        if path in _FAKE_OK:                         # the HEX login already covers this
            return jsonify(ok=True)
        if path.startswith(_BLOCKED_PREFIX):
            return jsonify(error='The NIGHTLINE password is managed by HEXLINE (see the HEX owner settings).'), 403
        query = request.query_string.decode()
        if query:
            path += '?' + query
        fwd = {k: v for k, v in (('Content-Type', request.headers.get('Content-Type')),
                                 ('Accept', request.headers.get('Accept'))) if v}
        try:
            code, headers, data = upstream(request.method, path, request.get_data() or None, fwd)
        except (NightlineError, OSError) as exc:
            return Response(f'NIGHTLINE is not ready yet ({exc}). Retry in a few seconds.', 503,
                            mimetype='text/plain')
        ctype = next((v for k, v in headers.items() if k.lower() == 'content-type'), 'application/octet-stream')
        if ctype.split(';')[0].strip().lower() in _TEXT:
            text = rewrite(data.decode('utf-8', 'replace'))
            if 'text/html' in ctype and '</head>' in text:   # HEX colours + "embedded" flag
                text = text.replace('</head>', f'<link rel="stylesheet" href="/hex-static/hexline-nl-theme.css">'
                                               f'<script>document.documentElement.classList.add("hx-embed")</script></head>', 1)
            data = text.encode('utf-8')
        resp = Response(data, code)
        for k, v in headers.items():
            if k.lower() not in _HOP:
                resp.headers[k] = v
        resp.headers['X-Frame-Options'] = 'SAMEORIGIN'       # the HEX page frames this one
        resp.headers['Cache-Control'] = 'no-store'
        return resp
