import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import signal
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from autosign.browser_runner import (
    _allowed_request, _browser_launch_options, _kill_browser_tree, _network_rules, _process_parents, _run_browser_in_process,
    run_browser, validate_browser_spec,
)


def sample(url='https://signin.example/checkin'):
    return {
        'engine': 'browser', 'site_id': 'custom', 'start_url': url,
        'allowed_hosts': ['signin.example'],
        'storage_state': {'cookies': [], 'origins': []},
        'steps': [{'action': 'click', 'selector': '#sign'}],
        'success_text': '签到成功', 'already_done_text': '今日已签到',
        'login_selector': '#login-required', 'verification_selector': '#verification-required',
    }


class ValidationTests(unittest.TestCase):
    def test_chatflows_receipt_parser_accepts_only_numeric_balance_or_explicit_reward_receipt(self):
        from autosign.browser_runner import _parse_page_amount
        self.assertEqual(_parse_page_amount('1,330.98'), '1330.98')
        self.assertEqual(_parse_page_amount('签到成功，已领取 +50 额度', reward=True), '50')
        self.assertEqual(_parse_page_amount('50'), '50')
        self.assertIsNone(_parse_page_amount('每天北京时间 12:00 可签到一次，免费领取 50 额度', reward=True))
        self.assertIsNone(_parse_page_amount('签到时间：2026/12/11 10:11:17', reward=True))
        self.assertIsNone(_parse_page_amount('签到成功，已领取 -50 额度', reward=True))

    def test_auto_success_allows_missing_site_specific_success_text(self):
        self.assertNotIn("auto_success", validate_browser_spec(sample()))
        spec = sample()
        spec["success_text"] = ""
        spec["auto_success"] = True
        normalized = validate_browser_spec(spec)
        self.assertEqual(normalized["success_text"], "")
        self.assertTrue(normalized["auto_success"])

        spec["auto_success"] = "yes"
        with self.assertRaises(ValueError):
            validate_browser_spec(spec)

    def test_new_site_ids_accept_browser_workflows_but_not_info_only_site(self):
        for site_id, url, host in (
            ("nodeseek", "https://www.nodeseek.com/board", "www.nodeseek.com"),
            ("hostloc", "https://hostloc.com/forum.php", "hostloc.com"),
        ):
            with self.subTest(site=site_id):
                spec = validate_browser_spec({
                    "engine": "browser", "site_id": site_id,
                    "start_url": url, "allowed_hosts": [host],
                    "storage_state": {"cookies": [], "origins": []},
                    "steps": [{"action": "click", "selector": "#checkin"}],
                    "success_text": "签到成功",
                })
                self.assertEqual(spec["site_id"], site_id)
        with self.assertRaises(ValueError):
            validate_browser_spec({
                "engine": "browser", "site_id": "linuxdo",
                "start_url": "https://linux.do/latest", "allowed_hosts": ["linux.do"],
                "storage_state": {"cookies": [], "origins": []},
                "steps": [], "success_text": "已访问",
            })

    def test_chromium_launch_explicitly_enables_sandbox(self):
        options = _browser_launch_options('MAP signin.example 93.184.216.34, MAP * ^NOTFOUND', 15000, '/usr/bin/chromium')
        self.assertIs(options['chromium_sandbox'], True)
        self.assertEqual(options['timeout'], 15000)
        self.assertEqual(options['executable_path'], '/usr/bin/chromium')
        self.assertIn('--host-resolver-rules=MAP signin.example 93.184.216.34, MAP * ^NOTFOUND', options['args'])

    def test_bundled_seccomp_profile_and_compose_security_are_restricted(self):
        project = Path(__file__).resolve().parents[1]
        profile_bytes = (project / 'seccomp_profile.json').read_bytes()
        self.assertEqual(hashlib.sha256(profile_bytes).hexdigest(), 'cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849')
        profile = json.loads(profile_bytes)
        self.assertEqual(profile['defaultAction'], 'SCMP_ACT_ERRNO')
        self.assertGreaterEqual(len(profile['syscalls']), 20)
        architectures = {entry['architecture'] for entry in profile['archMap']}
        self.assertIn('SCMP_ARCH_X86_64', architectures)
        self.assertIn('SCMP_ARCH_AARCH64', architectures)
        userns = next(rule for rule in profile['syscalls'] if rule.get('comment') == 'Allow create user namespaces')
        self.assertEqual(set(userns['names']), {'clone', 'setns', 'unshare'})
        self.assertEqual(userns['action'], 'SCMP_ACT_ALLOW')
        compose = (project / 'compose.yaml').read_text()
        dockerfile = (project / 'Dockerfile').read_text()
        self.assertIn('seccomp=${PWD}/seccomp_profile.json', compose)
        self.assertNotIn('seccomp:unconfined', compose)
        self.assertIn('COPY seccomp_profile.json /usr/share/autosign/seccomp_profile.json', dockerfile)
        self.assertIn('USER 10001:10001', dockerfile)
        self.assertNotIn('SYS_ADMIN', compose + dockerfile)
        self.assertNotIn('cap_add', compose + dockerfile)

    def test_timeout_cleanup_only_kills_groups_led_by_current_descendants(self):
        process = Mock(pid=100, returncode=None)
        process.poll.return_value = -9
        first = {100: 1, 101: 100, 200: 101, 201: 200, 300: 101, 400: 101, 900: 1}
        # PID 400 was a child at the first snapshot but was reused elsewhere.
        second = {**first, 400: 900}
        group_for = {100: 100, 101: 100, 200: 200, 201: 200, 300: 900, 400: 400}
        with patch('autosign.browser_runner._process_parents', side_effect=[first, second]), \
             patch('os.getpgid', side_effect=lambda pid: group_for[pid]), \
             patch('os.getpgrp', return_value=50), patch('os.killpg') as killpg:
            _kill_browser_tree(process)
        self.assertEqual(killpg.call_args_list[0].args, (100, signal.SIGSTOP))
        killed = {call.args[0] for call in killpg.call_args_list if call.args[1] == signal.SIGKILL}
        self.assertEqual(killed, {100, 200})
        self.assertEqual(killpg.call_args_list[-1].args, (100, signal.SIGKILL))

    def test_offline_normalization_and_cookie_scope(self):
        spec = sample()
        spec['storage_state']['cookies'] = [
            {'name': 'session', 'value': 'secret', 'domain': '.example', 'path': '/'},
            {'name': 'unrelated', 'value': 'do-not-import', 'domain': 'unrelated.invalid', 'path': '/'},
        ]
        with patch('socket.getaddrinfo', side_effect=AssertionError('validation queried DNS')):
            normalized = validate_browser_spec(spec)
        self.assertEqual(normalized['steps'][0]['timeout_ms'], 10000)
        self.assertEqual(len(normalized['storage_state']['cookies']), 1)
        self.assertEqual(normalized['storage_state']['cookies'][0]['name'], 'session')

    def test_chatflows_metric_defaults_are_scoped_to_the_exact_checkin_page(self):
        from autosign.browser_page_rules import known_metric_defaults
        for url in ('https://ai.chatflowsai.com/custom/daily-checkin',
                    'https://ai.chatflowsai.com/custom/daily-checkin/'):
            with self.subTest(url=url):
                self.assertEqual(known_metric_defaults(url),
                                 {'balance_selector': '#balance', 'reward_selector': '#msg'})
        for url in ('https://evil-ai.chatflowsai.com/custom/daily-checkin',
                    'https://ai.chatflowsai.com.evil.test/custom/daily-checkin',
                    'https://ai.chatflowsai.com/custom/other',
                    'https://ai.chatflowsai.com:8443/custom/daily-checkin',
                    'http://ai.chatflowsai.com/custom/daily-checkin'):
            with self.subTest(url=url):
                self.assertEqual(known_metric_defaults(url), {})
        spec = sample('https://ai.chatflowsai.com/custom/daily-checkin')
        spec.update(allowed_hosts=['ai.chatflowsai.com'], balance_selector='', reward_selector='')
        validated = validate_browser_spec(spec)
        self.assertEqual(validated['balance_selector'], '#balance')
        self.assertEqual(validated['reward_selector'], '#msg')
        spec.update(balance_selector='#my-balance', reward_selector='#my-reward')
        validated = validate_browser_spec(spec)
        self.assertEqual(validated['balance_selector'], '#my-balance')
        self.assertEqual(validated['reward_selector'], '#my-reward')

    def test_browser_start_url_supports_spa_fragment(self):
        spec = sample('https://signin.example/app#/daily')
        self.assertEqual(validate_browser_spec(spec)['start_url'], 'https://signin.example/app#/daily')

    def test_rejects_code_wildcards_missing_success_or_malformed_state(self):
        cases = []
        for key, value in [
            ('start_url', 'file:///etc/passwd'),
            ('allowed_hosts', ['*.example']),
            ('allowed_hosts', ['signin.example:8080']),
            ('success_text', ''),
            ('site_id', 'arbitrary-plugin'),
            ('steps', [{'action': 'eval', 'selector': 'body', 'value': 'process.exit()'}]),
            ('steps', [{'action': 'click', 'selector': '#sign', 'timeout_ms': True}]),
            ('storage_state', {'cookies': 'not-a-list'}),
            ('storage_state', {'cookies': [{'name': 'x', 'value': 'secret', 'domain': 'signin.example', 'secure': 'yes'}]}),
        ]:
            spec = sample()
            spec[key] = value
            cases.append(spec)
        for spec in cases:
            with self.subTest(field=next(k for k in spec if spec[k] != sample().get(k))):
                with self.assertRaises(ValueError):
                    validate_browser_spec(spec)

    def test_scope_blocks_other_hosts_protocols_credentials_and_ports(self):
        spec = validate_browser_spec(sample())
        self.assertTrue(_allowed_request('https://signin.example/api', spec))
        for url in ('https://evil.example/', 'http://127.0.0.1/', 'file:///etc/passwd',
                    'https://user:secret@signin.example/', 'https://signin.example:6379/'):
            self.assertFalse(_allowed_request(url, spec))

    def test_resolver_rules_pin_every_host_and_block_other_dns(self):
        spec = validate_browser_spec(sample())
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443))
        with patch('autosign.browser_runner._resolve', return_value=address) as resolver:
            rules = _network_rules(spec, False)
        self.assertEqual(rules, 'MAP signin.example 93.184.216.34, MAP * ^NOTFOUND')
        resolver.assert_called_once_with('signin.example', 443, False)


