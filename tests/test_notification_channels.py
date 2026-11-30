"""Provider replies are simulated. These tests never send real notifications."""
import json
import unittest
from html.parser import HTMLParser
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from autosign.notification_channels import CHANNELS, channel_config, deliver_channel
from autosign.storage import Store
import test_activity as activity_tests


CONFIGS = {
    'pushplus': {'token':'fixture-pushplus-token'},
    'serverchan': {'sendkey':'SCTfixture-serverchan-key'},
    'wecom': {'url':'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fixture-wecom-key'},
    'telegram': {'bot_token':'123456789:fixture-telegram-bot-token', 'chat_id':'-100123456'},
    'webhook': {'url':'https://notify.example/private-hook'},
}


class TestControls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.controls = {}
        self.provider = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and 'data-notification-test' in attrs:
            self.provider = attrs['action'].split('/')[-2]
        elif tag == 'button' and self.provider:
            self.controls[self.provider] = attrs

    def handle_endtag(self, tag):
        if tag == 'form':
            self.provider = None


class ProtocolTests(unittest.TestCase):
    def test_protocols_encode_text_and_check_provider_result_not_just_http_200(self):
        success={'pushplus':{'code':200},'serverchan':{'code':0},'wecom':{'errcode':0},'telegram':{'ok':True},'webhook':{}}
        payload={'kind':'balance','task_name':'网站 · 主账号','message':'本次收益 +0.3，余额 9。','run_id':12}
        for provider, config in CONFIGS.items():
            transport=Mock(return_value={'status_code':200,'body':json.dumps(success[provider])})
            self.assertTrue(deliver_channel(provider,config,payload,transport))
            args=transport.call_args.args; options=transport.call_args.kwargs
            self.assertEqual(args[0],'POST'); self.assertEqual(options,{'allow_private':False,'allowed_requests':{('POST',args[1])}})
            body=({k:v[0] for k,v in parse_qs(args[3]).items()} if provider=='serverchan' else json.loads(args[3]))
            self.assertIn('主账号',json.dumps(body,ensure_ascii=False))
            if provider=='pushplus': self.assertEqual(body['channel'],'wechat'); self.assertEqual(body['token'],config['token'])
            if provider=='serverchan': self.assertEqual(set(body),{'title','desp'}); self.assertTrue(args[1].endswith('.send'))
            if provider=='wecom': self.assertEqual(body['msgtype'],'text')
            if provider=='telegram': self.assertNotIn('parse_mode',body); self.assertEqual(body['chat_id'],config['chat_id'])
            for code in (302,429,500):
                transport.return_value={'status_code':code,'body':json.dumps(success[provider])}
                self.assertFalse(deliver_channel(provider,config,payload,transport))
            if provider!='webhook':
                for data in ({'code':500,'errcode':1,'ok':False},[],None,{'code':False,'errcode':False}):
                    transport.return_value={'status_code':200,'body':json.dumps(data)}
                    self.assertFalse(deliver_channel(provider,config,payload,transport))

    def test_validate_destination_and_retain_existing_secrets_for_blank_inputs(self):
        for provider, config in CONFIGS.items():
            self.assertEqual(channel_config(provider,{},config),config)
        for provider, config in (
            ('wecom',{'url':'https://evil.example/cgi-bin/webhook/send?key=fixture-123456'}),
            ('wecom',{'url':'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fixture-123456&key=second-value'}),
            ('serverchan',{'sendkey':'sctp123t-not-supported'}),
            ('pushplus',{'token':'bad\nvalue'}),
            ('telegram',{'bot_token':'bad','chat_id':'1'}),
            ('telegram',{'bot_token':CONFIGS['telegram']['bot_token'],'chat_id':'../../target'}),
            ('webhook',{'url':'http://notify.example/not-https'}),
        ):
            with self.assertRaises(ValueError): channel_config(provider,config)


