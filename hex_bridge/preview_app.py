"""Hex admin UI for PasarGuard.

One Flask worker behind nginx (``/dash/*``). It never touches the database or Xray directly:
every action goes through the local PasarGuard HTTP API using the signed-in admin's own token.
"""
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid as uuidlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session

from hex_store import HexStore, LoginGuard, clean_text
from pasarguard_client import BackendError, PasarGuardClient

try:                                            # QR codes are optional: pages work without them
    import qrcode as _qrcode
except Exception:                               # pragma: no cover
    _qrcode = None

ROOT = Path(__file__).resolve().parent.parent
GB = 1024 ** 3
P = '/dash'
NAME_RE = re.compile(r'[A-Za-z0-9_]{3,32}')
TOKEN_RE = re.compile(r'\d{6,}:[A-Za-z0-9_-]{20,}')
MASKED_TOKEN_RE = re.compile(r'\d{6,}:\*+')
CONFIG_SCHEMES = ('vless://', 'vmess://', 'trojan://')
SMALL_BODY = 16384            # every endpoint except restore
RESTORE_BODY = 4 * 1024 * 1024
RESTORE_MAX_USERS = 1000


def _int_env(name, default, lo, hi):
    try:
        return max(lo, min(hi, int(os.getenv(name, '') or default)))
    except ValueError:
        return default


