import base64
from copy import deepcopy
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from autosign.app import create_app
from autosign.activity import deliver
from autosign.browser_runner import validate_browser_spec
from test_checkin_api import spec


class ActivityFlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.app = create_app({'TESTING':True,'DATA_DIR':temp.name,'ADMIN_PASSWORD':'fixture-test-password','ENCRYPTION_KEY':Fernet.generate_key().decode()})
        self.store = self.app.extensions['store']; self.client = self.app.test_client()
        self.client.get('/login')
        with self.client.session_transaction() as s:
            csrf = s['csrf']
        self.client.post('/login',data={'csrf_token':csrf,'password':'fixture-test-password'},follow_redirects=True)
        with self.client.session_transaction() as s:
            self.csrf = s['csrf']
        self.fields={'name':'示例 · 账号','enabled':False,'timezone':'Asia/Shanghai','daily_time':'08:00'}
        self.task=self.store.save_task(self.fields,spec())

    def finish(self, status, details=None, task=None):
        self.store.enqueue_manual(task or self.task); run, snapshot = self.store.claim_next()
        self.store.finish(run['id'],{'status':status,'ok':status in ('already_done','success'),'duration_ms':3,
                          'message':'本地测试结果。', **(details or {})},task_snapshot=snapshot)
        return run['id']

    def test_values_render_and_notices_deduplicate_mark_read_and_do_not_compare_new_account(self):
        self.finish('already_done',{'metrics':{'balance_after':0}})
        self.assertEqual(self.store.activity.unread(),1)
        self.finish('success',{'metrics':{'reward':'0.30','balance_before':'0','balance_after':'0.3'}})
        self.finish('already_done',{'metrics':{'balance_after':'0.3000'}})
        self.finish('needs_login'); self.finish('needs_login')
        self.assertEqual(self.store.activity.unread(),3)
        html=self.client.get('/').get_data(as_text=True)
        self.assertIn('本次收益',html);self.assertIn('+0.3',html)
        cfg = spec(); cfg['storage_state']['origins'][0]['localStorage'][0]['value']='new-account-fixture'
        self.store.save_task(self.fields,cfg,self.task)
        self.finish('already_done',{'metrics':{'balance_after':45}})
        self.assertEqual(self.store.activity.unread(),4)
        html=self.client.get('/notifications').get_data(as_text=True); self.assertIn('从 0 变为 0.3',html)
        self.client.post('/notifications/read',data={'csrf_token':self.csrf,'through':self.store.activity.inbox()[0]['id']})
        self.assertEqual(self.store.activity.unread(),0)

    def test_optional_push_keeps_secret_private_delivers_once_and_does_not_replay_on_unknown_result(self):
        url='https://hooks.example/private-notify-key'
        self.client.post('/notifications/webhook',data={'csrf_token':self.csrf,'webhook':url})
        self.finish('failed'); self.assertNotIn(url,self.client.get('/notifications').get_data(as_text=True))
        self.assertNotIn(url.encode(),self.store.path.read_bytes())
        with patch('autosign.activity.subprocess.run',return_value=Mock(returncode=1)) as send:
            self.store.activity.send_next(); self.store.activity.send_next()
            send.assert_called_once(); provider,config,body=json.loads(send.call_args.kwargs['input'])
            self.assertEqual(provider,'webhook'); self.assertEqual(config,{'url':url})
            self.assertEqual(set(body),{'kind','message','task_name','run_id'}); self.assertNotIn('fixture-access',json.dumps(body))
        self.assertEqual(self.store.activity.inbox()[0]['delivery'],'failed')
        with patch('autosign.site_adapters._fetch',return_value={'status_code':302}) as fetch:
            self.assertFalse(deliver(url,{})); self.assertFalse(fetch.call_args.kwargs['allow_private'])
            self.assertEqual(fetch.call_args.kwargs['allowed_requests'],{('POST',url)})

    def test_rejected_refresh_notice_uses_only_a_known_fixed_message(self):
        self.finish('needs_login',{'reason':'refresh_invalid','message':'fixture-private-token'})
        message=self.store.activity.inbox()[0]['message']
        self.assertIn('网站已拒绝此账号的刷新凭据',message)
        self.assertNotIn('fixture-private-token',message)
        self.finish('success')
        self.finish('needs_login',{'reason':'fixture-private-token','message':'fixture-private-token'})
        message=self.store.activity.inbox()[0]['message']
        self.assertIn('账号登录已过期',message); self.assertNotIn('fixture-private-token',message)

    def test_legacy_record_shows_amount_slots_and_balance_refresh_is_read_only(self):
        run_id=self.finish('already_done')
        html=self.client.get('/').get_data(as_text=True)
        self.assertIn('本次收益',html); self.assertIn('账号余额',html); self.assertIn('未读取',html)
        original=self.store.get_task(self.task); original_runs=self.store.recent_runs()
        with patch('autosign.browser_runner.run_browser',return_value={
            'ok':True,'message':'已读取当前余额，本次未签到。','metrics':{'balance_after':'12.5'}}) as runner:
            response=self.client.post(f'/tasks/{self.task}/balance',data={'csrf_token':self.csrf},follow_redirects=True)
        self.assertIn('12.5',response.get_data(as_text=True))
        self.assertTrue(runner.call_args.kwargs['read_balance'])
        self.assertEqual(self.store.get_task(self.task),original)
        self.assertEqual(self.store.recent_runs(),original_runs)
        self.assertIsNone(self.store.recent_runs()[0]['reward'])
        self.assertEqual(self.store.recent_runs()[0]['id'],run_id)
        self.assertEqual(self.client.post(f'/tasks/{self.task}/balance').status_code,400)
        self.assertEqual(self.app.test_client().post(f'/tasks/{self.task}/balance').status_code,302)
        changed=spec(); changed['storage_state']['origins'][0]['localStorage'][0]['value']='fixture-other-account'
        self.store.save_task(self.fields,changed,self.task)
        self.assertNotIn(self.task,self.store.account_balances())
        self.assertFalse(self.store.save_account_balance(original,{'ok':True,'metrics':{'balance_after':'90'}}))

    def test_failure_evidence_is_private_encrypted_expiring_and_not_public_static(self):
        cfg = spec('https://forum.example',checkin_template='page',failure_screenshot=True); self.store.save_task(self.fields,cfg,self.task)
        raw=b'\xff\xd8\xff'+b'fixture-image-contents'+b'\xff\xd9'; encoded=base64.b64encode(raw).decode()
        ids=[self.finish('failed',{'_image':encoded}) for _ in range(21)]
        self.assertIsNone(self.store.activity.image(ids[0])); path=f'/runs/{ids[-1]}/screenshot'
        self.assertEqual(self.app.test_client().get(path).status_code,302)
        response=self.client.get(path); self.assertEqual(response.mimetype,'image/jpeg'); self.assertEqual(response.data,raw)
        self.assertEqual(response.headers['Cache-Control'],'no-store'); self.assertNotIn(raw,self.store.path.read_bytes())
        self.assertIn(path,self.client.get('/').get_data(as_text=True))
        with self.store.connect() as db:
            db.execute("UPDATE run_images SET expires='2000' WHERE run_id=?",(ids[-1],))
        self.assertEqual(self.client.get(path).status_code,404)
        self.store.delete_task(self.task); self.assertIsNone(self.store.activity.image(ids[-2]))

    def test_probe_does_not_unlock_schedule_and_api_template_requires_no_button(self):
        cfg=spec('https://compatible.example',checkin_template='sub2api')
        form={'csrf_token':self.csrf,'name':'模板账号','start_url':cfg['start_url'],'checkin_template':'sub2api',
              'storage_state':json.dumps(cfg['storage_state']),'connection_method':'session'}
        res=self.client.post('/sites/custom/new',data=form); self.assertEqual(res.status_code,302)
        task=self.store.list_tasks()[0]; self.assertEqual(self.store.spec(task)['steps'],[])
        with patch('autosign.browser_runner.run_browser',return_value={'ok':True,'message':'账号验证完成'}) as runner:
            response=self.client.post(f"/tasks/{task['id']}/check-login",data={'csrf_token':self.csrf},follow_redirects=True)
        self.assertIn('账号验证完成',response.get_data(as_text=True)); self.assertTrue(runner.call_args.kwargs['probe'])
        self.assertFalse(self.store.verification(task['id'])['ready']); self.assertFalse(self.store.recent_runs())

    def test_verified_rotation_saved_on_error_and_old_snapshot_never_overwrites_a_new_account(self):
        state=deepcopy(spec()['storage_state']); state['origins'][0]['localStorage'][0]['value']='rotated-fixture'
        self.finish('failed',{'_renewed_state':state})
        current=self.store.get_task(self.task); self.assertEqual(self.store.spec(current)['storage_state'],state)
        self.store.enqueue_manual(self.task); run,snapshot=self.store.claim_next(); cfg=spec(); self.store.save_task(self.fields,cfg,self.task)
        self.store.finish(run['id'],{'status':'needs_login','message':'test','ok':False,'duration_ms':1,'_renewed_state':state},task_snapshot=snapshot)
        self.assertEqual(self.store.spec(self.store.get_task(self.task))['storage_state'],cfg['storage_state'])

    def test_reusable_rules_only_export_steps_and_markers_not_accounts_and_reject_fills(self):
        cfg=spec('https://forum.example',checkin_template='page',steps=[{'action':'click','selector':'#daily'}]); self.store.save_task(self.fields,cfg,self.task)
        res=self.client.post(f'/tasks/{self.task}/rule-templates',data={'csrf_token':self.csrf,'name':'论坛模板'}); self.assertEqual(res.status_code,201)
        url=res.json['url']; rules=self.client.get(url).json['rules']; self.assertEqual(rules['steps'][0]['selector'],'#daily')
        for sensitive in ('storage_state','allowed_hosts','start_url','token_login','fixture-access','forum.example'):
            self.assertNotIn(sensitive,json.dumps(rules))
        cfg['steps']=[{'action':'fill','selector':'#secret','value':'fixture-no-copy'}]
        self.store.save_task(self.fields,validate_browser_spec(cfg),self.task)
        res=self.client.post(f'/tasks/{self.task}/rule-templates',data={'csrf_token':self.csrf,'name':'含填写'}); self.assertEqual(res.status_code,400)
        self.assertNotIn('fixture-no-copy',res.get_data(as_text=True))
        self.assertEqual(self.client.post(url).status_code,400);self.client.post(url,data={'csrf_token':self.csrf});self.assertEqual(self.client.get(url).status_code,404)