class NotificationFlowTests(unittest.TestCase):
    setUp = activity_tests.ActivityFlowTests.setUp
    finish = activity_tests.ActivityFlowTests.finish

    def test_channel_secrets_saved_encrypted_hidden_retained_and_removed_independently(self):
        for provider, config in CONFIGS.items():
            response=self.client.post('/notifications/channels/'+provider,data={'csrf_token':self.csrf,**config},follow_redirects=True)
            self.assertEqual(response.status_code,200)
            html=response.get_data(as_text=True)
            for value in config.values():
                self.assertNotIn(value,html); self.assertNotIn(value.encode(),self.store.path.read_bytes())
            self.client.post('/notifications/channels/'+provider,data={'csrf_token':self.csrf})
        self.assertEqual(sum(c['enabled'] for c in self.store.activity.channels()),5)
        self.client.post('/notifications/channels/wecom',data={'csrf_token':self.csrf,'remove':'1'})
        self.assertEqual(sum(c['enabled'] for c in self.store.activity.channels()),4)
        self.assertEqual(self.client.post('/notifications/channels/pushplus',data=CONFIGS['pushplus']).status_code,400)

    def test_one_test_targets_one_provider_not_all_and_is_rate_limited(self):
        for provider in ('pushplus','telegram'): self.store.activity.set_channel(provider,CONFIGS[provider])
        response=self.client.post('/notifications/channels/pushplus/test',data={'csrf_token':self.csrf},follow_redirects=True)
        self.assertIn('已加入推送队列',response.get_data(as_text=True))
        with patch('autosign.activity.subprocess.run',return_value=Mock(returncode=0)) as send:
            self.store.activity.send_next(); self.store.activity.send_next()
            send.assert_called_once(); provider,config,payload=json.loads(send.call_args.kwargs['input'])
            self.assertEqual(provider,'pushplus'); self.assertEqual(payload['kind'],'test'); self.assertEqual(config,CONFIGS[provider])
        self.assertEqual(self.store.activity.inbox()[0]['delivery'],'sent')
        self.assertFalse(self.store.recent_runs())
        with self.assertRaises(ValueError): self.store.activity.queue_test('pushplus')
        with self.assertRaises(ValueError): self.store.activity.queue_test('serverchan')

    def test_visible_test_controls_and_private_status_endpoint(self):
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])
        html = self.client.get('/notifications').get_data(as_text=True)
        self.assertIn('1 个已配置', html)
        self.assertNotIn('已连接', html)
        self.assertIn('data-notification-test', html)
        self.assertIn('发送测试通知', html)
        controls = TestControls(html).controls
        self.assertEqual(set(controls), set(CHANNELS))
        for provider, button in controls.items():
            self.assertEqual('disabled' in button, provider != 'pushplus')
            self.assertEqual(button['aria-describedby'], f'notify-{provider}-test-result')
        response = self.client.get('/notifications/channels/status')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        channels = {channel['provider']: channel for channel in response.json['channels']}
        self.assertEqual(channels['pushplus']['test_status'], 'untested')
        self.assertEqual(channels['pushplus']['test_label'], '待测试')
        self.assertEqual(channels['telegram']['test_status'], 'unconfigured')
        self.assertIn('保存配置后即可测试', channels['telegram']['test_message'])
        for channel in channels.values():
            self.assertEqual(set(channel), {'provider', 'enabled', 'test_id', 'test_status', 'test_label',
                                            'test_message', 'test_tone', 'test_time'})
        self.assertNotIn(CONFIGS['pushplus']['token'], response.get_data(as_text=True))
        self.assertEqual(self.app.test_client().get('/notifications/channels/status').status_code, 302)
        self.assertEqual(self.client.post('/notifications/channels/pushplus/test').status_code, 400)
        self.assertFalse(self.store.activity.inbox())

    def test_every_provider_can_be_configured_tested_and_disabled_independently(self):
        self.assertEqual(set(CONFIGS), set(CHANNELS))
        controls = TestControls(self.client.get('/notifications').get_data(as_text=True)).controls
        self.assertEqual(set(controls), set(CHANNELS))
        self.assertTrue(all('disabled' in button for button in controls.values()))
        for provider, config in CONFIGS.items():
            with self.subTest(provider=provider):
                url = '/notifications/channels/' + provider
                previous_tests = len(self.store.activity.inbox())
                response = self.client.post(url + '/test', data={'csrf_token': self.csrf}, follow_redirects=True)
                self.assertIn('请先保存这个渠道的配置', response.get_data(as_text=True))
                self.assertEqual(len(self.store.activity.inbox()), previous_tests)
                response = self.client.post(url, data={'csrf_token': self.csrf, **config}, follow_redirects=True)
                controls = TestControls(response.get_data(as_text=True)).controls
                self.assertNotIn('disabled', controls[provider])
                self.assertTrue(all('disabled' in button for key, button in controls.items() if key != provider))
                response = self.client.post(url + '/test', data={'csrf_token': self.csrf}, follow_redirects=True)
                self.assertIn('disabled', TestControls(response.get_data(as_text=True)).controls[provider])
                with patch('autosign.activity.subprocess.run', return_value=Mock(returncode=0)) as sender:
                    self.store.activity.send_next()
                    self.store.activity.send_next()
                    sender.assert_called_once()
                    sent_provider, sent_config, payload = json.loads(sender.call_args.kwargs['input'])
                self.assertEqual((sent_provider, sent_config), (provider, config))
                self.assertEqual(payload['kind'], 'test')
                self.assertEqual(len(self.store.activity.inbox()), previous_tests + 1)
                channels = {c['provider']: c for c in self.client.get('/notifications/channels/status').json['channels']}
                self.assertEqual(channels[provider]['test_status'], 'sent')
                self.assertTrue(all(c['test_status'] == 'unconfigured' for key, c in channels.items() if key != provider))
                response = self.client.post(url, data={'csrf_token': self.csrf, 'remove': '1'}, follow_redirects=True)
                self.assertIn('disabled', TestControls(response.get_data(as_text=True)).controls[provider])
        self.assertFalse(self.store.recent_runs())

    def test_test_progress_and_failure_show_without_claiming_recipient_received(self):
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])
        self.store.activity.queue_test('pushplus')

        def status():
            return next(channel for channel in self.client.get('/notifications/channels/status').json['channels']
                        if channel['provider'] == 'pushplus')

        self.assertEqual(status()['test_status'], 'pending')
        self.assertTrue(status()['test_time'])

        def send(*args, **kwargs):
            self.assertEqual(status()['test_status'], 'sending')
            return Mock(returncode=0)

        with patch('autosign.activity.subprocess.run', side_effect=send):
            self.store.activity.send_next()
        self.assertEqual(status()['test_status'], 'sent')
        self.assertEqual(status()['test_label'], '服务商已接受')
        self.assertIn('接收端确认', status()['test_message'])
        self.assertNotIn('已收到', status()['test_message'])
        self.store.activity.mark_seen(self.store.activity.inbox()[0]['id'])
        self.assertEqual(status()['test_status'], 'sent')
        # A newer failed test must replace a previously successful result.
        with self.store.connect() as db:
            db.execute("UPDATE notices SET created='2000-01-01T00:00:00+00:00' WHERE kind='test'")
        self.store.activity.queue_test('pushplus')
        with patch('autosign.activity.subprocess.run', side_effect=TimeoutError):
            self.store.activity.send_next()
        self.assertEqual(status()['test_status'], 'failed')
        self.assertIn('服务器网络', status()['test_message'])
        self.assertIn('发送未确认', self.client.get('/notifications').get_data(as_text=True))
        self.assertFalse(self.store.recent_runs())

    def test_only_tests_for_current_configuration_count_and_readding_never_reuses_success(self):
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])

        def status():
            return next(channel['test_status'] for channel in self.store.activity.channels()
                        if channel['provider'] == 'pushplus')

        # Routine delivery success is not a manual connection test.
        self.finish('failed')
        with patch('autosign.activity.subprocess.run', return_value=Mock(returncode=0)):
            self.store.activity.send_next()
        self.assertEqual(status(), 'untested')
        self.store.activity.queue_test('pushplus')
        with patch('autosign.activity.subprocess.run', return_value=Mock(returncode=0)):
            self.store.activity.send_next()
        self.assertEqual(status(), 'sent')
        self.store.activity.set_channel('pushplus', {})
        self.assertEqual(status(), 'sent')
        self.store.activity.set_channel('pushplus', {'token': 'different-fixture-token'})
        self.assertEqual(status(), 'untested')
        self.store.activity.set_channel('pushplus', {}, remove=True)
        self.assertEqual(status(), 'unconfigured')
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])
        self.assertEqual(status(), 'untested')
        self.assertIsNone(next(c['test_created'] for c in self.store.activity.channels() if c['provider'] == 'pushplus'))

    def test_failure_does_not_stop_other_channels_and_never_replays_unknown_result(self):
        for provider in ('pushplus','telegram'): self.store.activity.set_channel(provider,CONFIGS[provider])
        self.finish('failed')
        with patch('autosign.activity.subprocess.run',side_effect=[Mock(returncode=1),Mock(returncode=0)]) as send:
            for _ in range(3): self.store.activity.send_next()
            self.assertEqual(send.call_count,2)
        item=self.store.activity.inbox()[0]
        self.assertEqual(item['delivery'],'failed'); self.assertEqual({d['status'] for d in item['deliveries']},{'failed','sent'})
        self.finish('needs_login')
        self.store.activity.set_channel('pushplus',{'token':'new-fixture-pushplus-token'})
        with patch('autosign.activity.subprocess.run',return_value=Mock(returncode=0)) as send:
            for _ in range(3): self.store.activity.send_next()
            send.assert_called_once(); self.assertEqual(json.loads(send.call_args.kwargs['input'])[0],'telegram')

    def test_legacy_webhook_migrates_once_without_replaying_sent_notifications(self):
        url=CONFIGS['webhook']['url']
        self.finish('failed')
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO notice_config VALUES(1,?)',(self.store.cipher.encrypt(url.encode()),))
            db.execute("UPDATE notices SET delivery='pending'")
        store=Store(self.store.path.parent,self.app.config['ENCRYPTION_KEY'])
        self.assertTrue(store.activity.has_webhook())
        with patch('autosign.activity.subprocess.run',return_value=Mock(returncode=0)) as send:
            store.activity.send_next(); store.activity.send_next(); send.assert_called_once()
        store=Store(self.store.path.parent,self.app.config['ENCRYPTION_KEY'])
        with patch('autosign.activity.subprocess.run') as send:
            store.activity.send_next(); send.assert_not_called()
        store.activity.set_webhook(None)
        store=Store(self.store.path.parent,self.app.config['ENCRYPTION_KEY'])
        self.assertFalse(store.activity.has_webhook())
