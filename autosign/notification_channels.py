"""Fixed notification protocols; credentials never appear in returned errors."""
import json
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .runner import _normalize_url


CHANNELS = {
    'pushplus': {'name': 'PushPlus · 微信', 'fields': [('token', 'Token')],
                 'url': 'https://www.pushplus.plus/',
                 'help': '用微信登录官网，按官网提示绑定接收微信，复制个人 Token。保存后发送测试通知，在微信里确认。'},
    'serverchan': {'name': 'Server酱 Turbo · 微信', 'fields': [('sendkey', 'SendKey（SCT 开头）')],
                   'url': 'https://sct.ftqq.com/',
                   'help': '登录 Server酱 Turbo，按官网提示绑定微信，复制 SCT 开头的 SendKey。本入口不使用 Server酱³ 的密钥。'},
    'wecom': {'name': '企业微信 · 群机器人', 'fields': [('url', '群机器人 Webhook 地址')],
              'url': 'https://developer.work.weixin.qq.com/document/path/91770',
              'help': '在企业微信群里添加群机器人，复制机器人的 Webhook 地址。消息发到该企业微信群，不会直接发到个人微信。'},
    'telegram': {'name': 'Telegram', 'fields': [('bot_token', 'Bot Token'), ('chat_id', 'Chat ID')],
                 'url': 'https://core.telegram.org/bots/features#botfather',
                 'help': '通过 BotFather 创建机器人，先给机器人发一条消息，再填入 Bot Token 和接收会话的 Chat ID。'},
    'webhook': {'name': '自定义 HTTPS Webhook', 'fields': [('url', 'HTTPS Webhook 地址')],
                'url': '', 'help': '供接受通用 JSON 的服务使用。微信推送请优先选择上面的专用渠道。'},
}


def webhook_url(value):
    try:
        url = _normalize_url(value)
        parsed = urlsplit(url)
        if parsed.scheme == 'https' and parsed.port in (None, 443):
            return url
    except (ValueError, TypeError):
        pass
    raise ValueError('请输入有效的公网 HTTPS Webhook 地址。')


def channel_config(provider, values, previous=None):
    if provider not in CHANNELS or not isinstance(values, dict):
        raise ValueError('请选择支持的通知渠道。')
    result = {}
    for key, label in CHANNELS[provider]['fields']:
        value = values.get(key, '')
        if not isinstance(value, str):
            raise ValueError('通知配置格式不正确。')
        value = value.strip() or (previous or {}).get(key, '')
        if not value:
            raise ValueError('请填写' + label + '。')
        if len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('通知配置包含无效字符或长度过长。')
        result[key] = value
    if provider in ('webhook', 'wecom'):
        result['url'] = webhook_url(result['url'])
    if provider == 'wecom':
        parsed = urlsplit(result['url'])
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.netloc != 'qyapi.weixin.qq.com' or parsed.path != '/cgi-bin/webhook/send'
                or parsed.fragment or set(query) != {'key'} or len(query['key']) != 1
                or not re.fullmatch(r'[A-Za-z0-9_-]{8,256}', query['key'][0])):
            raise ValueError('请填写企业微信群机器人的完整官方 Webhook 地址。')
    if provider == 'pushplus' and not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', result['token']):
        raise ValueError('PushPlus Token 格式不正确，请从官网复制。')
    if provider == 'serverchan' and not re.fullmatch(r'SCT[A-Za-z0-9_-]{5,256}', result['sendkey']):
        raise ValueError('请填写 Server酱 Turbo 的 SendKey（SCT 开头）。')
    if provider == 'telegram':
        if not re.fullmatch(r'[0-9]{5,20}:[A-Za-z0-9_-]{10,160}', result['bot_token']):
            raise ValueError('Telegram Bot Token 格式不正确。')
        if not re.fullmatch(r'-?[0-9]{1,20}|@[A-Za-z][A-Za-z0-9_]{4,63}', result['chat_id']):
            raise ValueError('Telegram Chat ID 格式不正确。')
    return result


def deliver_channel(provider, config, payload, transport=None):
    config = channel_config(provider, config)
    label = {'error': '签到异常', 'balance': '额度变化', 'success': '每日签到结果', 'test': '测试通知',
             'update': '系统更新结果', 'update_available': '发现新版本'}.get(payload.get('kind'), '签到提醒')
    title = '签到助手 · ' + label
    text = str(payload.get('task_name', ''))[:80] + '\n' + str(payload.get('message', ''))[:1200]
    if provider == 'pushplus':
        url = 'https://www.pushplus.plus/send'
        body = {'token': config['token'], 'title': title, 'content': text, 'template': 'txt', 'channel': 'wechat'}
    elif provider == 'serverchan':
        url = 'https://sctapi.ftqq.com/' + quote(config['sendkey'], safe='') + '.send'
        body = {'title': title, 'desp': text}
    elif provider == 'wecom':
        url = config['url']
        text = text.encode('utf-8')[:1800].decode('utf-8', errors='ignore')
        body = {'msgtype': 'text', 'text': {'content': title + '\n' + text}}
    elif provider == 'telegram':
        url = 'https://api.telegram.org/bot' + config['bot_token'] + '/sendMessage'
        body = {'chat_id': config['chat_id'], 'text': title + '\n' + text}
    else:
        url, body = config['url'], payload
    if transport is None:
        from .site_adapters import _fetch
        transport = _fetch
    content_type = 'application/x-www-form-urlencoded' if provider == 'serverchan' else 'application/json'
    encoded = urlencode(body) if provider == 'serverchan' else json.dumps(body, ensure_ascii=False)
    reply = transport('POST', url, {'Content-Type': content_type}, encoded,
                      allow_private=False, allowed_requests={('POST', url)})
    if not 200 <= reply.get('status_code', 0) < 300:
        return False
    if provider == 'webhook':
        return True
    try:
        data = json.loads(reply.get('body', ''))
        if not isinstance(data, dict):
            return False
        if provider == 'pushplus':
            return type(data.get('code')) is int and data['code'] == 200
        if provider == 'serverchan':
            return type(data.get('code')) is int and data['code'] == 0
        if provider == 'wecom':
            return type(data.get('errcode')) is int and data['errcode'] == 0
        return data.get('ok') is True
    except (ValueError, TypeError):
        return False
