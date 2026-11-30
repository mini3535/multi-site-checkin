"""Daily results, observed quotas and updater events; all deliveries are mocked."""
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from autosign.storage import Store
from autosign.worker import Worker
import test_activity as activity_tests
from test_checkin_api import spec
from test_notification_channels import CONFIGS


OLD, NEW = 'a' * 40, 'b' * 40


class NotificationEventTests(unittest.TestCase):
    setUp = activity_tests.ActivityFlowTests.setUp
    finish = activity_tests.ActivityFlowTests.finish

    def test_daily_success_contains_reward_zero_balance_time_and_never_duplicates_on_finish_replay(self):
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])
        result = {'status': 'success', 'ok': True, 'message': 'fixture', 'duration_ms': 1,
                  'metrics': {'reward': '0', 'balance_before': '2', 'balance_after': '0'}}
        run_id = self.finish('success', result)
        self.store.finish(run_id, result)
        notices = self.store.activity.inbox()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['kind'], 'success')
        for text in ('签到成功', '本次收益 +0', '当前额度/余额 0', '签到时间', '从 2 变为 0'):
            self.assertIn(text, notices[0]['message'])
        with patch('autosign.activity.subprocess.run', return_value=Mock(returncode=0)) as send:
            self.store.activity.send_next()
            payload = json.loads(send.call_args.kwargs['input'])[2]
        self.assertIn('当前额度/余额 0', payload['message'])
        self.assertNotIn('fixture-access', json.dumps(payload))

    def test_already_done_reminds_once_per_task_local_day_and_survives_restart(self):
        first = datetime(2026, 11, 30, 15, 59, tzinfo=timezone.utc)
        next_day = datetime(2026, 11, 30, 16, 1, tzinfo=timezone.utc)
        with patch('autosign.schedule.utcnow', return_value=first):
            self.finish('already_done', {'metrics': {'balance_after': '12.5', 'reward': '9'}})
            self.finish('already_done', {'metrics': {'balance_after': '12.5000'}})
            self.finish('success', {'metrics': {'balance_after': '12.5'}})
        self.assertEqual(len(self.store.activity.inbox()), 1)
        message = self.store.activity.inbox()[0]['message']
        self.assertIn('本次未重复领取', message)
        self.assertNotIn('本次收益 +9', message)
        self.assertIn('2026-11-30 23:59', message)
        self.store = Store(self.store.path.parent, self.app.config['ENCRYPTION_KEY'])
        with patch('autosign.schedule.utcnow', return_value=next_day):
            self.finish('already_done', {'metrics': {'balance_after': '12.5'}})
            self.finish('already_done', {'metrics': {'balance_after': '12.5'}})
        self.assertEqual(len(self.store.activity.inbox()), 2)
        self.assertIn('2026-12-01 00:01', self.store.activity.inbox()[0]['message'])

    def test_scheduled_runs_send_daily_results_and_same_day_balance_changes_still_notify(self):
        with self.store.connect() as db:
            db.execute("UPDATE tasks SET enabled=1,next_run_at='2000-01-01T00:00:00+00:00' WHERE id=?", (self.task,))
        self.store.enqueue_due()
        run, task = self.store.claim_next()
        self.assertEqual(run['kind'], 'scheduled')
        self.store.finish(run['id'], {'status': 'success', 'ok': True, 'message': 'fixture', 'duration_ms': 1,
                                     'metrics': {'reward': '0.25', 'balance_before': '10', 'balance_after': '10.25'}}, task)
        self.assertEqual(self.store.activity.inbox()[0]['kind'], 'success')
        self.finish('already_done', {'metrics': {'balance_after': '10.25'}})
        self.assertEqual(len(self.store.activity.inbox()), 1)
        self.finish('already_done', {'metrics': {'balance_after': '9'}})
        self.assertEqual(len(self.store.activity.inbox()), 2)
        self.assertEqual(self.store.activity.inbox()[0]['kind'], 'balance')
        self.assertIn('从 10.25 变为 9', self.store.activity.inbox()[0]['message'])

    def test_unknown_amounts_remain_unknown_and_account_changes_reset_daily_baseline(self):
        self.finish('success')
        message = self.store.activity.inbox()[0]['message']
        self.assertIn('本次收益：网站未返回', message)
        self.assertIn('当前额度/余额：网站未返回', message)
        self.assertNotIn('+0', message)
        changed = spec()
        changed['storage_state']['origins'][0]['localStorage'][0]['value'] = 'fixture-new-account'
        self.store.save_task(self.fields, changed, self.task)
        self.finish('already_done', {'metrics': {'balance_after': '40'}})
        self.assertEqual(len(self.store.activity.inbox()), 2)
        self.assertNotIn('从 ', self.store.activity.inbox()[0]['message'])

    def test_read_balance_changes_notify_without_checkin_runs_and_do_not_use_replaced_accounts(self):
        task = self.store.get_task(self.task)
        self.assertTrue(self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '10'}}))
        self.assertFalse(self.store.activity.inbox())
        self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '10.0000'}})
        self.assertFalse(self.store.activity.inbox())
        self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '0'}})
        notice = self.store.activity.inbox()[0]
        self.assertLess(notice['run_id'], 0)
        self.assertIn('从 10 变为 0', notice['message'])
        self.assertFalse(self.store.recent_runs())
        changed = spec()
        changed['storage_state']['origins'][0]['localStorage'][0]['value'] = 'fixture-new-account'
        self.store.save_task(self.fields, changed, self.task)
        self.assertFalse(self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '90'}}))
        current = self.store.get_task(self.task)
        self.store.save_account_balance(current, {'ok': True, 'metrics': {'balance_after': '50'}})
        self.assertEqual(len(self.store.activity.inbox()), 1)

    def test_balance_observation_uses_latest_reading_for_following_checkin(self):
        self.finish('already_done', {'metrics': {'balance_after': '10'}})
        self.store.save_account_balance(self.store.get_task(self.task), {'ok': True, 'metrics': {'balance_after': '12'}})
        self.finish('already_done', {'metrics': {'balance_after': '12'}})
        self.assertEqual(len(self.store.activity.inbox()), 2)

    def test_same_second_old_read_does_not_override_new_checkin_or_duplicate_quota_alert(self):
        instant = datetime(2026, 11, 30, 15, 30, tzinfo=timezone.utc)
        with patch('autosign.schedule.utcnow', return_value=instant):
            task = self.store.get_task(self.task)
            self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '10'}})
            self.finish('success', {'metrics': {'balance_before': '10', 'balance_after': '12', 'reward': '2'}})
            self.store.save_account_balance(task, {'ok': True, 'metrics': {'balance_after': '12'}})
        self.assertEqual(len(self.store.activity.inbox()), 1)
        self.assertEqual(self.store.account_balances()[self.task]['amount'], '12')

    def test_update_release_and_outcomes_deduplicate_across_restart_and_keep_payload_private(self):
        self.store.activity.set_channel('pushplus', CONFIGS['pushplus'])
        status = {'supported': True, 'available': True, 'busy': False,
                  'current_revision': OLD, 'latest_revision': NEW, 'phase': 'idle',
                  'message': 'Cookie: fixture-should-never-leak'}
        for _ in range(2):
            self.store.activity.record_update(status)
        self.assertEqual(len(self.store.activity.inbox()), 1)
        self.assertEqual(self.store.activity.inbox()[0]['kind'], 'update_available')
        complete = {**status, 'available': False, 'phase': 'success', 'current_revision': NEW,
                    'job_id': 'c' * 32, 'target_revision': NEW}
        self.store.activity.record_update(complete)
        self.store = Store(self.store.path.parent, self.app.config['ENCRYPTION_KEY'])
        self.store.activity.record_update(complete)
        self.assertEqual(len(self.store.activity.inbox()), 2)
        self.assertIn('系统更新成功', self.store.activity.inbox()[0]['message'])
        for phase, job in (('failed', 'd'), ('rolled_back', 'e')):
            self.store.activity.record_update({**complete, 'phase': phase, 'current_revision': OLD, 'job_id': job * 32})
        self.assertEqual(len(self.store.activity.inbox()), 4)
        with patch('autosign.activity.subprocess.run', return_value=Mock(returncode=0)) as send:
            for _ in range(5):
                self.store.activity.send_next()
            self.assertEqual(send.call_count, 4)
            for call in send.call_args_list:
                payload = json.loads(call.kwargs['input'])[2]
                self.assertLess(payload['run_id'], 0)
                self.assertNotIn('fixture-should-never-leak', payload['message'])
        self.assertFalse(self.store.recent_runs())

    def test_legacy_updater_backup_id_is_supported_and_malformed_status_never_leaks(self):
        status = {'supported': True, 'busy': False, 'phase': 'success', 'current_revision': NEW,
                  'backup': 'backups/web-updates/' + 'f' * 32}
        self.store.activity.record_update(status)
        self.store.activity.record_update(status)
        self.assertEqual(len(self.store.activity.inbox()), 1)
        for invalid in (None, [], {'supported': False}, {**status, 'busy': True},
                        {**status, 'current_revision': 'secret-token'}, {**status, 'target_revision': OLD}):
            self.store.activity.record_update(invalid)
        self.assertEqual(len(self.store.activity.inbox()), 1)

    def test_legacy_download_failure_does_not_repeat_when_another_release_is_published(self):
        status = {'supported': True, 'busy': False, 'phase': 'failed', 'current_revision': OLD,
                  'latest_revision': NEW}
        self.store.activity.record_update(status)
        self.store.activity.record_update({**status, 'latest_revision': 'd' * 40})
        self.assertEqual(len(self.store.activity.inbox()), 1)

    def test_worker_observes_existing_updater_without_registry_check_and_pauses_in_maintenance(self):
        worker = Worker(self.store)
        self.addCleanup(worker.pool.shutdown)
        with patch('autosign.worker.maintenance', return_value=False), \
                patch('autosign.worker.call', return_value={'supported': False}) as updater, \
                patch.object(self.store.activity, 'send_next') as send:
            worker.notify_tick()
            worker.notify_tick()
            updater.assert_called_once_with('status', timeout=3)
            self.assertEqual(send.call_count, 2)
            with patch('autosign.worker.maintenance', return_value=True):
                worker.notify_tick()
            self.assertEqual(send.call_count, 2)

    def test_trimming_inbox_does_not_repeat_same_day_result_or_release_alert(self):
        self.finish('already_done')
        status = {'supported': True, 'available': True, 'busy': False, 'phase': 'idle',
                  'current_revision': OLD, 'latest_revision': NEW}
        self.store.activity.record_update(status)
        with self.store.connect() as db:
            db.execute('DELETE FROM notices')
        self.finish('already_done')
        self.store.activity.record_update(status)
        self.assertFalse(self.store.activity.inbox())
