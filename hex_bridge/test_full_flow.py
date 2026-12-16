"""End-to-end tests: Hex Flask app -> real HTTP client -> stateful fake PasarGuard server.

These exercise the real PasarGuardClient code (pagination, query strings, auth headers), not Python stubs.
"""
import json
import os
import re
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from pasarguard_client import BackendError, PasarGuardClient
from preview_app import create_app

GB = 1024 ** 3
TOKEN = 'mocktoken'


class FakePanel(BaseHTTPRequestHandler):
    state = None

    def log_message(self, *a):
        pass

    def reply(self, code, obj, raw=None, ctype='application/json'):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get('Content-Length', '0'))
        return self.rfile.read(n) if n else b''

    def authed(self):
        return self.headers.get('Authorization') == f'Bearer {TOKEN}'

    def handle_any(self, method):
        s = self.state
        url = urlsplit(self.path)
        path, qs = url.path, parse_qs(url.query)
        raw = self.body()
        if method == 'POST' and path == '/api/admin/token':
            return self.reply(200, {'access_token': TOKEN}) if raw == b'username=owner&password=secret' \
                else self.reply(401, {'detail': 'no'})
        if not self.authed():
            return self.reply(401, {'detail': 'auth'})
        data = json.loads(raw) if raw else {}
        s['calls'].append((method, path, data))
        if method == 'GET' and path == '/api/users':
            limit, offset = int(qs['limit'][0]), int(qs['offset'][0])
            users = sorted(s['users'].values(), key=lambda u: u['id'])
            if 'online_after' in qs:
                cut = datetime.fromisoformat(qs['online_after'][0])
                users = [u for u in users if u.get('online_at') and datetime.fromisoformat(u['online_at']) > cut]
            return self.reply(200, {'users': users[offset:offset + limit], 'total': len(users)})
        m = re.fullmatch(r'/api/user/by-id/(\d+)(/reset|/disabled)?', path)
        if m:
            uid, tail = int(m.group(1)), m.group(2)
            u = s['users'].get(uid)
            if not u:
                return self.reply(404, {'detail': 'nf'})
            if method == 'GET':
                return self.reply(200, u)
            if method == 'DELETE':
                s['users'].pop(uid)
                return self.reply(200, {})
            if method == 'POST' and tail == '/reset':
                u['used_traffic'] = 0
                return self.reply(200, u)
            if method == 'PUT' and tail == '/disabled':
                u['status'] = 'disabled' if data.get('disabled') else 'active'
                return self.reply(200, u)
            if method == 'PUT':
                u.update({k: data[k] for k in ('data_limit', 'expire') if k in data})
                return self.reply(200, u)
        if method == 'POST' and path == '/api/user':
            s['next_id'] += 1
            u = {'id': s['next_id'], 'username': data['username'], 'status': data.get('status', 'active'),
                 'data_limit': data.get('data_limit'), 'expire': data.get('expire'), 'used_traffic': 0,
                 'online_at': None, 'created_at': datetime.now(timezone.utc).isoformat(),
                 'proxy_settings': data.get('proxy_settings') or {'vless': {'id': str(uuid.uuid4())}},
                 'group_ids': data.get('group_ids'), 'subscription_url': f'/sub/tok{s["next_id"]}'}
            s['users'][u['id']] = u
            return self.reply(201, u)
        if method == 'GET' and path == '/api/groups':
            return self.reply(200, {'groups': [{'id': 1, 'name': '♛ Hex Royal'}, {'id': 2, 'name': '◆ Hex Prime'},
                                              {'id': 3, 'name': '◈ Hex Phantom'}]})
        m = re.fullmatch(r'/api/user/(\d+)/subscription/links', path)
        if method == 'GET' and m:
            return self.reply(200, None, raw=b'vless://abc@example.com:443?security=tls#a\ntrojan://p@example.com:443#b\n',
                              ctype='text/plain')
        if method == 'GET' and path == '/api/system/resources':
            return self.reply(200, {'version': '1.0', 'uptime_seconds': 3700, 'mem_total': 4 * GB, 'mem_used': GB,
                                    'disk_total': 100 * GB, 'disk_used': 25 * GB, 'cpu_cores': 4, 'cpu_usage': 12.5})
        if method == 'GET' and path == '/api/system':
            return self.reply(200, {'version': '1.0', 'total_user': len(s['users']), 'active_users': 1, 'online_users': 0})
        if path == '/api/settings':
            if method == 'PUT':
                s['settings'].update(data)
            return self.reply(200, s['settings'])
        if method == 'GET' and path == '/api/admin':
            return self.reply(200, {'username': 'owner', 'telegram_id': s['admin'].get('telegram_id')})
        if method == 'PUT' and path == '/api/admin/owner':
            s['admin'].update(data)
            return self.reply(200, {})
        return self.reply(404, {'detail': 'unknown ' + path})

    def do_GET(self):
        self.handle_any('GET')

    def do_POST(self):
        self.handle_any('POST')

    def do_PUT(self):
        self.handle_any('PUT')

    def do_DELETE(self):
        self.handle_any('DELETE')


