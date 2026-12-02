"""Documented responses from a local, scripted provider; never use a real account."""
from copy import deepcopy
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from autosign.browser_runner import _child_main, run_browser, validate_browser_spec
from autosign.checkin_api import CHECKIN, PROFILE, REFRESH, amount, run_api, uses_api


def spec(base='https://xingchiapi.com', **options):
    return validate_browser_spec({'engine':'browser', 'site_id':'custom', 'start_url':base+'/dashboard',
        'allowed_hosts':[urlsplit(base).hostname], 'steps':[], 'auto_success':True,
        'storage_state':{'cookies':[], 'origins':[{'origin':base,'localStorage':[
            {'name':'auth_token','value':'fixture-access'}, {'name':'refresh_token','value':'fixture-refresh'},
            {'name':'auth_user','value':'{"id":19}'}]}]}, **options})


def ok(data):
    return {'status_code':200,'body':json.dumps({'code':0,'data':data})}


class ApiCheckinTests(unittest.TestCase):
    def exercise(self, *responses, task=None, probe=False):
        transport = Mock(side_effect=list(responses))
        result = run_api(task or spec(), transport=transport, probe=probe)
        calls = [(c.args[0],urlsplit(c.args[1]).path) for c in transport.call_args_list]
        self.assertLessEqual(calls.count(('POST',CHECKIN)), 1)
        return result, calls, transport

    def test_real_account_read_only_never_claims_or_rotates(self):
        for response, expected in ((ok({'id':19}),'success'), (ok({'id':20}),'needs_login'),
                                   (ok({'id':True}),'failed'), ({'status_code':401},'needs_login')):
            out, calls, _ = self.exercise(response, probe=True)
            self.assertEqual(out['status'],expected)
            self.assertEqual(calls,[('GET',PROFILE)])
            self.assertNotIn('_renewed_state',out)

    def test_read_balance_only_reads_profile_and_never_renews_or_claims(self):
        for response, status, expected in (
            (ok({'id':19,'balance':'0.0000'}),'success',{'balance_after':'0'}),
            (ok({'id':19,'balance':'18.25'}),'success',{'balance_after':'18.25'}),
            (ok({'id':19}),'success',{}),
            (ok({'id':20,'balance':'99'}),'needs_login',{}),
            ({'status_code':401},'needs_login',{}),
        ):
            transport=Mock(return_value=response)
            result=run_api(spec(),read_balance=True,transport=transport)
            self.assertEqual(result['status'],status)
            self.assertEqual(result.get('metrics',{}),expected)
            transport.assert_called_once()
            self.assertEqual((transport.call_args.args[0],urlsplit(transport.call_args.args[1]).path),('GET',PROFILE))
            self.assertNotIn('_renewed_state',result)

    def test_balance_read_crosses_the_process_boundary_as_a_read_only_operation(self):
        answer={'status':'success','reason':'balance_read','metrics':{'balance_after':'12.5'}}
        child=Mock(returncode=0); child.communicate.return_value=(json.dumps(answer).encode(),b''); child.poll.return_value=0
        with patch('autosign.browser_runner.subprocess.Popen',return_value=child):
            result=run_browser(spec(),read_balance=True)
        self.assertEqual(result['metrics'],{'balance_after':'12.5'})
        payload=json.loads(child.communicate.call_args.args[0])
        self.assertTrue(payload['probe']); self.assertTrue(payload['read_balance'])
        stdout=StringIO()
        with patch('sys.stdin',Mock(buffer=BytesIO(json.dumps(payload).encode()))), patch('sys.stdout',stdout), patch('autosign.checkin_api.run_api',return_value=answer) as api:
            _child_main()
        self.assertTrue(api.call_args.kwargs['read_balance'])
        self.assertEqual(json.loads(stdout.getvalue()),answer)

    def test_already_done_and_unavailable_never_write(self):
        for data,status in (({'enabled':True,'claimed_today':True},'already_done'),
                            ({'enabled':False,'claimed_today':False},'unsupported'),
                            ({'claimed_today':'false','enabled':True},'unsupported')):
            out,calls,_ = self.exercise(ok({'id':19,'balance':0}),ok(data))
            self.assertEqual(out['status'],status)
            self.assertEqual(calls,[('GET',PROFILE),('GET',CHECKIN)])
            if status=='already_done':
                self.assertEqual(out['metrics'],{'balance_before':'0','balance_after':'0'})

    def test_one_claim_records_actual_reward_separately_from_balance_delta(self):
        out,calls,_=self.exercise(ok({'id':19,'balance':'4.21'}),ok({'enabled':True,'claimed_today':False}),
                                  ok({'status':{'claimed_today':True},'amount':0.25}),ok({'id':19,'balance':'4.40'}))
        self.assertEqual(calls,[('GET',PROFILE),('GET',CHECKIN),('POST',CHECKIN),('GET',PROFILE)])
        self.assertEqual(out['status'],'success')
        self.assertEqual(out['metrics'],{'balance_before':'4.21','reward':'0.25','balance_after':'4.4'})

    def test_uncertain_claim_reconciles_with_reads_without_claim_replay(self):
        for ack,done,status in ((TimeoutError(),True,'already_done'),(TimeoutError(),False,'failed'),
                              ({'status_code':409,'body':'{"reason":"CHECKIN_ALREADY_CLAIMED"}'}, True,'already_done')):
            out,calls,_=self.exercise(ok({'id':19}),ok({'enabled':True,'claimed_today':False}),ack,
                                      ok({'enabled':True,'claimed_today':done}),ok({'id':19}))
            self.assertEqual(out['status'],status)
            self.assertEqual(calls.count(('GET',CHECKIN)),2)
            self.assertNotIn('reward',out.get('metrics',{}))

    def test_refresh_once_validate_same_identity_and_keep_verified_rotation_on_later_failure(self):
        task=spec(); original=deepcopy(task)
        new=ok({'access_token':'fixture-new','refresh_token':'fixture-rotated','expires_in':1800})
        out,calls,transport=self.exercise({'status_code':401},new,ok({'id':19}),{'status_code':503},task=task)
        self.assertEqual(out['status'],'failed'); self.assertEqual(calls,[('GET',PROFILE),('POST',REFRESH),('GET',PROFILE),('GET',CHECKIN)])
        self.assertNotIn('Authorization',transport.call_args_list[1].args[2]); self.assertEqual(json.loads(transport.call_args_list[1].args[3]),{'refresh_token':'fixture-refresh'})
        self.assertEqual(transport.call_args_list[2].args[2]['Authorization'],'Bearer fixture-new')
        self.assertIn('fixture-rotated',json.dumps(out.pop('_renewed_state'))); self.assertNotIn('fixture-',json.dumps(out)); self.assertEqual(original,task)
        for r in ({'status_code':401},ok({'id':20})):
            out,calls,_=self.exercise({'status_code':401},new,r)
            self.assertEqual(out['status'],'needs_login'); self.assertNotIn('_renewed_state',out)
            self.assertNotIn(('GET',CHECKIN),calls)

    def test_human_challenge_and_cross_origin_redirects_stop_before_writes(self):
        for response,expected in (({'status_code':403,'body':'verify you are human'},'needs_verification'),
                                   ({'status_code':401,'body':'{"reason":"TURNSTILE_REQUIRED"}'},'needs_verification'),
                                   ({'status_code':302,'headers':{'Location':'https://unrelated.example/daily'}},'unsupported')):
            out,calls,_=self.exercise(response)
            self.assertEqual(out['status'],expected);self.assertEqual(calls,[('GET',PROFILE)])

    def test_same_family_single_origin_and_no_guessed_hosts_or_amounts(self):
        base='https://compatible.example'; task=spec(base,checkin_template='sub2api')
        out,_,transport=self.exercise(ok({'id':19}),ok({'enabled':True,'claimed_today':True}),task=task)
        self.assertEqual(out['status'],'already_done');self.assertNotIn('metrics',out)
        self.assertTrue(all(urlsplit(c.args[1]).netloc=='compatible.example' for c in transport.call_args_list))
        for other in ('https://xingchiapi.com.example','https://sibling.xingchiapi.com','https://xingchiapi.com:8443','http://xingchiapi.com'):
            self.assertFalse(uses_api(spec(other)))
        task['storage_state']['origins'][0]['origin']='https://sibling.example'
        out,calls,_=self.exercise(task=task);self.assertEqual(out['status'],'needs_login');self.assertEqual(calls,[])
        for value in (True,'NaN','1e-999999999','Infinity','1e+9999999','12345678901234567890',{},None):
            self.assertIsNone(amount(value))

    def test_missing_account_binding_never_renews_into_an_unknown_account_or_switches_complex_tasks(self):
        task=spec(); local=task['storage_state']['origins'][0]['localStorage'];local.pop()
        out,calls,_=self.exercise({'status_code':401},task=task)
        self.assertEqual(out['status'],'needs_login');self.assertEqual(calls,[('GET',PROFILE)])
        out,_,_=self.exercise(ok({'id':19}),ok({'enabled':True,'claimed_today':True}),task=task)
        self.assertIn('auth_user',str(out['_renewed_state']))
        self.assertFalse(uses_api(spec(steps=[{'action':'click','selector':'#one'},{'action':'click','selector':'#two'}])))

    def test_expiry_between_profile_and_status_renews_once_never_replays_an_expired_claim(self):
        auth=ok({'id':19}); expired={'status_code':401}; fresh=ok({'access_token':'other','refresh_token':'newer'})
        out,calls,_=self.exercise(auth,expired,fresh,auth,ok({'enabled':True,'claimed_today':True}))
        self.assertEqual(out['status'],'already_done');self.assertEqual(calls.count(('POST',REFRESH)),1)
        out,calls,_=self.exercise(auth,ok({'enabled':True,'claimed_today':False}),expired)
        self.assertEqual(out['status'],'needs_login');self.assertNotIn(('POST',REFRESH),calls)

    def test_near_expiry_rotates_before_any_checkin_and_uses_verified_account_balance(self):
        task=spec()
        task['storage_state']['origins'][0]['localStorage'].append({'name':'token_expires_at','value':'10120000'})
        original=deepcopy(task)
        fresh=ok({'access_token':'fixture-new','refresh_token':'fixture-rotated','expires_in':86400})
        with patch('autosign.checkin_api.time.time',return_value=10000):
            out,calls,transport=self.exercise(ok({'id':19,'balance':5}),fresh,ok({'id':19,'balance':7}),
                ok({'enabled':True,'claimed_today':False}),ok({'status':{'claimed_today':True},'amount':3}),
                ok({'id':19,'balance':10}),task=task)
        self.assertEqual(out['status'],'success')
        self.assertEqual(calls,[('GET',PROFILE),('POST',REFRESH),('GET',PROFILE),('GET',CHECKIN),('POST',CHECKIN),('GET',PROFILE)])
        self.assertEqual(out['metrics'],{'balance_before':'7','reward':'3','balance_after':'10'})
        self.assertTrue(all(c.args[2]['Authorization']=='Bearer fixture-new' for c in transport.call_args_list[2:]))
        renewed={e['name']:e['value'] for e in out['_renewed_state']['origins'][0]['localStorage']}
        self.assertEqual(renewed['token_expires_at'],'96400000')
        self.assertEqual(task,original)

    def test_near_expiry_never_rotates_read_only_probes_or_missing_refresh_tokens(self):
        task=spec(); local=task['storage_state']['origins'][0]['localStorage']
        local.append({'name':'token_expires_at','value':'10001000'})
        with patch('autosign.checkin_api.time.time',return_value=10000):
            out,calls,_=self.exercise(ok({'id':19}),task=task,probe=True)
            self.assertEqual(out['status'],'success'); self.assertEqual(calls,[('GET',PROFILE)])
            transport=Mock(return_value=ok({'id':19,'balance':8}))
            self.assertEqual(run_api(task,read_balance=True,transport=transport)['status'],'success')
            transport.assert_called_once()
            local[:]=[e for e in local if e['name']!='refresh_token']
            out,calls,_=self.exercise(ok({'id':19}),ok({'enabled':True,'claimed_today':True}),task=task)
            self.assertEqual(out['status'],'already_done'); self.assertNotIn(('POST',REFRESH),calls)

    def test_far_or_invalid_expiry_metadata_does_not_force_rotation(self):
        for expiry in ('10120001','bad','-1','0','9'*17,'١٠٠٠١٠٠٠',None):
            with self.subTest(expiry=expiry), patch('autosign.checkin_api.time.time',return_value=10000):
                task=spec(); task['storage_state']['origins'][0]['localStorage'].append({'name':'token_expires_at','value':expiry})
                out,calls,_=self.exercise(ok({'id':19}),ok({'enabled':True,'claimed_today':True}),task=task)
                self.assertEqual(out['status'],'already_done'); self.assertNotIn(('POST',REFRESH),calls)

    def test_proactive_rotation_never_accepts_another_account_or_retries_refresh(self):
        task=spec(); task['storage_state']['origins'][0]['localStorage'].append({'name':'token_expires_at','value':'10001000'})
        fresh=ok({'access_token':'fixture-new','refresh_token':'fixture-rotated','expires_in':1})
        with patch('autosign.checkin_api.time.time',return_value=10000):
            out,calls,_=self.exercise(ok({'id':19}),fresh,ok({'id':20}),task=task)
            self.assertEqual(out,{'status':'needs_login','reason':'identity'})
            self.assertNotIn(('GET',CHECKIN),calls)
            out,calls,_=self.exercise({'status_code':401},fresh,ok({'id':19}),{'status_code':401},task=task)
            self.assertEqual(out['status'],'needs_login'); self.assertEqual(calls.count(('POST',REFRESH)),1)

    def test_rejected_refresh_has_a_safe_specific_reason_across_process_boundary(self):
        out,calls,_=self.exercise({'status_code':401},{'status_code':401,'body':'{"code":401,"reason":"REFRESH_TOKEN_INVALID"}'})
        self.assertEqual(out,{'status':'needs_login','reason':'refresh_invalid'})
        self.assertEqual(calls,[('GET',PROFILE),('POST',REFRESH)])
        child=Mock(returncode=0); child.communicate.return_value=(json.dumps(out).encode(),b''); child.poll.return_value=0
        with patch('autosign.browser_runner.subprocess.Popen',return_value=child):
            result=run_browser(spec())
        self.assertEqual(result['reason'],'refresh_invalid')
        self.assertIn('刷新凭据',result['message']); self.assertNotIn('_renewed_state',result)