def _parse_ts(value):
    """int/float epoch or ISO-8601 string -> aware datetime, else None."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc) if value > 0 else None
        if value:
            dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def qr_svg(data, dark='#111a33', light='#ffffff', border=3):
    """Dependency-light QR: build an SVG path from the module matrix. '' when qrcode is missing."""
    if _qrcode is None or not data:
        return ''
    code = _qrcode.QRCode(error_correction=_qrcode.constants.ERROR_CORRECT_M, border=border)
    code.add_data(data)
    code.make(fit=True)
    matrix = code.get_matrix()
    size = len(matrix)
    parts = []
    for y, row in enumerate(matrix):
        x = 0
        while x < size:
            if not row[x]:
                x += 1
                continue
            run = 1
            while x + run < size and row[x + run]:
                run += 1
            parts.append(f'M{x},{y}h{run}v1h-{run}z')
            x += run
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" shape-rendering="crispEdges" '
            f'role="img" aria-label="QR"><rect width="{size}" height="{size}" fill="{light}"/>'
            f'<path fill="{dark}" d="{"".join(parts)}"/></svg>')


def local_resources():
    """CPU/RAM/disk/uptime from the container itself (used when the panel API cannot answer)."""
    cores = os.cpu_count() or 1
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load = [0, 0, 0]
    mem_total = mem_used = 0
    try:
        info = {}
        with open('/proc/meminfo') as f:
            for line in f:
                k, _, v = line.partition(':')
                info[k] = int(v.split()[0]) * 1024
        mem_total = info.get('MemTotal', 0)
        mem_used = max(0, mem_total - info.get('MemAvailable', info.get('MemFree', 0)))
    except (OSError, ValueError, IndexError):
        pass
    try:
        disk = shutil.disk_usage('/')
        disk_total, disk_used = disk.total, disk.used
    except OSError:
        disk_total = disk_used = 0
    try:
        with open('/proc/uptime') as f:
            uptime = int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        uptime = 0
    return {'cpu_usage': min(100.0, round(load[0] / cores * 100, 1)), 'cpu_cores': cores,
            'mem_total': mem_total, 'mem_used': mem_used, 'disk_total': disk_total, 'disk_used': disk_used,
            'uptime_seconds': uptime}


def port_open(port, host='127.0.0.1', timeout=0.6):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def tail_lines(path, limit, max_bytes=262144):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode('utf-8', 'replace')
    except OSError:
        return None
    lines = [x for x in data.splitlines() if x.strip()]
    if size > max_bytes and lines:
        lines = lines[1:]                       # first line is probably cut in half
    return lines[-limit:]


def runtime_entry(line):
    low = line.lower()
    level = 'error' if re.search(r'\[(emerg|alert|crit|error)\]|\b(error|traceback|exception)\b', low) else \
        'warn' if re.search(r'\[warn\]|\bwarning\b', low) else 'info'
    ts = ''
    m = re.match(r'(\d{4})/(\d\d)/(\d\d) (\d\d:\d\d:\d\d)', line)
    if m:
        ts = f'{m.group(1)}-{m.group(2)}-{m.group(3)}T{m.group(4)}'
    return {'ts': ts, 'level': level, 'actor': '', 'message': line[:600]}


def create_app(client=None, testing=False, owner_client=None, data_dir=None):
    secret = os.getenv('HEX_SECRET_KEY', '')
    if not secret:
        directory = Path(os.getenv('HEX_DATA', '/var/lib/pasarguard'))
        directory.mkdir(parents=True, exist_ok=True)
        keyfile = directory / 'hex-session-key'
        try:
            fd = os.open(str(keyfile), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(secrets.token_hex(32))
        except FileExistsError:
            pass
        secret = keyfile.read_text().strip()
    if len(secret) < 32:
        raise RuntimeError('HEX_SECRET_KEY must contain at least 32 characters')

    app = Flask(__name__, template_folder=str(ROOT / 'hex_ui/templates'),
                static_folder=str(ROOT / 'hex_ui/static'), static_url_path='/hex-static')
    app.secret_key = secret
    app.config.update(TESTING=testing, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=not testing, MAX_CONTENT_LENGTH=RESTORE_BODY)

    backend = client or PasarGuardClient()
    owner_backend = owner_client or PasarGuardClient('http://127.0.0.1:8100')
    store = HexStore(data_dir)
    guard = LoginGuard(_int_env('HEX_LOGIN_MAX', 8, 1, 1000), _int_env('HEX_LOGIN_WINDOW', 600, 30, 86400),
                       _int_env('HEX_LOGIN_GLOBAL_MAX', 60, 5, 100000))
    session_seconds = _int_env('HEX_SESSION_MINUTES', 30, 5, 1440) * 60
    online_window = _int_env('HEX_ONLINE_WINDOW', 120, 30, 3600)
    hsts = os.getenv('HEX_HSTS', '') == '1'
    tokens, lock = {}, threading.Lock()

    # ---- helpers -------------------------------------------------------------------------------
    def current():
        sid = session.get('sid')
        with lock:
            item = tokens.get(sid)
            if not item:
                return None
            if item[1] < time.monotonic():
                tokens.pop(sid, None)
                return None
            return item[0]

    def actor():
        return session.get('username', '')

    def client_key():
        forwarded = request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
        return (forwarded or request.headers.get('X-Real-IP') or request.remote_addr or '?')[:64]

    def valid_csrf():
        sent = request.headers.get('X-Hex-CSRF', '')
        return bool(current() and session.get('csrf_api') and secrets.compare_digest(session['csrf_api'], sent))

    def reply_error(msg, code=400):
        return jsonify(status='error', message=msg), code

    def need_login_page():
        return redirect(f'{P}/login')

    def fetch_users():
        token = current()
        return backend.list_all_users(token) if token else None

    def is_online(user):
        seen = _parse_ts(user.get('online_at'))
        return bool(seen and (datetime.now(timezone.utc) - seen).total_seconds() <= online_window)

    def map_user(u):
        used = max(0, int(u.get('used_traffic') or 0)) / GB
        quota = max(0, int(u.get('data_limit') or 0)) / GB
        expire = _parse_ts(u.get('expire'))
        days = max(0, math.ceil((expire - datetime.now(timezone.utc)).total_seconds() / 86400)) if expire else 0
        status = str(u.get('status') or '')
        return {'id': int(u['id']), 'name': str(u.get('username') or ''),
                'created_date': str(u.get('created_at') or '')[:10],
                'used_gb': round(used, 2), 'quota_gb': round(quota, 2),
                'percent': min(100, round(used / quota * 100)) if quota else 0,
                'days_left': days, 'expire_days': days, 'is_expired': status == 'expired',
                'enabled': 0 if status == 'disabled' else 1, 'is_online': is_online(u), 'raw_status': status}

    def public_sub(path):
        """Absolute subscription link, honouring the sub port / TLS chosen in Settings."""
        if not path.startswith('/') or path.startswith('//'):
            return path if path.startswith(('https://', 'http://')) else ''
        host = request.host.split(',')[0].strip()
        port, tls = store.get('sub_port', ''), store.get('sub_tls', '')
        scheme = 'http' if tls == '0' else 'https'
        if port:
            host = re.sub(r':\d+$', '', host)
            if not ((scheme == 'https' and port == '443') or (scheme == 'http' and port == '80')):
                host = f'{host}:{port}'
        return f'{scheme}://{host}{path}'

    def groups(token):
        result = backend.request('GET', '/api/groups', token)
        arr = result.get('groups', []) if isinstance(result, dict) else result
        ids = [int(x['id']) for x in arr
               if any(k in str(x.get('name', '')).lower() for k in ('hex royal', 'hex prime'))]
        if not ids:
            raise BackendError('Hex groups not ready')
        return ids

    def amounts(data, edit=False):
        quota = float(data.get('quota_gb' if edit else 'quota', 0))
        days = int(data.get('expire_days' if edit else 'days', 0))
        if not math.isfinite(quota) or quota <= 0 or quota > 1_000_000 or days <= 0 or days > 36500:
            raise ValueError('invalid limits')
        return {'data_limit': int(quota * GB), 'expire': int(time.time() + days * 86400)}

    def vless_id(user):
        try:
            return str(uuidlib.UUID(str(((user.get('proxy_settings') or {}).get('vless') or {}).get('id'))))
        except (ValueError, TypeError, AttributeError):
            return ''

    def user_links(uid):
        links = backend.user_links(uid, current())
        return [str(x) for x in links if isinstance(x, str) and x.startswith(CONFIG_SCHEMES)]

    # ---- hooks -----------------------------------------------------------------------------------
    @app.before_request
    def limit_body():
        length = request.content_length or 0
        big = request.path == f'{P}/api/restore/users' or request.path.startswith(f'{P}/nl/api/')   # NIGHTLINE backup restore
        if length > (RESTORE_BODY if big else SMALL_BODY):
            return reply_error('request too large', 413)

    @app.after_request
    def headers(resp):
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        # the NIGHTLINE panel is framed by the HEX page (same origin); everything else may not be framed
        resp.headers['X-Frame-Options'] = 'SAMEORIGIN' if request.path.startswith(f'{P}/nl/') else 'DENY'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
        resp.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
        resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
        if hsts:
            resp.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return resp

    # ---- auth ------------------------------------------------------------------------------------
    @app.route('/')
    def home():
        return redirect(f'{P}/login')

    @app.route(f'{P}/')
    def dash_root():
        return redirect(f'{P}/dashboard')

    def render_login(error, status=200):
        session['csrf'] = secrets.token_urlsafe(32)
        return render_template('login.html', skin_css='glass-soft.css', error=error,
                               endpoint_host=request.host.split(':')[0], endpoint_port=443,
                               endpoint_tls=True, csrf=session['csrf']), status

    @app.route(f'{P}/login', methods=['GET', 'POST'])
    def login():
        error = None
        if request.method == 'POST':
            if not session.get('csrf') or not secrets.compare_digest(session.get('csrf', ''), request.form.get('csrf', '')):
                abort(403)
            key = client_key()
            wait = guard.retry_after(key)
            if wait:
                store.log(f'ورود مسدود شد (تلاش زیاد) · {key}', 'warn')
                return render_login(f'تلاش‌های ناموفق زیاد بود؛ {math.ceil(wait / 60)} دقیقه دیگر دوباره امتحان کن.', 429)
            username = request.form.get('username', '')
            try:
                token = backend.authenticate(username, request.form.get('password', ''))
                guard.success(key)
                sid = secrets.token_urlsafe(32)
                session.clear()
                with lock:
                    now = time.monotonic()
                    for k, v in list(tokens.items()):
                        if v[1] < now:
                            tokens.pop(k, None)
                    tokens[sid] = (token, now + session_seconds)
                session['sid'] = sid
                session['username'] = username.strip()
                session['csrf_api'] = secrets.token_urlsafe(32)
                store.log('ورود به پنل', 'info', actor=session['username'])
                return redirect(f'{P}/dashboard')
            except BackendError:
                guard.fail(key)
                store.log(f'ورود ناموفق · کاربر «{clean_text(username, 40)}» · {key}', 'warn')
                error = 'ورود ناموفق بود یا اتصال به هسته برقرار نشد.'
        return render_login(error)

    @app.route(f'{P}/logout')
    def logout():
        if current():
            store.log('خروج از پنل', 'info', actor=actor())
        with lock:
            tokens.pop(session.get('sid'), None)
        session.clear()
        return redirect(f'{P}/login')

    # ---- dashboard / users pages -------------------------------------------------------------
    @app.route(f'{P}/dashboard')
    def dashboard():
        if not current():
            return need_login_page()
        try:
            users = fetch_users()
        except BackendError:
            return 'خطا در دریافت کاربران از هسته', 502
        usage = []
        for u in users:
            try:
                used = max(0, int(u.get('used_traffic') or 0)) / GB
                quota = max(0, int(u.get('data_limit') or 0)) / GB
            except (TypeError, ValueError):
                used = quota = 0
            usage.append({'name': str(u.get('username') or '—'), 'used_gb': round(used, 2),
                          'quota_gb': round(quota, 2), 'pct': min(100, round(used / quota * 100)) if quota else 0,
                          'status': str(u.get('status') or '')})
        total = round(sum(x['quota_gb'] for x in usage), 2)
        used = round(sum(x['used_gb'] for x in usage), 2)
        n = len(usage)
        bands = {k: {'n': sum(1 for x in usage if lo <= x['pct'] <= hi),
                     'pct': round(100 * sum(1 for x in usage if lo <= x['pct'] <= hi) / n) if n else 0}
                 for k, lo, hi in [('high', 90, 100), ('mid', 70, 89), ('low', 0, 69)]}
        return render_template(
            'dashboard.html', P=P, skin_css='glass-soft.css', total_users=n,
            active_users=sum(x['status'] == 'active' for x in usage), total_gb=total, total_used=used,
            remaining_gb=round(max(0, total - used), 2), used_pct=min(100, round(used / total * 100)) if total else 0,
            bands=bands, top_users=sorted(usage, key=lambda x: x['used_gb'], reverse=True)[:5],
            avg_used=round(used / n, 2) if n else 0, more_users=max(0, n - 5))

    @app.route(f'{P}/users')
    def users():
        if not current():
            return need_login_page()
        try:
            items = [map_user(x) for x in fetch_users()]
        except (BackendError, ValueError, TypeError, KeyError):
            return 'خطا در دریافت کاربران', 502
        return render_template(
            'users.html', P=P, skin_css='glass-soft.css', sub_prefix=f'{P}/qr', users=items,
            total_users=len(items), active_users=sum(x['raw_status'] == 'active' for x in items),
            disabled_users=sum(x['raw_status'] == 'disabled' for x in items),
            expired_users=sum(x['raw_status'] == 'expired' for x in items),
            total_used=round(sum(x['used_gb'] for x in items), 2),
            online_users=sum(1 for x in items if x['is_online']), csrf_api=session.get('csrf_api', ''))

    # ---- user actions ------------------------------------------------------------------------------
    @app.route(f'{P}/api/add_user', methods=['POST'])
    def add_user():
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        data = request.get_json(silent=True) or {}
        name = str(data.get('name', '')).strip()
        if not NAME_RE.fullmatch(name):
            return reply_error('نام باید ۳ تا ۳۲ حرف انگلیسی، عدد یا _ باشد')
        try:
            payload = amounts(data)
            payload.update(username=name, status='active', group_ids=groups(current()))
            backend.request('POST', '/api/user', current(), payload)
            store.log(f'کاربر «{name}» ساخته شد', 'info', actor=actor())
            return jsonify(status='success')
        except (BackendError, ValueError, TypeError, KeyError):
            return reply_error('ساخت کاربر ناموفق بود؛ وضعیت هسته و گروه‌ها را بررسی کن.', 502)

    @app.route(f'{P}/api/edit_user/<int:uid>', methods=['POST'])
    def edit_user(uid):
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        try:
            backend.request('PUT', f'/api/user/by-id/{uid}', current(), amounts(request.get_json(silent=True) or {}, True))
            store.log(f'کاربر #{uid} ویرایش شد', 'info', actor=actor())
            return jsonify(status='success')
        except (BackendError, ValueError, TypeError):
            return reply_error('ویرایش ناموفق بود.', 502)

    @app.route(f'{P}/api/delete_user/<int:uid>', methods=['POST'])
    def delete_user(uid):
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        try:
            backend.request('DELETE', f'/api/user/by-id/{uid}', current())
            store.log(f'کاربر #{uid} حذف شد', 'warn', actor=actor())
            return jsonify(status='success')
        except BackendError:
            return reply_error('حذف ناموفق بود.', 502)

    @app.route(f'{P}/api/reset_user/<int:uid>', methods=['POST'])
    def reset_user(uid):
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        try:
            backend.request('POST', f'/api/user/by-id/{uid}/reset', current())
            store.log(f'مصرف کاربر #{uid} صفر شد', 'info', actor=actor())
            return jsonify(status='success')
        except BackendError:
            return reply_error('بازنشانی ناموفق بود.', 502)

    @app.route(f'{P}/api/toggle_user/<int:uid>', methods=['POST'])
    def toggle_user(uid):
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        try:
            u = backend.request('GET', f'/api/user/by-id/{uid}', current())
            disable = str(u.get('status')) != 'disabled'
            backend.request('PUT', f'/api/user/by-id/{uid}/disabled', current(), {'disabled': disable})
            store.log(f'کاربر #{uid} ' + ('غیرفعال شد' if disable else 'فعال شد'), 'info', actor=actor())
            return jsonify(status='success')
        except BackendError:
            return reply_error('تغییر وضعیت ناموفق بود.', 502)

    @app.route(f'{P}/api/user_config/<int:uid>')
    def user_config(uid):
        if not current():
            return reply_error('unauthorized', 401)
        try:
            u = backend.request('GET', f'/api/user/by-id/{uid}', current())
            links = user_links(uid)
            conf = [{'title': 'Hex ' + str(i + 1), 'desc': link.split(':', 1)[0].upper(), 'config': link}
                    for i, link in enumerate(links)]
            if not conf:
                return reply_error('کانفیگی برای این کاربر یافت نشد؛ وضعیت کاربر و گروه‌های Hex را بررسی کن.', 409)
            return jsonify(status='success', configs=conf, sub=public_sub(u.get('subscription_url', '') or ''),
                           user={'name': u.get('username', ''), 'uuid': str(uid)})
        except BackendError as exc:
            # Only a safe HTTP status is ever shown: never tokens, URLs or config contents.
            match = re.fullmatch(r'PasarGuard HTTP error (\d{3})', str(exc))
            if match:
                app.logger.warning('config API request failed: HTTP %s', match.group(1))
                return reply_error('دریافت کانفیگ از هسته ناموفق بود (HTTP %s).' % match.group(1), 502)
            app.logger.warning('config API unavailable or returned unexpected response')
            return reply_error('ارتباط با هسته یا دریافت کانفیگ ناموفق بود.', 502)

    # ---- QR codes ------------------------------------------------------------------------------------
    def svg_response(svg):
        if not svg:
            return 'QR unavailable', 503
        return Response(svg, content_type='image/svg+xml; charset=utf-8')

    @app.route(f'{P}/qr/<int:uid>/qr/<int:index>.svg')
    def qr_config(uid, index):
        if not current():
            return 'unauthorized', 401
        try:
            links = user_links(uid)
        except BackendError:
            return 'not found', 404
        if index < 1 or index > len(links):
            return 'Config not found', 404
        return svg_response(qr_svg(links[index - 1]))

    @app.route(f'{P}/qr/<int:uid>/qr.svg')
    def qr_sub(uid):
        if not current():
            return 'unauthorized', 401
        try:
            u = backend.request('GET', f'/api/user/by-id/{uid}', current())
        except BackendError:
            return 'not found', 404
        link = public_sub(u.get('subscription_url', '') or '')
        return svg_response(qr_svg(link)) if link else ('not found', 404)

    # ---- live data: system, online users ---------------------------------------------------------
    @app.route(f'{P}/api/system')
    def api_system():
        if not current():
            return reply_error('unauthorized', 401)
        res = None
        try:
            res = backend.request('GET', '/api/system/resources', current())
        except BackendError:
            pass
        if not isinstance(res, dict) or not res.get('mem_total'):
            res = local_resources()
        try:
            load = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load = [0, 0, 0]

        def part(used, total):
            used, total = max(0, int(used or 0)), max(0, int(total or 0))
            return {'percent': round(min(100, used / total * 100), 1) if total else 0,
                    'used_gb': round(used / GB, 2), 'total_gb': round(total / GB, 2)}

        return jsonify(status='success',
                       cpu={'percent': round(float(res.get('cpu_usage') or 0), 1),
                            'cores': int(res.get('cpu_cores') or os.cpu_count() or 1), 'load': load},
                       ram=part(res.get('mem_used'), res.get('mem_total')),
                       disk=part(res.get('disk_used'), res.get('disk_total')),
                       uptime=int(res.get('uptime_seconds') or 0), host=socket.gethostname())

    @app.route(f'{P}/api/online_users')
    def api_online_users():
        if not current():
            return reply_error('unauthorized', 401)
        now = datetime.now(timezone.utc)
        since = (now - timedelta(seconds=online_window)).isoformat(timespec='seconds')
        try:
            found = backend.list_online_users(current(), since)
        except BackendError:
            return reply_error('وضعیت آنلاین از هسته دریافت نشد.', 502)
        out = []
        for u in found:
            seen = _parse_ts(u.get('online_at'))
            if seen is None or (now - seen).total_seconds() > online_window:
                continue
            m = map_user(u)
            out.append({'id': m['id'], 'name': m['name'], 'used_gb': m['used_gb'], 'quota_gb': m['quota_gb'],
                        'seconds_ago': max(0, int((now - seen).total_seconds()))})
        out.sort(key=lambda x: x['seconds_ago'])
        return jsonify(status='success', count=len(out), users=out)

    # ---- settings ----------------------------------------------------------------------------------
    def telegram_state():
        token = admin_id = ''
        enabled = False
        try:
            tg = (backend.request('GET', '/api/settings', current()) or {}).get('telegram') or {}
            raw = tg.get('token') or ''
            enabled = bool(tg.get('enable'))
            if raw:
                token = f'{raw.split(":", 1)[0]}:{"*" * 8}'
        except (BackendError, AttributeError):
            pass
        try:
            admin_id = str((backend.request('GET', '/api/admin', current()) or {}).get('telegram_id') or '')
        except (BackendError, AttributeError):
            pass
        return token, admin_id, enabled

    @app.route(f'{P}/settings')
    def settings():
        if not current():
            return need_login_page()
        token, admin_id, _ = telegram_state()
        return render_template(
            'settings.html', P=P, skin_css='glass-soft.css', current_username=session.get('username', ''),
            det_host=request.host.split(':')[0], det_port=443, det_tls=True,
            sub_port=store.get('sub_port', ''), sub_tls=store.get('sub_tls', ''),
            telegram_token=token, telegram_admin_id=admin_id, csrf_api=session.get('csrf_api', ''))

    @app.route(f'{P}/api/settings', methods=['POST'])
    def change_settings():
        if not valid_csrf():
            return reply_error('دسترسی غیرمجاز', 403)
        data = request.get_json(silent=True) or {}
        action = data.get('action')

        if action == 'security':
            username = session.get('username', '')
            if not username or str(data.get('username', '')).strip() != username:
                return reply_error('تغییر نام کاربری پشتیبانی نمی‌شود؛ فقط رمز را تغییر بده.', 400)
            password, previous = data.get('password', ''), data.get('current_password', '')
            if not isinstance(password, str) or not 8 <= len(password) <= 128:
                return reply_error('رمز جدید باید بین ۸ و ۱۲۸ نویسه باشد.', 400)
            key = client_key()
            if guard.retry_after(key):
                return reply_error('تلاش‌های ناموفق زیاد بود؛ کمی بعد دوباره امتحان کن.', 429)
            try:
                fresh = backend.authenticate(username, previous)
            except BackendError:
                guard.fail(key)
                store.log('تغییر رمز ناموفق (رمز فعلی اشتباه)', 'warn', actor=username)
                return reply_error('رمز فعلی یا ارتباط با هسته نامعتبر است؛ رمز جدید را بررسی کن.', 502)
            try:
                response = owner_backend._request('POST', '/hex/password', token=fresh,
                                                  json_body={'new_password': password})
                if not isinstance(response, dict) or not response.get('ok'):
                    return reply_error('تغییر رمز تأیید نشد.', 502)
            except BackendError:
                return reply_error('رمز فعلی یا ارتباط با هسته نامعتبر است؛ رمز جدید را بررسی کن.', 502)
            store.log('رمز مدیر تغییر کرد', 'warn', actor=username)
            with lock:
                tokens.pop(session.get('sid'), None)
            session.clear()
            return jsonify(status='success', message='رمز تغییر کرد. دوباره وارد شو.')

        if action == 'telegram':
            token = ''.join(str(data.get('telegram_token', '')).split())
            admin_id = ''.join(str(data.get('telegram_admin_id', '')).split())
            keep_old = bool(MASKED_TOKEN_RE.fullmatch(token))
            if token and not keep_old and not TOKEN_RE.fullmatch(token):
                return reply_error('قالب توکن درست نیست — باید شبیه 123456789:AA... باشد (از @BotFather)', 400)
            if admin_id and not (admin_id.isdigit() and len(admin_id) <= 18):
                return reply_error('آیدی عددی تلگرام باید فقط عدد باشد.', 400)
            try:
                tg = dict((backend.request('GET', '/api/settings', current()) or {}).get('telegram') or {})
                if keep_old:
                    token = tg.get('token') or ''
                tg.update(token=token or None, enable=bool(token), method='long-polling')
                backend.request('PUT', '/api/settings', current(), {'telegram': tg})
            except (BackendError, AttributeError):
                return reply_error('ذخیره تنظیمات ربات در هسته ناموفق بود.', 502)
            if admin_id:
                try:
                    who = urllib.parse.quote(session.get('username', ''), safe='')
                    backend.request('PUT', f'/api/admin/{who}', current(), {'telegram_id': int(admin_id)})
                except BackendError:
                    store.log('توکن ربات ذخیره شد ولی آیدی ادمین ثبت نشد', 'warn', actor=actor())
                    return reply_error('توکن ذخیره شد ولی ثبت آیدی ادمین در هسته ناموفق بود.', 502)
            store.log('ربات تلگرام ' + ('فعال شد' if token else 'غیرفعال شد'), 'info', actor=actor())
            return jsonify(status='success', message='تنظیمات ربات تلگرام ثبت شد'
                           + ('' if token else ' (ربات غیرفعال است)'))

        if action == 'endpoint':
            port = str(data.get('sub_port', '')).strip()
            tls = str(data.get('sub_tls', '')).strip().lower()
            if port and not (port.isdigit() and 0 < int(port) < 65536):
                return reply_error('پورت باید عددی بین ۱ و ۶۵۵۳۵ باشد', 400)
            if tls not in ('', '1', '0'):
                return reply_error('مقدار TLS نامعتبر است', 400)
            store.set('sub_port', port)
            store.set('sub_tls', tls)
            store.log('پورت/TLS لینک اشتراک تغییر کرد', 'info', actor=actor())
            return jsonify(status='success', message='تنظیمات پورت و TLS لینک ساب ذخیره شد')

        return reply_error('درخواست نامعتبر', 400)

    # ---- logs --------------------------------------------------------------------------------------------
    run_dir = os.getenv('HEX_RUN', '/run/hex')
    runtime_logs = {'access': [], 'error': [os.path.join(run_dir, 'nginx-error.log')]}

    def runtime_available(kind):
        return any(os.path.isfile(p) and os.path.getsize(p) > 0 for p in runtime_logs[kind])

    @app.route(f'{P}/logs')
    def logs_page():
        if not current():
            return need_login_page()
        t = store.totals()
        return render_template('logs.html', P=P, skin_css='glass-soft.css', total_events=t['total'],
                               warn_events=t['warn'], error_events=t['error'],
                               runtime={k: {'available': runtime_available(k)} for k in runtime_logs})

    @app.route(f'{P}/api/logs')
    def api_logs():
        if not current():
            return reply_error('unauthorized', 401)
        src = (request.args.get('src') or 'panel').lower()
        if src not in ('panel', 'access', 'error'):
            src = 'panel'
        try:
            limit = max(20, min(1000, int(request.args.get('limit', 200))))
        except ValueError:
            limit = 200
        query = (request.args.get('q') or '').strip().lower()
        entries, source, searched = [], '', []
        if src == 'panel':
            entries, source = store.entries(limit, query), 'hex-panel.sqlite3'
        else:
            searched = runtime_logs[src]
            for path in searched:
                lines = tail_lines(path, limit * 3)
                if lines is not None:
                    source = os.path.basename(path)
                    entries = [runtime_entry(x) for x in lines]
                    break
            if query:
                entries = [e for e in entries if query in e['message'].lower()]
            entries = entries[-limit:]
        counts = {'total': len(entries), 'error': sum(e['level'] == 'error' for e in entries),
                  'warn': sum(e['level'] == 'warn' for e in entries)}
        return jsonify(status='ok', src=src, source=source, available=bool(entries) or bool(source),
                       searched=searched, counts=counts, totals=store.totals(), entries=entries)

    # ---- self-check report ------------------------------------------------------------------------------
    def guard_status():
        try:
            with urllib.request.urlopen('http://127.0.0.1:8101/jx-status', timeout=2) as r:
                body = json.loads(r.read(200_000))
            bots = body.get('bots', body) if isinstance(body, dict) else {}
            return {name: bool(info.get('ok')) for name, info in bots.items() if isinstance(info, dict)}
        except (OSError, ValueError, AttributeError):
            return None

    @app.route(f'{P}/api/diag')
    def api_diag():
        if not current():
            return reply_error('unauthorized', 401)
        report = {'status': 'success', 'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                  'ports_listening': {'edge_nginx': port_open(8080), 'panel': port_open(8000),
                                      'hex_ui': port_open(8098), 'core_node': port_open(62050),
                                      'owner_service': port_open(8100), 'guard': port_open(8101),
                                      'config_ports': {str(p): port_open(p) for p in (10001, 10002, 10003, 10004, 10005)}}}
        try:
            stats = backend.request('GET', '/api/system', current()) or {}
            report['panel_api'] = {'reachable': True, 'version': stats.get('version'),
                                   'users': {k: stats.get(k) for k in ('total_user', 'active_users', 'online_users',
                                                                       'disabled_users', 'expired_users')}}
        except BackendError:
            report['panel_api'] = {'reachable': False}
        try:
            report['groups_ready'] = bool(groups(current()))
        except (BackendError, ValueError, TypeError, KeyError):
            report['groups_ready'] = False
        xray = os.getenv('XRAY_EXECUTABLE_PATH', '/usr/local/bin/xray')
        try:
            out = subprocess.run([xray, '-version'], capture_output=True, text=True, timeout=5).stdout
            report['xray_version'] = (out.splitlines() or [''])[0][:80]
        except (OSError, subprocess.SubprocessError):
            report['xray_version'] = ''
        nginx = shutil.which('nginx')
        report['nginx_test'] = ''
        if nginx:
            try:
                r = subprocess.run([nginx, '-t'], capture_output=True, text=True, timeout=10)
                report['nginx_test'] = ((r.stdout or '') + (r.stderr or '')).strip()[-300:]
            except (OSError, subprocess.SubprocessError) as exc:
                report['nginx_test'] = type(exc).__name__
        report['guard_bots'] = guard_status()
        token, admin_id, enabled = telegram_state()
        report['telegram'] = {'enabled': enabled, 'token_set': bool(token), 'admin_id_set': bool(admin_id)}
        report['sub_link'] = {'port': store.get('sub_port', '') or 'auto', 'tls': store.get('sub_tls', '') or 'auto'}
        return jsonify(report)

    # ---- backup / restore ---------------------------------------------------------------------------------------
    @app.route(f'{P}/api/backup/users')
    def backup_users():
        if not current():
            return reply_error('unauthorized', 401)
        try:
            found = fetch_users()
        except BackendError:
            return reply_error('دریافت کاربران از هسته ناموفق بود.', 502)
        rows = []
        for u in found:
            uid_text = vless_id(u)
            if not uid_text and u.get('id') is not None:
                try:
                    uid_text = vless_id(backend.request('GET', f'/api/user/by-id/{int(u["id"])}', current()))
                except (BackendError, ValueError, TypeError):
                    pass
            expire = _parse_ts(u.get('expire'))
            status = str(u.get('status') or '')
            rows.append({'name': str(u.get('username') or ''), 'uuid': uid_text,
                         'quota_gb': round(max(0, int(u.get('data_limit') or 0)) / GB, 4),
                         'used_bytes': max(0, int(u.get('used_traffic') or 0)),
                         'expire': int(expire.timestamp()) if expire else 0,
                         'created_at': str(u.get('created_at') or '')[:40],
                         'enabled': 0 if status == 'disabled' else 1, 'status': status})
        body = json.dumps({'format': 'hex-users', 'version': 2, 'exported_at': datetime.now().isoformat(),
                           'users': rows}, ensure_ascii=False, indent=2)
        store.log(f'بکاپ کاربران گرفته شد · {len(rows)} کاربر', 'info', actor=actor())
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        return Response(body, mimetype='application/json',
                        headers={'Content-Disposition': f'attachment; filename="hex-users-{stamp}.json"'})

    def restore_expire(item):
        """Absolute ``expire`` (v2 backups) or created_at + expire_days (v6 backups); 0 = no expiry."""
        if 'expire' in item:
            dt = _parse_ts(item.get('expire'))
            return int(dt.timestamp()) if dt else 0
        days = int(item.get('expire_days', 0) or 0)
        if days <= 0:
            return 0
        created = _parse_ts(item.get('created_at')) or datetime.now(timezone.utc)
        return int((created + timedelta(days=days)).timestamp())

    @app.route(f'{P}/api/restore/users', methods=['POST'])
    def restore_users():
        if not valid_csrf():
            return reply_error('unauthorized', 403)
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get('format') != 'hex-users' or not isinstance(data.get('users'), list):
            return reply_error('فایل بکاپ معتبر نیست / Invalid backup file', 400)
        if len(data['users']) > RESTORE_MAX_USERS:
            return reply_error(f'در هر بار حداکثر {RESTORE_MAX_USERS} کاربر؛ فایل را تکه‌تکه کن / Max {RESTORE_MAX_USERS} users per file', 400)
        token = current()
        try:
            existing = backend.list_all_users(token)
        except BackendError:
            return reply_error('دریافت کاربران فعلی از هسته ناموفق بود.', 502)
        by_uuid = {vless_id(u): u for u in existing if vless_id(u)}
        by_name = {str(u.get('username') or '').lower() for u in existing}
        gids = None
        added = updated = skipped = errors = 0
        for item in data['users']:
            if errors >= 3:                       # backend is down: stop instead of hanging on every row
                skipped += 1
                continue
            try:
                name = str(item['name']).strip()
                uid_text = str(uuidlib.UUID(str(item['uuid'])))
                quota = float(item.get('quota_gb', 0) or 0)
                if not NAME_RE.fullmatch(name) or not math.isfinite(quota) or quota < 0 or quota > 1_000_000:
                    raise ValueError('bad entry')
                limit, expire = int(quota * GB), restore_expire(item)
                enabled = bool(int(item.get('enabled', 1)))
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                skipped += 1
                continue
            try:
                if uid_text in by_uuid:
                    known = by_uuid[uid_text]
                    backend.request('PUT', f'/api/user/by-id/{int(known["id"])}', token,
                                    {'data_limit': limit, 'expire': expire})
                    if (str(known.get('status')) != 'disabled') != enabled:
                        backend.request('PUT', f'/api/user/by-id/{int(known["id"])}/disabled', token,
                                        {'disabled': not enabled})
                    updated += 1
                elif name.lower() in by_name:
                    skipped += 1
                else:
                    gids = gids or groups(token)
                    created = backend.request('POST', '/api/user', token, {
                        'username': name, 'status': 'active', 'data_limit': limit, 'expire': expire,
                        'group_ids': gids, 'proxy_settings': {'vless': {'id': uid_text}}})
                    by_name.add(name.lower())
                    if not enabled and isinstance(created, dict) and created.get('id') is not None:
                        backend.request('PUT', f'/api/user/by-id/{int(created["id"])}/disabled', token, {'disabled': True})
                    added += 1
                errors = 0
            except (BackendError, ValueError, TypeError, KeyError):
                errors += 1
                skipped += 1
        store.log(f'بازیابی کاربران · جدید {added} · به‌روزرسانی {updated} · ردشده {skipped}', 'warn', actor=actor())
        return jsonify(status='success' if (added or updated or not skipped) else 'error',
                       message=f'Restore done · added {added} · updated {updated} · skipped {skipped}'
                               ' (مصرف قبلی بازیابی نمی‌شود · usage is not restored)')

    # ---- everything else is a real 404 ----------------------------------------------------------------------------
    @app.route(f'{P}/<path:rest>', methods=['GET', 'POST', 'PUT', 'DELETE'])
    def not_found(rest):
        return 'not found', 404

    # ---- HEXLINE: the NIGHTLINE panel inside this UI (one login, one look) ----------------------------
    try:
        import nl_embed
        nl_embed.register(app, P, current, store)
    except Exception as exc:            # never take the HEX panel down because the second engine's page failed
        print('[hexline] NIGHTLINE page not available:', exc, flush=True)

    return app


if __name__ == '__main__':
    raise SystemExit('Use gunicorn with one worker and an HTTPS reverse proxy as documented.')