def fresh_state(n=450):
    now = datetime.now(timezone.utc)
    users = {}
    for i in range(1, n + 1):
        users[i] = {'id': i, 'username': f'user_{i}', 'status': 'active', 'data_limit': 10 * GB,
                    'used_traffic': i * 1024 ** 2, 'expire': int((now + timedelta(days=30)).timestamp()),
                    'created_at': now.isoformat(), 'online_at': None,
                    'proxy_settings': {'vless': {'id': str(uuid.UUID(int=i))}}, 'subscription_url': f'/sub/tok{i}'}
    users[1]['online_at'] = (now - timedelta(seconds=20)).isoformat()
    users[2]['online_at'] = (now - timedelta(seconds=60)).isoformat()
    users[3]['online_at'] = (now - timedelta(hours=3)).isoformat()      # long ago: not online
    return {'users': users, 'next_id': n, 'calls': [], 'settings': {'telegram': {'enable': False, 'token': None}},
            'admin': {}}


class FullFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), FakePanel)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakePanel.state = fresh_state()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {k: os.environ.get(k) for k in ('HEX_SECRET_KEY', 'HEX_RUN', 'HEX_LOGIN_MAX')}
        os.environ['HEX_SECRET_KEY'] = 's' * 40
        os.environ['HEX_RUN'] = self.tmp.name
        os.environ['HEX_LOGIN_MAX'] = '3'
        self.backend = PasarGuardClient(f'http://127.0.0.1:{self.server.server_port}')
        self.app = create_app(self.backend, testing=True, data_dir=self.tmp.name)
        self.c = self.app.test_client()

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    # helpers
    def login(self, password='secret', xff='1.1.1.1'):
        html = self.c.get('/dash/login').data.decode()
        csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        return self.c.post('/dash/login', data={'username': 'owner', 'password': password, 'csrf': csrf},
                           headers={'X-Forwarded-For': xff})

    def csrf(self):
        with self.c.session_transaction() as s:
            return {'X-Hex-CSRF': s['csrf_api']}

    def signed_in(self):
        self.assertEqual(self.login().status_code, 302)
        return self.csrf()

    # ---- tests ----
    def test_client_pagination_reads_every_page(self):
        users = self.backend.list_all_users(TOKEN)
        self.assertEqual(len(users), 450)
        self.assertEqual(len({u['id'] for u in users}), 450)
        self.assertEqual(self.backend.list_users(TOKEN, limit=200, offset=400)[0]['id'], 401)

    def test_pages_show_all_users_not_just_100(self):
        self.signed_in()
        html = self.c.get('/dash/users').data.decode()
        self.assertIn('user_450', html)
        self.assertEqual(self.c.get('/dash/dashboard').status_code, 200)

    def test_online_users_and_flags(self):
        self.signed_in()
        d = self.c.get('/dash/api/online_users').get_json()
        self.assertEqual(d['status'], 'success')
        self.assertEqual(d['count'], 2)
        self.assertEqual([u['name'] for u in d['users']], ['user_1', 'user_2'])
        self.assertLess(d['users'][0]['seconds_ago'], 60)
        self.assertEqual(self.c.get('/dash/users').data.decode().count('user-avatar online'), 2)

    def test_system_stats_match_dashboard_contract(self):
        self.signed_in()
        d = self.c.get('/dash/api/system').get_json()
        self.assertEqual(d['status'], 'success')
        self.assertEqual((d['ram']['percent'], d['ram']['used_gb'], d['ram']['total_gb']), (25.0, 1.0, 4.0))
        self.assertEqual(d['disk']['percent'], 25.0)
        self.assertEqual((d['cpu']['percent'], d['cpu']['cores']), (12.5, 4))
        self.assertEqual(d['uptime'], 3700)
        self.assertEqual(len(d['cpu']['load']), 3)
        self.c.get('/dash/logout')
        self.assertEqual(self.c.get('/dash/api/system').status_code, 401)

    def test_backup_restore_round_trip(self):
        h = self.signed_in()
        r = self.c.get('/dash/api/backup/users')
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment', r.headers['Content-Disposition'])
        backup = json.loads(r.data)
        self.assertEqual((backup['format'], len(backup['users'])), ('hex-users', 450))
        self.assertEqual(backup['users'][4]['uuid'], str(uuid.UUID(int=5)))
        self.assertNotIn(TOKEN, r.data.decode())
        # lose one user, disable another in the backup, add a bad row and a name clash
        lost = backup['users'][9]
        FakePanel.state['users'].pop(10)
        backup['users'][19]['enabled'] = 0
        backup['users'].append({'name': 'x', 'uuid': 'not-a-uuid'})
        backup['users'].append({'name': 'user_1', 'uuid': str(uuid.uuid4()), 'quota_gb': 1})   # name taken
        small = {'format': 'hex-users', 'version': 2, 'users': [lost, backup['users'][19], backup['users'][-2],
                                                                  backup['users'][-1]]}
        self.assertEqual(self.c.post('/dash/api/restore/users', json=small).status_code, 403)   # CSRF
        r = self.c.post('/dash/api/restore/users', json=small, headers=h)
        self.assertEqual(r.status_code, 200)
        self.assertIn('added 1 · updated 1 · skipped 2', r.get_json()['message'])
        revived = next(u for u in FakePanel.state['users'].values() if u['username'] == lost['name'])
        self.assertEqual(revived['proxy_settings']['vless']['id'], lost['uuid'])        # same UUID kept
        self.assertEqual(revived['group_ids'], [1, 2])
        self.assertEqual(FakePanel.state['users'][20]['status'], 'disabled')
        self.assertEqual(self.c.post('/dash/api/restore/users', json={'format': 'nope'}, headers=h).status_code, 400)
        self.assertEqual(self.c.post('/dash/api/restore/users', data='x', headers=h).status_code, 400)

    def test_restore_accepts_old_v6_backup(self):
        h = self.signed_in()
        created = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        old = {'format': 'hex-users', 'version': 1, 'users': [
            {'name': 'legacy_one', 'uuid': str(uuid.uuid4()), 'quota_gb': 5, 'used_bytes': 123,
             'expire_days': 30, 'created_at': created, 'enabled': 1},
            {'name': 'legacy_off', 'uuid': str(uuid.uuid4()), 'quota_gb': 0, 'expire_days': 0, 'enabled': 0}]}
        r = self.c.post('/dash/api/restore/users', json=old, headers=h)
        self.assertEqual(r.status_code, 200, r.data)
        one = next(u for u in FakePanel.state['users'].values() if u['username'] == 'legacy_one')
        self.assertEqual(one['data_limit'], 5 * GB)
        days_left = (one['expire'] - datetime.now(timezone.utc).timestamp()) / 86400
        self.assertTrue(19 < days_left < 21, days_left)                                  # created_at + 30d
        off = next(u for u in FakePanel.state['users'].values() if u['username'] == 'legacy_off')
        self.assertEqual((off['data_limit'], off['expire'], off['status']), (0, 0, 'disabled'))

    def test_restore_limits(self):
        h = self.signed_in()
        big = {'format': 'hex-users', 'users': [{'name': 'a', 'uuid': 'x'}] * 1001}
        self.assertEqual(self.c.post('/dash/api/restore/users', json=big, headers=h).status_code, 400)

    def test_telegram_settings(self):
        h = self.signed_in()
        token = '123456789:' + 'A' * 35
        r = self.c.post('/dash/api/settings', json={'action': 'telegram', 'telegram_token': 'bad'}, headers=h)
        self.assertEqual(r.status_code, 400)
        r = self.c.post('/dash/api/settings', json={'action': 'telegram', 'telegram_token': token,
                                                    'telegram_admin_id': '584920184'}, headers=h)
        self.assertEqual(r.status_code, 200, r.data)
        tg = FakePanel.state['settings']['telegram']
        self.assertEqual((tg['token'], tg['enable'], tg['method']), (token, True, 'long-polling'))
        self.assertEqual(FakePanel.state['admin']['telegram_id'], 584920184)
        page = self.c.get('/dash/settings').data.decode()
        self.assertIn('123456789:********', page)
        self.assertNotIn(token, page)                      # the real token is never sent back to the browser
        self.assertIn('584920184', page)
        r = self.c.post('/dash/api/settings', json={'action': 'telegram', 'telegram_token': '123456789:********'}, headers=h)
        self.assertEqual(FakePanel.state['settings']['telegram']['token'], token)       # mask keeps the old one
        r = self.c.post('/dash/api/settings', json={'action': 'telegram', 'telegram_token': ''}, headers=h)
        self.assertFalse(FakePanel.state['settings']['telegram']['enable'])
        r = self.c.post('/dash/api/settings', json={'action': 'telegram', 'telegram_token': token,
                                                    'telegram_admin_id': '12ab'}, headers=h)
        self.assertEqual(r.status_code, 400)

    def test_subscription_endpoint_setting(self):
        h = self.signed_in()
        self.assertEqual(self.c.get('/dash/api/user_config/5').get_json()['sub'], 'https://localhost/sub/tok5')
        self.assertEqual(self.c.post('/dash/api/settings', json={'action': 'endpoint', 'sub_port': '99999'}, headers=h).status_code, 400)
        self.assertEqual(self.c.post('/dash/api/settings', json={'action': 'endpoint', 'sub_port': '8443', 'sub_tls': '1'}, headers=h).status_code, 200)
        self.assertEqual(self.c.get('/dash/api/user_config/5').get_json()['sub'], 'https://localhost:8443/sub/tok5')
        self.c.post('/dash/api/settings', json={'action': 'endpoint', 'sub_port': '80', 'sub_tls': '0'}, headers=h)
        self.assertEqual(self.c.get('/dash/api/user_config/5').get_json()['sub'], 'http://localhost/sub/tok5')
        self.assertIn('value="80"', self.c.get('/dash/settings').data.decode().split('id="sub_port"')[1][:80])

    def test_logs_audit_and_runtime(self):
        h = self.signed_in()
        self.c.post('/dash/api/delete_user/450', headers=h)
        self.c.post('/dash/api/add_user', json={'name': 'newbie', 'quota': 5, 'days': 30}, headers=h)
        d = self.c.get('/dash/api/logs?src=panel&limit=50').get_json()
        msgs = [e['message'] for e in d['entries']]
        self.assertTrue(any('ورود به پنل' in m for m in msgs))
        self.assertTrue(any('#450 حذف شد' in m for m in msgs))
        self.assertTrue(any('newbie' in m for m in msgs))
        self.assertGreaterEqual(d['totals']['total'], 3)
        self.assertGreaterEqual(d['totals']['warn'], 1)
        self.assertEqual(self.c.get('/dash/api/logs?src=panel&q=newbie').get_json()['counts']['total'], 1)
        self.assertNotIn('secret', json.dumps(d))
        # runtime source: nginx error log file
        self.assertEqual(self.c.get('/dash/api/logs?src=error').get_json()['entries'], [])
        with open(os.path.join(self.tmp.name, 'nginx-error.log'), 'w') as f:
            f.write('2026/12/03 10:00:00 [warn] 1#1: something odd\n2026/12/03 10:00:01 [error] 1#1: upstream failed\n')
        d = self.c.get('/dash/api/logs?src=error').get_json()
        self.assertEqual([e['level'] for e in d['entries']], ['warn', 'error'])
        self.assertEqual(d['entries'][1]['ts'], '2026-12-03T10:00:01')
        self.assertEqual(d['source'], 'nginx-error.log')
        page = self.c.get('/dash/logs')
        self.assertEqual(page.status_code, 200)
        d = self.c.get('/dash/api/logs?src=access').get_json()
        self.assertEqual((d['entries'], d['searched']), ([], []))

    def test_qr_codes(self):
        self.assertEqual(self.c.get('/dash/qr/5/qr/1.svg').status_code, 401)
        self.signed_in()
        r = self.c.get('/dash/qr/5/qr/1.svg')
        self.assertEqual((r.status_code, r.mimetype), (200, 'image/svg+xml'))
        self.assertTrue(r.data.startswith(b'<svg'))
        self.assertEqual(self.c.get('/dash/qr/5/qr/2.svg').status_code, 200)
        self.assertEqual(self.c.get('/dash/qr/5/qr/3.svg').status_code, 404)
        self.assertEqual(self.c.get('/dash/qr/5/qr/0.svg').status_code, 404)
        r = self.c.get('/dash/qr/5/qr.svg')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get('/dash/qr/99999/qr.svg').status_code, 404)

    def test_login_throttle(self):
        for _ in range(3):
            self.assertEqual(self.login('wrong', xff='9.9.9.9').status_code, 200)
        r = self.login('secret', xff='9.9.9.9')                     # right password, still blocked
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.login('secret', xff='8.8.8.8').status_code, 302)   # other client unaffected

    def test_diag_report_has_no_secrets(self):
        self.signed_in()
        r = self.c.get('/dash/api/diag')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d['panel_api']['reachable'])
        self.assertTrue(d['groups_ready'])
        self.assertIn('config_ports', d['ports_listening'])
        self.assertEqual(d['telegram'], {'enabled': False, 'token_set': False, 'admin_id_set': False})
        self.assertNotIn(TOKEN, r.data.decode())
        self.c.get('/dash/logout')
        self.assertEqual(self.c.get('/dash/api/diag').status_code, 401)

    def test_user_actions_hit_the_panel(self):
        h = self.signed_in()
        self.assertEqual(self.c.post('/dash/api/toggle_user/7', headers=h).status_code, 200)
        self.assertEqual(FakePanel.state['users'][7]['status'], 'disabled')
        self.c.post('/dash/api/toggle_user/7', headers=h)
        self.assertEqual(FakePanel.state['users'][7]['status'], 'active')
        self.c.post('/dash/api/reset_user/8', headers=h)
        self.assertEqual(FakePanel.state['users'][8]['used_traffic'], 0)
        self.c.post('/dash/api/edit_user/9', json={'quota_gb': 20, 'expire_days': 10}, headers=h)
        self.assertEqual(FakePanel.state['users'][9]['data_limit'], 20 * GB)
        self.assertEqual(self.c.post('/dash/api/delete_user/10', headers=h).status_code, 200)
        self.assertNotIn(10, FakePanel.state['users'])
        r = self.c.post('/dash/api/add_user', json={'name': 'bad name!', 'quota': 5, 'days': 30}, headers=h)
        self.assertEqual(r.status_code, 400)

    def test_hardening(self):
        h = self.signed_in()
        r = self.c.get('/dash/dashboard')
        for header in ('Referrer-Policy', 'Permissions-Policy', 'X-Robots-Tag', 'X-Frame-Options'):
            self.assertIn(header, r.headers)
        self.assertEqual(self.c.get('/dash/unknown-page').status_code, 404)
        self.assertEqual(self.c.post('/dash/api/add_user', data='x' * 20000, headers=h).status_code, 413)
        self.assertEqual(self.c.get('/dash/').status_code, 302)
        self.assertNotIn(TOKEN, r.headers.get('Set-Cookie', ''))

    def test_backend_down_is_reported_not_crashed(self):
        h = self.signed_in()
        dead = PasarGuardClient('http://127.0.0.1:1')
        app = create_app(dead, testing=True, data_dir=self.tmp.name)
        c = app.test_client()
        html = c.get('/dash/login').data.decode()
        csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        r = c.post('/dash/login', data={'username': 'owner', 'password': 'secret', 'csrf': csrf})
        self.assertEqual(r.status_code, 200)                                  # error message, no crash
        with self.assertRaises(BackendError):
            dead.list_all_users(TOKEN)


if __name__ == '__main__':
    unittest.main()
