"""Browser-connected Sub2API check-in. Every request stays on the task's HTTPS origin."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import time
from urllib.parse import urlsplit

from .browser_auth import normalize_token, origin
from .site_adapters import _fetch, _response_parts, _verification_required

XINGCHI = {'https://xingchiapi.com', 'https://api.xingchiapi.com'}
PROFILE = '/api/v1/auth/me'
CHECKIN = '/api/v1/user/checkin'
REFRESH = '/api/v1/auth/refresh'
API_MESSAGES = {
    'identity': '网站返回的账号与已连接的账号不一致，请重新连接。',
    'refresh_invalid': '网站已拒绝此账号的刷新凭据，请重新连接；原会话可能已退出、撤销或过期。',
    'profile': '未能从网站确认当前账号，未执行签到。',
    'protocol': '网站没有返回兼容的签到状态，请核对模板或改用网页步骤。',
    'disabled': '该网站未开放每日签到。',
    'unknown_claim': '领取请求已发送，但未能确认结果。请到官网核对，本次不会再次领取。',
    'api_success': '网站接口已确认本次签到成功。',
    'api_done': '网站接口已确认今日已签到。',
    'login_ok': '网站已确认账号登录有效，本次未签到。',
    'page_login_ok': '网页已显示登录后的账号标记，本次未签到。',
    'login_unconfirmed': '没有找到能证明已登录的标记；请在规则中指定仅登录后可见的元素。',
    'balance_read': '已读取网站返回的当前账号余额，本次没有签到。',
    'balance_unavailable': '网站未返回可读取的余额，本次没有签到。',
}


def uses_api(spec):
    if spec.get('engine') != 'browser':
        return False
    template = spec.get('checkin_template', 'auto')
    if template == 'sub2api':
        return True
    if template != 'auto':
        return False
    try:
        page = urlsplit(spec['start_url'])
        known = bool(page.hostname) and origin(spec['start_url']) in XINGCHI
    except (ValueError, TypeError):
        return False
    steps = spec.get('steps', [])
    return (known and
            (page.path.rstrip('/') == '/dashboard' or
             (page.path == '/' and page.fragment.split('?')[0].rstrip('/') in ('/dashboard', '!/dashboard'))) and
            (not steps or (len(steps) == 1 and steps[0].get('action') == 'click')))


def amount(value):
    """Return bounded fixed-point text; a missing amount is distinct from zero."""
    if type(value) not in (int, float, str, Decimal) or len(str(value)) > 48:
        return None
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n.adjusted() >= 15 or n.as_tuple().exponent < -12:
            return None
        return '0' if not n else format(n.normalize(), 'f')
    except (InvalidOperation, ValueError, OverflowError):
        return None


def metrics(values):
    if not isinstance(values, dict):
        return {}
    return {k: n for k in ('reward', 'balance_before', 'balance_after')
            if (n := amount(values.get(k))) is not None and (k != 'reward' or not n.startswith('-'))}


class Problem(Exception):
    def __init__(self, status, reason=None):
        self.status, self.reason = status, reason


def run_api(spec, *, probe=False, read_balance=False, allow_private=False, transport=None):
    probe = probe or read_balance
    base = origin(spec['start_url'])
    if not uses_api(spec) or not base.startswith('https://') or urlsplit(base).port not in (None, 443):
        return {'status': 'unsupported', 'reason': 'protocol'}
    state = deepcopy(spec['storage_state'])
    local = next((item['localStorage'] for item in state['origins'] if item['origin'] == base), [])
    entries = {e['name']: e['value'] for e in local}
    try:
        saved_profile = json.loads(entries.get('auth_user', 'null'))
    except (ValueError, RecursionError):
        saved_profile = None
    known_id = saved_profile.get('id') if isinstance(saved_profile, dict) else None
    key = spec.get('token_login', {}).get('storage_key', 'auth_token')
    allowed = {(m, base + path) for m, path in [('GET', PROFILE), ('GET', CHECKIN), ('POST', CHECKIN), ('POST', REFRESH)]}
    changed = False
    refreshed = False
    values = {}

    def finish(status, reason=None):
        out = {'status': status}
        if status == 'unsupported' and reason is None:
            reason = 'protocol'
        if reason:
            out['reason'] = reason
        if (not probe or read_balance) and (reported := metrics(values)):
            out['metrics'] = reported
        if changed and not probe:
            out['_renewed_state'] = state
        return out

    def request(method, path, body=None):
        url = base + path
        headers = {'Accept': 'application/json'}
        if path != REFRESH:
            try:
                headers['Authorization'] = 'Bearer ' + normalize_token(entries.get(key))
            except ValueError:
                raise Problem('needs_login') from None
        if method == 'POST':
            headers['Content-Type'] = 'application/json'
        raw = json.dumps(body) if body is not None else ''
        try:
            response = transport(method, url, headers, raw) if transport else _fetch(
                method, url, headers, raw, allow_private=allow_private, allowed_requests=allowed)
            status, headers, text = _response_parts(response)
            if _verification_required(text):
                raise Problem('needs_verification')
            try:
                data = json.loads(text, parse_float=Decimal)
            except (ValueError, RecursionError):
                data = None
            code = data.get('code') if isinstance(data, dict) else None
            reason = data.get('reason') if isinstance(data, dict) else None
            challenges = ('CAPTCHA_REQUIRED', 'TURNSTILE_REQUIRED', 'VERIFICATION_REQUIRED', 'MFA_REQUIRED')
            if code in challenges or reason in challenges:
                raise Problem('needs_verification')
            if 300 <= status < 400:
                raise Problem('needs_login' if urlsplit(headers.get('location', '')).path.rstrip('/').endswith('/login') else 'unsupported')
            if status == 401 or (path == REFRESH and status == 400) or code in (401, 'UNAUTHORIZED', 'TOKEN_EXPIRED') or reason == 'TOKEN_EXPIRED':
                raise Problem('needs_login', 'refresh_invalid' if path == REFRESH else None)
            if status == 403:
                raise Problem('needs_verification')
            if path == CHECKIN and method == 'POST' and reason == 'CHECKIN_ALREADY_CLAIMED':
                raise Problem('already_done')
            if status == 404 or status == 405:
                raise Problem('unsupported', 'protocol')
            if not 200 <= status < 300 or type(code) is not int or code != 0 or not isinstance(data.get('data'), dict):
                raise Problem('failed', 'profile' if path == PROFILE else 'protocol')
            return data['data']
        except Problem:
            raise
        except Exception:
            raise Problem('failed', 'profile' if path == PROFILE else 'protocol') from None

    def profile():
        user = request('GET', PROFILE)
        if type(user.get('id')) is not int or user['id'] <= 0:
            raise Problem('failed', 'profile')
        if known_id is not None and (type(known_id) is not int or known_id != user['id']):
            raise Problem('needs_login', 'identity')
        return user

    def status_today():
        data = request('GET', CHECKIN)
        if type(data.get('enabled')) is not bool or type(data.get('claimed_today')) is not bool:
            raise Problem('unsupported', 'protocol')
        if not data['enabled']:
            raise Problem('unsupported', 'disabled')
        return data['claimed_today']

    def renew(exc):
        nonlocal changed, refreshed
        if (probe or refreshed or exc.status != 'needs_login' or exc.reason == 'identity'
                or not entries.get('refresh_token') or type(known_id) is not int or known_id <= 0):
            raise exc
        refreshed = True
        rotated = request('POST', REFRESH, {'refresh_token': normalize_token(entries['refresh_token'])})
        new = {key: normalize_token(rotated.get('access_token')), 'refresh_token': normalize_token(rotated.get('refresh_token'))}
        if type(rotated.get('expires_in')) is int and 0 < rotated['expires_in'] < 366 * 86400:
            new['token_expires_at'] = str(int(time.time() + rotated['expires_in']) * 1000)
        entries.update(new)
        user = profile()  # A rotated token must still belong to the same account.
        local[:] = [e for e in local if e['name'] not in new] + [{'name': k, 'value': v} for k, v in new.items()]
        changed = True
        return user

    try:
        try:
            user = profile()
        except Problem as exc:
            user = renew(exc)
        if probe:
            if read_balance:
                values['balance_after'] = user.get('balance')
                return finish('success', 'balance_read' if amount(user.get('balance')) is not None else 'balance_unavailable')
            return finish('success', 'login_ok')
        if known_id is None:
            known_id = user['id']
            entries['auth_user'] = json.dumps({'id': user['id']})
            local[:] = [e for e in local if e['name'] != 'auth_user']
            local.append({'name': 'auth_user', 'value': entries['auth_user']})
            changed = True
        # A daily token can expire between the read-only checks and the claim.
        # Rotate before entering that window: a submitted claim is never replayed.
        expires = entries.get('token_expires_at', '')
        if (not refreshed and entries.get('refresh_token') and isinstance(expires, str)
                and 0 < len(expires) <= 16 and expires.isascii() and expires.isdecimal()
                and 0 < int(expires) <= (time.time() + 120) * 1000):
            user = renew(Problem('needs_login'))
        values['balance_before'] = user.get('balance')
        try:
            done = status_today()
        except Problem as exc:
            user = renew(exc)  # Still read-only with respect to the reward.
            values['balance_before'] = user.get('balance')
            done = status_today()
        if done:
            values['balance_after'] = user.get('balance')
            return finish('already_done', 'api_done')
        # From here on the claim can have taken effect. Never replay the POST or fall back to clicking.
        try:
            claim = request('POST', CHECKIN)
            confirmed = isinstance(claim.get('status'), dict) and claim['status'].get('claimed_today') is True
            if not confirmed and not status_today():
                raise Problem('failed', 'unknown_claim')
            outcome = 'success'
            values['reward'] = claim.get('amount')
        except Problem as exc:
            if exc.status in ('needs_login', 'needs_verification', 'unsupported') or exc.reason == 'unknown_claim':
                raise
            try:
                checked = status_today()
            except Problem:
                checked = False
            if not checked:
                raise Problem('failed', 'unknown_claim') from None
            outcome = 'already_done'  # Confirmed today, but this request's reward cannot be attributed.
        try:
            after = profile()
            if after['id'] == user['id']:
                values['balance_after'] = after.get('balance')
        except Problem:
            pass  # A failed balance read cannot undo a confirmed claim.
        return finish(outcome, 'api_success' if outcome == 'success' else 'api_done')
    except Problem as exc:
        return finish(exc.status, exc.reason)
    except (TypeError, ValueError, RecursionError):
        return finish('needs_login')
