"""Account bindings used by the browser connector; never expose credentials."""
from copy import deepcopy
import json

from .browser_auth import origin
from .checkin_api import uses_api


def bound_account(spec):
    if not uses_api(spec):
        return None
    base = origin(spec['start_url'])
    try:
        local = next(item['localStorage'] for item in spec['storage_state']['origins'] if item['origin'] == base)
        raw = next(item['value'] for item in local if item['name'] == 'auth_user')
        user = json.loads(raw)
        account_id = user.get('id') if isinstance(user, dict) else None
        if type(account_id) is int and 0 < account_id <= 9007199254740991:
            return {'id': str(account_id), 'label': f'账号 ID {account_id}'}
    except (KeyError, StopIteration, TypeError, ValueError, RecursionError):
        pass
    return None


def repair_candidate(spec, state):
    account = bound_account(spec)
    if not account:
        raise ValueError('此网站尚无可核对的账号 ID，请返回连接页人工核对并保存。')
    candidate = deepcopy(spec)
    candidate['storage_state'] = deepcopy(state)
    base = origin(spec['start_url'])
    local = next((item['localStorage'] for item in candidate['storage_state']['origins']
                  if item['origin'] == base), None)
    if local is None:
        raise ValueError('新会话不包含原任务的网站来源，请重新连接。')
    # Bind the probe to the ORIGINAL account, never the uploaded auth_user hint.
    local[:] = [item for item in local if item['name'] != 'auth_user']
    local.append({'name': 'auth_user', 'value': json.dumps({'id': int(account['id'])})})
    return candidate
