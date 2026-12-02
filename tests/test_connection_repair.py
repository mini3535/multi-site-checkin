"""Repair existing tasks using fixture sessions; no live accounts or browser."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

import test_sites_app as fixtures
import test_checkin_api as api_fixtures
from autosign.checkin_api import PROFILE, run_api
from autosign.connection_identity import bound_account, repair_candidate
from autosign.session_pairing import SessionPairingManager


class RepairTests(unittest.TestCase):
    setUp = fixtures.SiteAppTests.setUp
    tearDown = fixtures.SiteAppTests.tearDown
    csrf = fixtures.SiteAppTests.csrf
    browser_fields = fixtures.SiteAppTests.browser_fields

    def seed(self, known=True):
        spec = api_fixtures.spec() if known else fixtures.browser_spec()
        task_id = self.store.save_task({'name': '原任务', 'daily_time': '09:25', 'timezone': 'Asia/Shanghai', 'enabled': False}, spec)
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET enabled=1,verified_revision=config_revision WHERE id=?', (task_id,))
        return self.store.get_task(task_id)

    def start(self, task):
        response = self.client.post(f"/tasks/{task['id']}/repair-connection", data={'csrf_token': self.csrf()})
        self.assertEqual(response.status_code, 200)
        pairing = response.get_json()
        self.assertNotIn('fixture-access', json.dumps(pairing))
        return pairing

    def complete(self, pairing, spec):
        return self.app.test_client().post('/api/browser-session-pairings/complete', json={
            'code': pairing['code'], 'page_url': spec['start_url'], 'storage_state': spec['storage_state']})

    def probe(self, official_id):
        def checked(candidate, **options):
            self.assertTrue(options['probe'])
            self.assertEqual(bound_account(candidate)['id'], '19', 'uploaded auth_user must not control expected identity')
            transport = Mock(return_value=api_fixtures.ok({'id': official_id}))
            result = run_api(candidate, probe=True, transport=transport)
            transport.assert_called_once()
            self.assertTrue(transport.call_args.args[1].endswith(PROFILE))
            return {**result, 'ok': result['status'] == 'success'}
        return checked

    def test_same_account_repair_preserves_rules_schedule_history_and_queues_once(self):
        task = self.seed()
        old = self.store.spec(task)
        pairing = self.start(task)
        self.assertEqual(pairing['expected_account']['id'], '19')
        replacement = deepcopy(old)
        replacement['storage_state']['origins'][0]['localStorage'][0]['value'] = 'new-access-fixture'
        replacement['storage_state']['origins'][0]['localStorage'][2]['value'] = '{"id":987}'
        with patch('autosign.browser_runner.run_browser', side_effect=self.probe(19)) as probe:
            completed = self.complete(pairing, replacement)
            self.assertEqual(completed.status_code, 201, completed.get_json())
            self.assertTrue(completed.get_json()['verification_queued'])
            replay = self.complete(pairing, old)
            self.assertTrue(replay.get_json()['task_updated'])
            probe.assert_called_once()
        updated = self.store.get_task(task['id'])
        self.assertFalse(updated['enabled'])
        self.assertIsNone(updated['verified_revision'])
        self.assertEqual(updated['config_revision'], task['config_revision'] + 1)
        for key in ['id', 'name', 'daily_time', 'timezone', 'next_run_at', 'created_at']:
            self.assertEqual(updated[key], task[key], key)
        new = self.store.spec(updated)
        self.assertEqual(bound_account(new)['id'], '19')
        self.assertEqual({k: v for k, v in new.items() if k != 'storage_state'},
                         {k: v for k, v in old.items() if k != 'storage_state'})
        self.assertEqual(len(self.store.recent_runs()), 1)
        self.assertEqual(self.store.recent_runs()[0]['config_revision'], updated['config_revision'])
        self.assertFalse(self.store.verification(task['id'])['ready'])
        self.assertEqual(self.client.post(f"/tasks/{task['id']}/schedule", data={
            'csrf_token': self.csrf(), 'daily_time': '09:25', 'timezone': 'Asia/Shanghai'}).status_code, 302)
        self.assertFalse(self.store.get_task(task['id'])['enabled'])
        run = self.store.recent_runs()[0]
        self.store.finish(run['id'], {'ok': True, 'status': 'already_done', 'message': 'fixture success', 'duration_ms': 1}, updated)
        page = self.client.get(f"/tasks/{task['id']}/verify").get_data(as_text=True)
        self.assertIn('恢复原来的每日计划', page)
        self.assertIn('09:25', page)

    def test_wrong_official_account_does_not_save_even_with_forged_auth_user(self):
        task = self.seed()
        pairing = self.start(task)
        with patch('autosign.browser_runner.run_browser', side_effect=self.probe(20)):
            response = self.complete(pairing, self.store.spec(task))
        self.assertEqual(response.status_code, 400)
        self.assertIn('其他账号', response.get_json()['error'])
        self.assertEqual(self.store.get_task(task['id']), task)
        self.assertEqual(self.store.recent_runs(), [])
        with patch('autosign.browser_runner.run_browser') as probe:
            self.complete(pairing, self.store.spec(task))
            probe.assert_not_called()

    def test_concurrent_completion_reports_processing_without_a_second_probe_or_run(self):
        task = self.seed()
        pairing = self.start(task)
        spec = self.store.spec(task)
        def check(*args, **kwargs):
            duplicate = self.complete(pairing, spec)
            self.assertEqual(duplicate.status_code, 202)
            self.assertEqual(duplicate.get_json()['status'], 'processing')
            self.assertNotIn('task_updated', duplicate.get_json())
            self.assertEqual(self.store.recent_runs(), [])
            return {'ok': True, 'status': 'success'}
        with patch('autosign.browser_runner.run_browser', side_effect=check) as probe:
            response = self.complete(pairing, spec)
            self.assertTrue(response.get_json()['task_updated'])
            probe.assert_called_once()
        self.assertEqual(len(self.store.recent_runs()), 1)

    def test_failed_profile_probe_never_replaces_original_session(self):
        task = self.seed()
        pairing = self.start(task)
        with patch('autosign.browser_runner.run_browser', return_value={'ok': False, 'status': 'failed', 'message': 'fixture-secret'}):
            response = self.complete(pairing, self.store.spec(task))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('fixture-secret', response.get_data(as_text=True))
        self.assertEqual(self.store.get_task(task['id']), task)

    def test_task_changes_deletion_and_session_rotation_during_probe_are_not_overwritten(self):
        for change in ['edit', 'delete', 'rotation', 'busy']:
            with self.subTest(change=change):
                task = self.seed()
                pairing = self.start(task)
                spec = self.store.spec(task)
                def concurrent(*args, **kwargs):
                    if change == 'delete': self.store.delete_task(task['id'])
                    elif change == 'busy': self.store.enqueue_manual(task['id'])
                    elif change == 'rotation':
                        state = deepcopy(spec['storage_state'])
                        state['origins'][0]['localStorage'][0]['value'] = 'rotated-fixture'
                        self.store.refresh_session(task, state)
                    else:
                        changed = dict(spec, auto_success=not spec.get('auto_success'))
                        self.store.save_task(task, changed, task['id'])
                    return {'ok': True, 'status': 'success'}
                with patch('autosign.browser_runner.run_browser', side_effect=concurrent):
                    response = self.complete(pairing, spec)
                self.assertEqual(response.status_code, 400, response.get_json())
                updated = self.store.get_task(task['id'])
                if change == 'delete': self.assertIsNone(updated)
                elif change == 'rotation': self.assertIn('rotated-fixture', json.dumps(self.store.spec(updated)))
                elif change == 'edit': self.assertEqual(updated['config_revision'], task['config_revision'] + 1)
                else: self.assertEqual(updated['sealed_spec'], task['sealed_spec'])

    def test_unknown_identity_requires_explicit_task_scoped_review_and_preserves_settings(self):
        task = self.seed(known=False)
        pairing = self.start(task)
        spec = self.store.spec(task)
        with patch('autosign.browser_runner.run_browser') as probe:
            response = self.complete(pairing, spec)
            probe.assert_not_called()
        result = response.get_json()
        self.assertTrue(result['review_required'])
        self.assertEqual(self.store.get_task(task['id']), task)
        status = self.client.get('/browser-session-pairings/' + pairing['id']).get_json()
        self.assertNotIn('verify_url', status)
        url = result['review_url']
        self.assertIn('确认原任务账号', self.client.get(url).get_data(as_text=True))
        rejected = self.client.post(url, data={'csrf_token': self.csrf()})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(self.store.get_task(task['id']), task)
        other = self.seed(known=False)
        foreign = url.replace('/tasks/' + str(task['id']) + '/', '/tasks/' + str(other['id']) + '/')
        self.assertEqual(self.client.post(foreign, data={'csrf_token': self.csrf(), 'confirm_identity_review': '1'}).status_code, 302)
        self.assertEqual(self.store.get_task(other['id']), other)
        saved = self.client.post(url, data={'csrf_token': self.csrf(), 'confirm_identity_review': '1'})
        self.assertEqual(saved.status_code, 302)
        updated = self.store.get_task(task['id'])
        self.assertFalse(updated['enabled'])
        self.assertEqual(self.store.spec(updated), spec)
        for key in ['name', 'daily_time', 'timezone', 'next_run_at']:
            self.assertEqual(updated[key], task[key])
        self.assertEqual(len(self.store.recent_runs()), 1)

    def test_logout_or_expiry_during_probe_cancels_repair(self):
        for discard in ['logout', 'expiry']:
            task = self.seed()
            pairing = self.start(task)
            def invalidate(*args, **kwargs):
                manager = self.app.extensions['session_pairings']
                if discard == 'logout': manager.discard_all()
                else: manager._items[pairing['id']]['expires_at'] = 0
                return {'ok': True, 'status': 'success'}
            with patch('autosign.browser_runner.run_browser', side_effect=invalidate):
                self.assertEqual(self.complete(pairing, self.store.spec(task)).status_code, 400)
            self.assertEqual(self.store.get_task(task['id']), task)

    def test_repair_requires_login_csrf_and_matching_target(self):
        task = self.seed()
        path = f"/tasks/{task['id']}/repair-connection"
        self.assertEqual(self.app.test_client().post(path).status_code, 302)
        self.assertEqual(self.client.post(path).status_code, 400)
        pairing = self.start(task)
        spec = api_fixtures.spec(base='https://other.example.com')
        self.assertEqual(self.complete(pairing, spec).status_code, 400)
        self.assertEqual(self.store.get_task(task['id']), task)

    def test_normal_edit_needs_confirmation_before_changing_known_account(self):
        task = self.seed()
        spec = self.store.spec(task)
        spec['storage_state']['origins'][0]['localStorage'][2]['value'] = '{"id":20}'
        data = self.browser_fields(start_url=spec['start_url'], allowed_hosts='xingchiapi.com',
                                   storage_state=json.dumps(spec['storage_state']), steps='[]')
        path = f"/tasks/{task['id']}/site-edit"
        self.assertEqual(self.client.post(path, data=data).status_code, 400)
        self.assertEqual(self.store.get_task(task['id']), task)
        data['confirm_account_change'] = '1'
        self.assertEqual(self.client.post(path, data=data).status_code, 302)
        self.assertEqual(bound_account(self.store.spec(self.store.get_task(task['id'])))['id'], '20')

    def test_request_marker_only_appears_on_authenticated_pages(self):
        self.assertIn(b'name="signin-assistant"', self.client.get('/sites').data)
        self.assertNotIn(b'name="signin-assistant"', self.app.test_client().get('/login').data)


class IdentityTests(unittest.TestCase):
    def test_worker_identity_failure_survives_the_parent_process_boundary(self):
        from autosign.browser_runner import run_browser
        child = Mock(returncode=0)
        child.communicate.return_value = (b'{"status":"needs_login","reason":"identity"}', b'')
        child.poll.return_value = 0
        with patch('autosign.browser_runner.subprocess.Popen', return_value=child):
            response = run_browser(api_fixtures.spec(), probe=True)
        self.assertFalse(response['ok'])
        self.assertEqual(response['reason'], 'identity')

    def test_only_positive_integer_api_identity_is_usable(self):
        spec = api_fixtures.spec()
        self.assertEqual(bound_account(spec)['id'], '19')
        for value in [None, True, '19', 0, -1, 2 ** 53]:
            spec['storage_state']['origins'][0]['localStorage'][2]['value'] = json.dumps({'id': value})
            self.assertIsNone(bound_account(spec))
        self.assertIsNone(bound_account(fixtures.browser_spec()))

    def test_candidate_pins_original_identity_without_mutating_either_input(self):
        spec = api_fixtures.spec()
        state = deepcopy(spec['storage_state'])
        state['origins'][0]['localStorage'][2]['value'] = '{"id":987}'
        before = deepcopy(state)
        candidate = repair_candidate(spec, state)
        self.assertEqual(bound_account(candidate)['id'], '19')
        self.assertEqual(state, before)
        self.assertEqual(spec, api_fixtures.spec())

    def test_repair_pairing_claims_once_and_expires_without_exposing_state(self):
        now = [0]
        manager = SessionPairingManager(clock=lambda: now[0])
        task = {'id': 4, 'config_revision': 7}
        spec = api_fixtures.spec()
        pairing = manager.create_repair('owner', task, spec)
        manager.complete(pairing['code'], spec['start_url'], spec['storage_state'])
        self.assertIsNotNone(manager.claim_repair(pairing['id'], pairing['code']))
        self.assertIsNone(manager.claim_repair(pairing['id'], pairing['code']))
        self.assertEqual(manager.status(pairing['id'], 'owner')['status'], 'processing')
        self.assertNotIn('fixture-access', json.dumps(manager.status(pairing['id'], 'owner')))
        self.assertEqual(manager.status(pairing['id'], 'other')['status'], 'expired')
        now[0] = 301
        self.assertIsNone(manager.repair_result(pairing['id'], pairing['code']))