class MockWebsite(BaseHTTPRequestHandler):
    posts = 0
    leaks = 0
    loads = 0
    authorizations = []

    def do_GET(self):
        type(self).loads += 1
        type(self).authorizations.append((self.path, self.headers.get('Authorization')))
        if self.path == '/leak':
            type(self).leaks += 1
        if self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', f'http://localhost:{self.server.server_port}/leak')
            self.end_headers()
            return
        if self.path == '/expired-session':
            self.send_response(302)
            self.send_header('Location', '/auth/login?token=fixture-secret')
            self.end_headers()
            return
        if self.path == '/refresh-rejected':
            self.send_response(401)
            self.end_headers()
            return
        pages = {
            '/auth/login?token=fixture-secret': '<input type="email"><input type="password"><button id="sign" onclick="fetch(\'/api/sign\',{method:\'POST\'})">Sign In</button><p>今日已签到</p>',
            '/refreshing': '<script>history.replaceState(null,"","/#/login?token=fixture-secret");setTimeout(()=>location.replace("/checkin"),250)</script><input type="password">',
            '/account-proof': '<a href="/logout">退出登录</a><button id="sign" onclick="fetch(\'/api/sign\',{method:\'POST\'})">签到</button><script>fetch("/api/sign",{method:"POST"})</script>',
            '/public-guide': '<p>退出登录</p><input type="password" value="fixture-hidden"><p>今日已签到</p>',
            '/forum-reward': '''<span id="balance">1,210.50 积分</span><span id="reward"></span><p id="result"></p>
                <button id="sign" onclick="fetch('/api/sign',{method:'POST'}).then(()=>{balance.textContent='1,212 积分';reward.textContent='+1.50 积分';result.textContent='签到成功'})">签到</button>''',
            '/chatflows-reward': '''<span id="balance">1,280.98</span><span id="msg"></span>
                <button id="sign" onclick="fetch('/api/sign',{method:'POST'}).then(()=>{balance.textContent='1,330.98';msg.textContent='签到成功，已领取 +50 额度'})">签到领取 50 额度</button>''',
            '/chatflows-embedded': "<iframe src='/chatflows-reward'></iframe>",
            '/chatflows-already': '''<span id="balance">1,330.98</span><p>本轮已签到</p>
                <p id="msg">签到时间：2026/12/11 10:11:17</p>
                <p>每天北京时间 12:00 可签到一次，免费领取 50 额度。</p><button id="sign" disabled>已领取</button>''',
            '/spa-expired': '<script>history.replaceState(null,"","/#/login?token=fixture-secret")</script><input type="password">',
            '/login.php': '<input type="password"><p>今日已签到</p>',
            '/sign-expired': '<button id="sign" onclick="location.replace(\'/auth/login?token=fixture-secret\')">签到</button>',
            '/sign-unauthorized': '<button id="sign" onclick="location.replace(\'/unauthorized\')">签到</button>',
            '/settings-password': '<input type="password"><p>今日已签到</p>',
            '/hidden-login': '<iframe hidden src="/auth/login?token=fixture-secret"></iframe><p>今日已签到</p>',
            '/challenge-widget': '<iframe src="/challenge"></iframe><p>今日已签到</p>',
            '/unrelated-401': '<script>fetch("/refresh-rejected")</script><p>今日已签到</p>',
            '/iframe-401': '<iframe src="/unauthorized"></iframe><p>今日已签到</p>',
            '/challenge': '<title>Just a moment...</title><form id="challenge-form">Checking your browser</form><p>今日已签到</p>',
            '/login?workflow=1': '<input id="password" type="password"><button id="sign" onclick="location.replace(\'/checkin\')">Sign In</button>',
            '/login?workflow=rejected': '<input id="password" type="password"><button id="sign" onclick="fetch(\'/session-login\',{method:\'POST\'})">Sign In</button><p>今日已签到</p>',
            '/unauthorized': '<p>Authentication required</p><p>今日已签到</p>',
            '/embedded': "<h1>每日签到</h1><iframe src='/checkin'></iframe>",
            '/nested': "<iframe src='/embedded'></iframe>",
            '/delayed-frame': "<div id='slot'></div><script>setTimeout(()=>document.querySelector('#slot').innerHTML=\"<iframe src='/checkin'></iframe>\",250)</script>",
            '/srcdoc-frame': "<iframe srcdoc=\"<button id='sign' onclick=&quot;document.querySelector('p').textContent='签到成功'&quot;>签到</button><p></p>\"></iframe>",
            '/embedded-already': "<iframe src='/already'></iframe>",
            '/embedded-login': "<p>签到成功</p><iframe src='/login'></iframe>",
            '/embedded-verification': "<p>签到成功</p><iframe src='/verify'></iframe>",
            '/hidden-frame': "<div hidden><iframe src='/already'></iframe></div><button id='sign' onclick=\"fetch('/api/sign',{method:'POST'}).then(()=>document.querySelector('#result').textContent='签到成功')\">签到</button><p id='result'></p>",
            '/ambiguous-frames': "<iframe src='/checkin'></iframe><iframe src='/checkin'></iframe>",
            '/ambiguous-page-frame': "<button id='sign'>签到</button><iframe src='/checkin'></iframe>",
            '/missing-button': "<iframe src='/nothing'></iframe>",
            '/disabled-button': "<button id='sign' disabled>签到</button>",
            '/unconfirmed': "<button id='sign' onclick=\"fetch('/api/sign',{method:'POST'})\">签到</button>",
            '/blocked-frame': f"<iframe src='http://localhost:{self.server.server_port}/leak'></iframe>",
            '/hint-frames': f"<iframe src='/checkin'></iframe><iframe hidden src='/already'></iframe><iframe src='http://localhost:{self.server.server_port}/already'></iframe>",
            '/token-checkin': """<div id='login-required'>请登录</div><button id='sign' hidden>签到</button><p id='result'></p>
                <script>
                const token = localStorage.getItem('access_token') || localStorage.getItem('site_token');
                if (token === 'fixture-browser-token') {
                  document.querySelector('#login-required').remove();
                  const sign = document.querySelector('#sign'); sign.hidden = false;
                  sign.onclick = () => fetch('/api/token-sign', {method:'POST', headers:{Authorization:'Bearer '+token}})
                    .then(r => { if (r.ok) document.querySelector('#result').textContent='签到成功'; });
                }
                fetch('/public-asset').catch(()=>0);
                </script>""",
            '/checkin': "<button id='sign' onclick=\"fetch('/api/sign',{method:'POST'}).then(()=>document.querySelector('#result').textContent='签到成功')\">签到</button><p id='result'></p>",
            '/already': "<p>今日已签到</p><button id='sign' onclick=\"fetch('/api/sign',{method:'POST'})\">签到</button>",
            '/login': "<div id='login-required'>请登录</div><button id='sign'>签到</button>",
            '/verify': "<div id='verification-required'>请完成验证</div><button id='sign'>签到</button>",
            '/wordtrap': '<p>执行签到成功可以领取奖励，但这里尚未签到</p>',
            '/exfil': f"<script>fetch('http://localhost:{self.server.server_port}/leak').catch(()=>0)</script><p>签到成功</p>",
        }
        pages['/profile-token-checkin'] = pages['/token-checkin'].replace(
            "localStorage.getItem('access_token') || localStorage.getItem('site_token')",
            "JSON.parse(localStorage.getItem('auth_user') || '{}').id === 7 ? localStorage.getItem('auth_token') : null")
        pages['/challenge-403'] = pages['/challenge']
        body = ('<!doctype html><meta charset="utf-8">' + pages.get(self.path, '<p>页面</p>')).encode()
        self.send_response({'/challenge-403': 403, '/unauthorized': 401}.get(self.path, 200))
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        type(self).posts += 1
        type(self).authorizations.append((self.path, self.headers.get('Authorization')))
        body = b'{}'
        valid = self.path != '/api/token-sign' or self.headers.get('Authorization') == 'Bearer fixture-browser-token'
        self.send_response(200 if valid else 401)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Set-Cookie', 'rotated=fresh-session; Path=/; HttpOnly; SameSite=Lax')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _find_browser_executable():
    configured = os.environ.get('AUTOSIGN_BROWSER_EXECUTABLE')
    if configured and Path(configured).is_file():
        return configured
    try:
        from playwright.sync_api import sync_playwright
        # Discover the installed browser without opening a browser or downloading.
        with sync_playwright() as playwright:
            bundled = playwright.chromium.executable_path
        if Path(bundled).is_file():
            return bundled
    except (ImportError, OSError, RuntimeError):
        pass
    return '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'


CHROME = _find_browser_executable()


@unittest.skipUnless(Path(CHROME).is_file(), 'A local Chromium executable is needed for browser integration tests')
class BrowserIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), MockWebsite)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        MockWebsite.posts = MockWebsite.leaks = MockWebsite.loads = 0
        MockWebsite.authorizations = []
        self.env = patch.dict(os.environ, {'AUTOSIGN_BROWSER_EXECUTABLE': CHROME})
        self.env.start()
        self.addCleanup(self.env.stop)

    def spec(self, path):
        spec = sample(f'http://127.0.0.1:{self.server.server_port}{path}')
        spec['allowed_hosts'] = ['127.0.0.1']
        return spec

    def test_click_signs_once_and_refreshed_session_is_private_metadata(self):
        result = run_browser(self.spec('/checkin'), allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertTrue(result['ok'])
        self.assertEqual(MockWebsite.posts, 1)
        self.assertEqual(result['_storage_state']['cookies'][0]['value'], 'fresh-session')
        self.assertNotIn('fresh-session', result['message'])
        self.assertNotIn('/api/sign', result['message'])

    def test_token_local_storage_restores_login_without_global_authorization_headers(self):
        from autosign.browser_auth import token_storage_state
        for key in ('', 'site_token'):
            with self.subTest(key=key):
                MockWebsite.posts = 0
                MockWebsite.authorizations = []
                spec = self.spec('/token-checkin')
                spec['storage_state'], spec['token_login'] = token_storage_state('Bearer fixture-browser-token', spec['start_url'], key)
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], 'success', result)
                self.assertEqual(MockWebsite.posts, 1)
                self.assertIn(('/api/token-sign', 'Bearer fixture-browser-token'), MockWebsite.authorizations)
                self.assertIn(('/public-asset', None), MockWebsite.authorizations)
                self.assertIn(('/token-checkin', None), MockWebsite.authorizations)
                entries = result['_storage_state']['origins'][0]['localStorage']
                self.assertIn({'name': key or 'access_token', 'value': 'fixture-browser-token'}, entries)
                self.assertNotIn('fixture-browser-token', result['message'])

    def test_profile_bootstrap_produces_user_cache_required_by_browser_guard(self):
        from autosign.browser_auth import prepare_token_session, token_storage_state
        spec = self.spec('/profile-token-checkin')
        spec['storage_state'], spec['token_login'] = token_storage_state('fixture-browser-token', spec['start_url'], 'auth_token')
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'needs_login', result)
        self.assertEqual(MockWebsite.posts, 0)
        remote = dict(spec, start_url='https://api.xingchiapi.com/dashboard')
        remote['storage_state'], remote['token_login'] = token_storage_state('fixture-browser-token', remote['start_url'])
        state = prepare_token_session(remote, transport=lambda *_args: {
            'status_code': 200, 'body': json.dumps({'code': 0, 'data': {'id': 7, 'role': 'user'}})})
        state['origins'][0]['origin'] = f'http://127.0.0.1:{self.server.server_port}'
        spec['storage_state'] = state
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.posts, 1)
        self.assertNotIn('fixture-browser-token', result['message'])

    def test_already_done_does_not_click_again(self):
        result = run_browser(self.spec('/already'), allow_private=True)
        self.assertEqual(result['status'], 'already_done', result)
        self.assertTrue(result['ok'])
        self.assertEqual(MockWebsite.posts, 0)

    def test_embedded_nested_delayed_and_inline_frames_support_checkin(self):
        for path in ('/embedded', '/nested', '/delayed-frame', '/srcdoc-frame'):
            with self.subTest(path=path):
                MockWebsite.posts = 0
                result = run_browser(self.spec(path), allow_private=True)
                self.assertEqual(result['status'], 'success', result)
                self.assertEqual(MockWebsite.posts, 0 if path == '/srcdoc-frame' else 1)

    def test_embedded_auto_result_and_already_done_prevent_duplicate_click(self):
        for path, expected in (('/embedded', 'success'), ('/embedded-already', 'already_done')):
            with self.subTest(path=path):
                MockWebsite.posts = 0
                spec = self.spec(path)
                spec.update(success_text='', already_done_text='', auto_success=True)
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], expected, result)
                self.assertEqual(MockWebsite.posts, 1 if expected == 'success' else 0)

    def test_embedded_login_and_verification_override_outer_success(self):
        for path, status in (('/embedded-login', 'needs_login'), ('/embedded-verification', 'needs_verification')):
            with self.subTest(path=path):
                spec = self.spec(path)
                spec['auto_success'] = True
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], status, result)
                self.assertEqual(MockWebsite.posts, 0)

    def test_hidden_ancestor_frames_cannot_report_success_or_ambiguity(self):
        result = run_browser(self.spec('/hidden-frame'), allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.posts, 1)

    def test_extension_detects_same_origin_nested_frames_without_clicking_or_reading_other_origins(self):
        from playwright.sync_api import sync_playwright
        source = (Path(__file__).resolve().parents[1] / 'browser-extension/popup.js').read_text()
        hints_source = source[source.index('function pageHints('):source.index('\nasync function connectSession(')]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=CHROME, chromium_sandbox=True)
            try:
                page = browser.new_page()
                for path in ('/nested', '/hint-frames'):
                    with self.subTest(path=path):
                        page.goto(self.spec(path)['start_url'])
                        hints = page.evaluate('''async source => {
                          const chrome = {scripting: {executeScript: async ({func}) => [{result: func()}]}};
                          return await new Function('chrome', source + '; return pageHints({id: 7});')(chrome);
                        }''', hints_source)
                        self.assertEqual(hints['buttonTexts'], ['签到'])
                        self.assertEqual(hints['alreadyDoneTexts'], [])
                        self.assertNotIn('token=', json.dumps(hints))
                        self.assertEqual(MockWebsite.posts, 0)
            finally:
                browser.close()

    def test_ambiguous_buttons_across_frames_never_click(self):
        for path in ('/ambiguous-frames', '/ambiguous-page-frame'):
            with self.subTest(path=path):
                result = run_browser(self.spec(path), allow_private=True)
                self.assertEqual(result['status'], 'failed', result)
                self.assertIn('多个可见元素', result['message'])
                self.assertEqual(MockWebsite.posts, 0)

    def test_unlisted_frame_hosts_remain_blocked(self):
        spec = self.spec('/blocked-frame')
        spec['steps'][0]['timeout_ms'] = 500
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'failed', result)
        self.assertIn('没有找到可见', result['message'])
        self.assertEqual(MockWebsite.leaks, 0)
        self.assertEqual(MockWebsite.posts, 0)

    def test_failure_diagnostics_distinguish_missing_disabled_and_unconfirmed_steps(self):
        for path, message, posts in (('/missing-button', '没有找到可见', 0),
                                    ('/disabled-button', '等待时间内', 0),
                                    ('/unconfirmed', '未找到明确的签到成功', 1)):
            with self.subTest(path=path):
                MockWebsite.posts = 0
                spec = self.spec(path)
                spec['steps'][0]['timeout_ms'] = 500
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], 'failed', result)
                self.assertIn(message, result['message'])
                self.assertEqual(MockWebsite.posts, posts)

    def test_login_or_verification_stops_before_mutation(self):
        for path, status in [('/login', 'needs_login'), ('/verify', 'needs_verification')]:
            with self.subTest(status=status):
                result = run_browser(self.spec(path), allow_private=True)
                self.assertEqual(result['status'], status, result)
                self.assertFalse(result['ok'])
                self.assertEqual(MockWebsite.posts, 0)

    def test_generic_expired_sessions_and_challenges_override_success_and_never_click(self):
        for path, expected in (('/expired-session', 'needs_login'),
                               ('/spa-expired', 'needs_login'),
                               ('/login.php', 'needs_login'),
                               ('/unauthorized', 'needs_login'),
                               ('/challenge', 'needs_verification'),
                               ('/challenge-403', 'needs_verification')):
            with self.subTest(path=path):
                spec = self.spec(path)
                spec.update(login_selector='', verification_selector='', auto_success=True)
                spec['steps'][0]['timeout_ms'] = 500
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], expected, result)
                self.assertFalse(result['ok'])
                self.assertEqual(MockWebsite.posts, 0)
                self.assertNotIn('fixture-secret', json.dumps(result))
                self.assertNotIn('_storage_state', result)

    def test_login_redirect_after_click_is_not_reported_as_a_successful_checkin(self):
        for path in ('/sign-expired', '/sign-unauthorized'):
            with self.subTest(path=path):
                spec = self.spec(path)
                spec.update(login_selector='', verification_selector='')
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], 'needs_login', result)
                self.assertEqual(MockWebsite.posts, 0)
                self.assertNotIn('fixture-secret', json.dumps(result))

    def test_status_only_workflow_cannot_use_success_text_on_a_login_screen(self):
        spec = self.spec('/expired-session')
        spec.update(login_selector='', verification_selector='', steps=[],
                    success_text='今日已签到', already_done_text='')
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'needs_login', result)
        self.assertEqual(MockWebsite.posts, 0)

    def test_login_only_never_clicks_or_posts_and_public_help_text_is_not_proof(self):
        for path, expected in (('/account-proof','success'),('/public-guide','failed')):
            result = run_browser(self.spec(path), allow_private=True, probe=True)
            self.assertEqual(result['status'], expected, result)
            self.assertEqual(MockWebsite.posts, 0)
            self.assertNotIn('_storage_state', result)

    def test_opt_in_failure_screenshot_is_real_jpeg_and_success_never_captures(self):
        from autosign.evidence import image_bytes
        spec = self.spec('/missing-button'); spec['failure_screenshot'] = True
        spec['steps'][0]['timeout_ms'] = 500
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'],'failed')
        self.assertGreater(len(image_bytes(result.get('_image')) or b''), 500)
        spec = self.spec('/already'); spec['failure_screenshot'] = True
        self.assertNotIn('_image', run_browser(spec, allow_private=True))

    def test_forum_rule_can_read_only_designated_actual_reward_and_balance(self):
        spec = self.spec('/forum-reward')
        spec.update(balance_selector='#balance', reward_selector='#reward')
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(result['metrics'], {'balance_before':'1210.5','balance_after':'1212','reward':'1.5'})
        self.assertEqual(MockWebsite.posts, 1)
        spec = self.spec('/already'); spec.update(balance_selector='p', reward_selector='p')
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'already_done'); self.assertNotIn('metrics', result)

    def test_chatflows_receipt_provides_real_reward_and_balance_without_guessing_static_reward(self):
        spec = self.spec('/chatflows-embedded')
        spec.update(balance_selector='#balance', reward_selector='#msg', auto_success=True)
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(result['metrics'],
                         {'balance_before': '1280.98', 'balance_after': '1330.98', 'reward': '50'})
        self.assertEqual(MockWebsite.posts, 1)

    def test_already_done_chatflows_page_still_reads_balance_without_inventing_reward(self):
        spec = self.spec('/chatflows-already')
        spec.update(balance_selector='#balance', reward_selector='#msg', auto_success=True)
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'already_done', result)
        self.assertEqual(result['metrics'], {'balance_after': '1330.98'})
        self.assertEqual(MockWebsite.posts, 0)

    def test_inferred_login_allows_normal_refresh_before_declaring_session_expired(self):
        spec = self.spec('/refreshing')
        spec.update(login_selector='', verification_selector='')
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.posts, 1)

    def test_password_settings_hidden_login_and_unrelated_401_are_not_expired_sessions(self):
        for path in ('/settings-password#login', '/hidden-login', '/challenge-widget', '/unrelated-401', '/iframe-401'):
            with self.subTest(path=path):
                spec = self.spec(path)
                spec.update(login_selector='', verification_selector='')
                result = run_browser(spec, allow_private=True)
                self.assertEqual(result['status'], 'already_done', result)
                self.assertEqual(MockWebsite.posts, 0)

    def test_explicit_login_workflow_can_fill_and_submit_login_form(self):
        spec = self.spec('/login?workflow=1')
        spec.update(login_selector='', verification_selector='')
        spec['steps'] = [{'action': 'fill', 'selector': '#password', 'value': 'fixture-password'},
                         {'action': 'click', 'selector': '#sign'},
                         {'action': 'click', 'selector': '#sign'}]
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.posts, 1)

    def test_rejected_scripted_login_is_not_submitted_twice_or_treated_as_checked_in(self):
        spec = self.spec('/login?workflow=rejected')
        spec.update(login_selector='', verification_selector='')
        spec['steps'] = [{'action': 'fill', 'selector': '#password', 'value': 'fixture-password'},
                         {'action': 'click', 'selector': '#sign'},
                         {'action': 'click', 'selector': '#sign', 'timeout_ms': 500}]
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'needs_login', result)
        self.assertEqual(MockWebsite.posts, 1)
        self.assertNotIn('_storage_state', result)

    def test_exact_text_required_and_generic_sentence_is_not_success(self):
        spec = self.spec('/wordtrap')
        spec['steps'] = []
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'failed', result)

    def test_unlisted_hosts_blocked_for_resources_and_redirects(self):
        spec = self.spec('/exfil')
        spec['steps'] = []
        result = run_browser(spec, allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.leaks, 0)
        result = run_browser(self.spec('/redirect'), allow_private=True)
        self.assertEqual(result['status'], 'failed', result)
        self.assertEqual(MockWebsite.leaks, 0)

    def test_private_address_is_blocked_by_default(self):
        result = run_browser(self.spec('/checkin'))
        self.assertEqual(result['status'], 'failed', result)
        self.assertEqual(MockWebsite.posts, 0)

    def test_missing_browser_is_actionable_without_exposing_path(self):
        with patch.dict(os.environ, {'AUTOSIGN_BROWSER_EXECUTABLE': '/does-not-exist/secret-path'}):
            result = run_browser(self.spec('/checkin'), allow_private=True)
        self.assertEqual(result['status'], 'unsupported', result)
        self.assertIn('Playwright', result['message'])
        self.assertNotIn('secret-path', result['message'])

    def test_total_deadline_includes_browser_startup(self):
        started = time.monotonic()
        with patch('autosign.browser_runner.MAX_RUN_SECONDS', 0.15):
            result = run_browser(self.spec('/checkin'), allow_private=True)
        self.assertEqual(result['status'], 'failed', result)
        self.assertLess(time.monotonic() - started, 3)

    def test_total_deadline_stops_a_running_browser_workflow(self):
        spec = self.spec('/checkin')
        spec['steps'] = [{'action': 'wait', 'selector': '#never-present', 'timeout_ms': 30000}]
        unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
        tracked = set()

        def record_cleanup(process):
            parents = _process_parents()
            tracked.add(process.pid)
            while True:
                found = {pid for pid, parent in parents.items() if parent in tracked}
                if found <= tracked:
                    break
                tracked.update(found)
            _kill_browser_tree(process)

        started = time.monotonic()
        try:
            with patch('autosign.browser_runner.MAX_RUN_SECONDS', 2), \
                 patch('autosign.browser_runner._kill_browser_tree', side_effect=record_cleanup):
                result = run_browser(spec, allow_private=True)
            self.assertIsNone(unrelated.poll(), 'Unrelated process must remain alive')
        finally:
            unrelated.kill()
            unrelated.wait()
        self.assertEqual(result['status'], 'failed', result)
        self.assertGreater(MockWebsite.loads, 0, 'The browser should be active before termination')
        self.assertLess(time.monotonic() - started, 5)
        self.assertGreater(len(tracked), 2, 'The cleanup should include a real running browser tree')
        deadline = time.monotonic() + 1
        while tracked.intersection(_process_parents()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(tracked.intersection(_process_parents()), 'No task browser process should remain')

    def test_chromium_host_rule_really_pins_synthetic_dns_name(self):
        spec = self.spec('/checkin')
        spec['start_url'] = f'http://autosign-pin.test:{self.server.server_port}/checkin'
        spec['allowed_hosts'] = ['autosign-pin.test']
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 443))
        with patch('autosign.browser_runner._resolve', return_value=address):
            result = _run_browser_in_process(validate_browser_spec(spec), allow_private=True)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(MockWebsite.posts, 1)


if __name__ == '__main__':
    unittest.main()
