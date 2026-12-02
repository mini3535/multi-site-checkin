"""Per-run diagnostics and a bounded notification inbox, committed with the run."""
from datetime import datetime, timedelta
import json
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

from .evidence import image_bytes
from .checkin_api import API_MESSAGES
from .notification_channels import CHANNELS, channel_config, deliver_channel, webhook_url
from .schedule import stamp, utcnow

SCHEMA = '''
CREATE TABLE IF NOT EXISTS run_images (run_id INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    expires TEXT NOT NULL, sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS notices (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
    kind TEXT NOT NULL, task_name TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0, delivery TEXT NOT NULL, UNIQUE(run_id,kind));
CREATE TABLE IF NOT EXISTS notice_config (id INTEGER PRIMARY KEY CHECK(id=1), sealed_url BLOB);
CREATE TABLE IF NOT EXISTS notice_channels (provider TEXT PRIMARY KEY, sealed_config BLOB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS notice_deliveries (notice_id INTEGER NOT NULL REFERENCES notices(id) ON DELETE CASCADE,
    provider TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY(notice_id,provider));
CREATE TABLE IF NOT EXISTS notice_events (event_key TEXT PRIMARY KEY, created TEXT NOT NULL);
'''
ERRORS = {'failed': '签到未成功，请查看执行记录。', 'needs_login': '账号登录已过期，请重新连接。',
          'needs_verification': '网站要求人工验证。', 'unsupported': '该网站的签到方式或活动暂不支持。',
          'interrupted': '签到执行中断，请到官网核对。'}


class Activity:
    def __init__(self, store):
        self.store = store

    def initialize(self, db):
        """Move the old encrypted webhook once without replaying sent notices."""
        legacy = db.execute('SELECT sealed_url FROM notice_config WHERE sealed_url IS NOT NULL').fetchone()
        if legacy:
            config = {'url': self.store.cipher.decrypt(legacy['sealed_url']).decode()}
            sealed = self.store.cipher.encrypt(json.dumps(config).encode())
            db.execute("INSERT OR IGNORE INTO notice_channels VALUES('webhook',?,1)", (sealed,))
            version = db.execute("SELECT version FROM notice_channels WHERE provider='webhook'").fetchone()[0]
            db.execute("INSERT OR IGNORE INTO notice_deliveries SELECT id,'webhook',?,'pending' FROM notices WHERE delivery='pending'", (version,))
            db.execute('UPDATE notice_config SET sealed_url=NULL')
        # A process may have stopped after a provider accepted a request. Never resend it.
        db.execute("UPDATE notice_deliveries SET status='failed' WHERE status='sending'")
        db.execute("UPDATE notices SET delivery='failed' WHERE delivery='sending'")

    def expire(self, db):
        db.execute('DELETE FROM run_images WHERE expires<=?', (stamp(),))
        db.execute('DELETE FROM notice_events WHERE created<?', (stamp(utcnow() - timedelta(days=180)),))

    def add_notice(self, db, run, kind, message, event_key=None):
        if event_key and not db.execute('INSERT OR IGNORE INTO notice_events VALUES(?,?)', (event_key, stamp())).rowcount:
            return False
        channels = db.execute('SELECT provider,version FROM notice_channels').fetchall()
        cursor = db.execute('INSERT OR IGNORE INTO notices(run_id,kind,task_name,message,created,delivery) VALUES(?,?,?,?,?,?)',
                            (run['id'], kind, run['task_name'], message, stamp(), 'pending' if channels else 'off'))
        if cursor.rowcount:
            for channel in channels:
                db.execute("INSERT INTO notice_deliveries VALUES(?,?,?,'pending')", (cursor.lastrowid, channel['provider'], channel['version']))
        db.execute('DELETE FROM notices WHERE id NOT IN (SELECT id FROM notices ORDER BY id DESC LIMIT 200)')
        return bool(cursor.rowcount)

    def event_notice(self, db, kind, name, message, event_key=None):
        # Non-check-in events have negative IDs and never create execution records.
        identifier = min(-1, db.execute('SELECT coalesce(min(run_id),0)-1 FROM notices').fetchone()[0])
        return self.add_notice(db, {'id': identifier, 'task_name': name}, kind, message, event_key)

    @staticmethod
    def last_balance(db, task_id, revision, before_run=None):
        observation = db.execute('SELECT amount,observed_at FROM account_balances WHERE task_id=? AND config_revision=?',
                                 (task_id, revision)).fetchone()
        run = db.execute('SELECT balance_after,finished_at FROM runs WHERE task_id=? AND config_revision=? '
                         'AND balance_after IS NOT NULL AND id<? ORDER BY id DESC LIMIT 1',
                         (task_id, revision, before_run or 9223372036854775807)).fetchone()
        if observation and (not run or observation['observed_at'] >= (run['finished_at'] or '')):
            return observation['amount']
        return run['balance_after'] if run else None

    def record(self, db, run, values, snapshot, result):
        task = db.execute('SELECT config_revision,timezone FROM tasks WHERE id=?', (run['task_id'],)).fetchone()
        if not task or task['config_revision'] != run['config_revision']:
            return
        if not db.execute('INSERT OR IGNORE INTO notice_events VALUES(?,?)', ('run:' + str(run['id']), stamp())).rowcount:
            return
        previous = (run['task_id'], run['config_revision'], run['id'])
        after = values.get('balance_after')
        before = values.get('balance_before')
        if before is None:
            before = self.last_balance(db, run['task_id'], run['config_revision'], run['id'])
        if after is not None:
            # This committed result supersedes older reads, even within the same second.
            db.execute('DELETE FROM account_balances WHERE task_id=? AND config_revision=?',
                       (run['task_id'], run['config_revision']))
        changed = before is not None and after is not None and before != after
        amount = f'当前额度/余额 {after}。' if after is not None else '当前额度/余额：网站未返回。'
        if run['status'] in ERRORS:
            last = db.execute('SELECT status FROM runs WHERE task_id=? AND config_revision=? AND id<? ORDER BY id DESC LIMIT 1', previous).fetchone()
            if not last or last['status'] != run['status']:
                message = (API_MESSAGES['refresh_invalid']
                           if run['status'] == 'needs_login' and result.get('reason') == 'refresh_invalid'
                           else ERRORS[run['status']])
                self.add_notice(db, run, 'error', message + '\n' + amount)
            if result.get('_image') and snapshot and self.store.spec(snapshot).get('failure_screenshot'):
                raw = image_bytes(result['_image'])
                if raw:
                    db.execute('INSERT OR REPLACE INTO run_images VALUES(?,?,?)',
                               (run['id'], stamp(utcnow() + timedelta(days=7)), self.store.cipher.encrypt(raw)))
                    db.execute('DELETE FROM run_images WHERE run_id NOT IN (SELECT run_id FROM run_images ORDER BY run_id DESC LIMIT 20)')
        if run['status'] in ('success', 'already_done'):
            when = datetime.fromisoformat(run['started_at'] or run['queued_at']).astimezone(ZoneInfo(task['timezone']))
            key = f"daily:{run['task_id']}:{run['config_revision']}:{when.date()}"
            if run['status'] == 'success':
                reward = f"本次收益 +{values['reward']}。" if values.get('reward') is not None else '本次收益：网站未返回。'
                message = '网站已确认签到成功。\n' + reward
            else:
                message = '网站已确认今日已签到，本次未重复领取。'
            message += '\n' + amount
            if changed:
                message += f'\n账号余额从 {before} 变为 {after}。'
            message += '\n签到时间：' + when.strftime('%Y-%m-%d %H:%M:%S')
            daily_notice = self.add_notice(db, run, 'success', message, key)
            if changed and not daily_notice:
                self.add_notice(db, run, 'balance', message)
        self.expire(db)

    def record_balance(self, db, task, before, after):
        if before is not None and before != after:
            self.event_notice(db, 'balance', task['name'], f'账号额度/余额已更新。\n账号余额从 {before} 变为 {after}。\n当前额度/余额 {after}。')

    def record_update(self, status):
        """Observe the existing updater; never check the registry or apply an update here."""
        if not isinstance(status, dict) or not status.get('supported') or status.get('busy'):
            return
        current, latest = status.get('current_revision', ''), status.get('latest_revision', '')
        valid = lambda value: isinstance(value, str) and re.fullmatch(r'[a-f0-9]{40}', value)
        job = status.get('job_id', '')
        if not isinstance(job, str) or not re.fullmatch(r'[a-f0-9]{32}', job):
            backup = status.get('backup', '')
            match = re.fullmatch(r'backups/web-updates/([a-f0-9]{32})', backup) if isinstance(backup, str) else None
            job = match[1] if match else ''
        phase = status.get('phase')
        if not isinstance(phase, str):
            return
        outcomes = {'success': '系统更新成功，服务已恢复。', 'failed': '系统更新失败，原版本继续运行。请检查网络和磁盘后重试。',
                    'rolled_back': '系统更新失败，已回滚旧版本和数据。请到系统更新页面查看。',
                    'needs_recovery': '系统更新需要人工恢复，请到系统更新页面查看。'}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if valid(current) and phase in outcomes:
                target = status.get('target_revision')
                target = target if valid(target) else current
                # Legacy updaters expose no job ID for preflight failures. Their
                # persisted failure must not become a new event as latest moves.
                identifier = job or 'legacy:' + current
                message = outcomes[phase] + '\n当前版本：' + current[:12]
                if target != current:
                    message += '\n目标版本：' + target[:12]
                if phase != 'success' or target == current:
                    self.event_notice(db, 'update', '签到助手 · 系统更新', message, 'update:' + identifier + ':' + phase)
            if status.get('available') and valid(latest) and valid(current) and latest != current:
                message = f'发现签到助手新版本 {latest[:12]}。\n当前版本：{current[:12]}。\n请到后台「系统更新」查看并决定是否升级；不会自动安装。'
                self.event_notice(db, 'update_available', '签到助手 · 发现新版本', message, 'release:' + latest)

    def image(self, run_id):
        with self.store.connect() as db:
            self.expire(db)
            row = db.execute('SELECT sealed FROM run_images WHERE run_id=?', (run_id,)).fetchone()
        return self.store.cipher.decrypt(row['sealed']) if row else None

    def inbox(self):
        with self.store.connect() as db:
            items = [dict(r) for r in db.execute('SELECT * FROM notices ORDER BY id DESC LIMIT 200')]
            deliveries = db.execute('SELECT notice_id,provider,status FROM notice_deliveries').fetchall()
        grouped = {}
        for row in deliveries:
            grouped.setdefault(row['notice_id'], []).append({'name': CHANNELS.get(row['provider'], {}).get('name', row['provider']), 'status': row['status']})
        for item in items:
            item['deliveries'] = grouped.get(item['id'], [])
        return items

    def unread(self):
        with self.store.connect() as db:
            return db.execute('SELECT count(*) FROM notices WHERE seen=0').fetchone()[0]

    def mark_seen(self, through):
        with self.store.connect() as db:
            db.execute('UPDATE notices SET seen=1 WHERE id<=?', (through,))

    def has_webhook(self):
        with self.store.connect() as db:
            return bool(db.execute("SELECT 1 FROM notice_channels WHERE provider='webhook'").fetchone())

    def set_webhook(self, value):
        self.set_channel('webhook', {'url': value}, remove=not value)

    def channels(self):
        with self.store.connect() as db:
            enabled = {r['provider'] for r in db.execute('SELECT provider FROM notice_channels')}
            tests = {r['provider']: dict(r) for r in db.execute(
                "SELECT d.provider,d.status,n.id,n.created FROM notice_deliveries d "
                "JOIN notices n ON n.id=d.notice_id JOIN notice_channels c "
                "ON c.provider=d.provider AND c.version=d.version WHERE n.kind='test' ORDER BY n.id")}
        channels = []
        for key, info in CHANNELS.items():
            test = tests.get(key) if key in enabled else None
            channels.append({'provider': key, **info, 'enabled': key in enabled,
                             'test_status': test['status'] if test else 'untested' if key in enabled else 'unconfigured',
                             'test_id': test['id'] if test else None,
                             'test_created': test['created'] if test else None})
        return channels

    def set_channel(self, provider, values, remove=False):
        if provider not in CHANNELS:
            raise ValueError('请选择支持的通知渠道。')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT sealed_config,version FROM notice_channels WHERE provider=?', (provider,)).fetchone()
            if remove:
                db.execute('DELETE FROM notice_channels WHERE provider=?', (provider,))
            else:
                previous = json.loads(self.store.cipher.decrypt(old['sealed_config'])) if old else None
                config = channel_config(provider, values, previous)
                if previous == config:
                    return
                sealed = self.store.cipher.encrypt(json.dumps(config).encode())
                # Re-enabling a removed channel must not reuse an earlier test's version.
                last_version = db.execute('SELECT coalesce(max(version),0) FROM notice_deliveries WHERE provider=?', (provider,)).fetchone()[0]
                version = max(last_version, old['version'] if old else 0) + 1
                db.execute('INSERT OR REPLACE INTO notice_channels VALUES(?,?,?)', (provider, sealed, version))
            affected = [r[0] for r in db.execute("SELECT notice_id FROM notice_deliveries WHERE provider=? AND status='pending'", (provider,))]
            db.execute("UPDATE notice_deliveries SET status='off' WHERE provider=? AND status='pending'", (provider,))
            for notice_id in affected:
                self._delivery_status(db, notice_id)

    @staticmethod
    def _delivery_status(db, notice_id):
        states = {r[0] for r in db.execute('SELECT status FROM notice_deliveries WHERE notice_id=?', (notice_id,))}
        status = ('pending' if 'pending' in states else 'sending' if 'sending' in states else
                  'failed' if 'failed' in states else 'sent' if 'sent' in states else 'off')
        db.execute('UPDATE notices SET delivery=? WHERE id=?', (status, notice_id))

    def queue_test(self, provider):
        if provider not in CHANNELS:
            raise ValueError('请选择支持的通知渠道。')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            channel = db.execute('SELECT version FROM notice_channels WHERE provider=?', (provider,)).fetchone()
            if channel is None:
                raise ValueError('请先保存这个渠道的配置，再发送测试通知。')
            name = CHANNELS[provider]['name']
            recent = stamp(utcnow() - timedelta(seconds=60))
            if db.execute("SELECT 1 FROM notices WHERE kind='test' AND task_name=? AND created>?", (name, recent)).fetchone():
                raise ValueError('测试已提交，请等待一分钟后再试。')
            # Negative run IDs distinguish tests without changing actual task/run history.
            test_id = -db.execute('SELECT coalesce(max(id),0)+1 FROM notices').fetchone()[0]
            row = db.execute("INSERT INTO notices(run_id,kind,task_name,message,created,delivery) VALUES(?,'test',?,?,?,'pending')",
                             (test_id, name, '通知渠道测试。这条消息不包含网站密码、会话或截图。', stamp()))
            db.execute("INSERT INTO notice_deliveries VALUES(?,?,?,'pending')", (row.lastrowid, provider, channel['version']))
            db.execute('DELETE FROM notices WHERE id NOT IN (SELECT id FROM notices ORDER BY id DESC LIMIT 200)')

    def send_next(self):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT n.id,n.kind,n.task_name,n.message,n.run_id,d.provider,c.sealed_config FROM notice_deliveries d JOIN notices n ON n.id=d.notice_id JOIN notice_channels c ON c.provider=d.provider AND c.version=d.version WHERE d.status='pending' ORDER BY n.id,d.provider LIMIT 1").fetchone()
            if not row:
                return
            db.execute("UPDATE notice_deliveries SET status='sending' WHERE notice_id=? AND provider=?", (row['id'], row['provider']))
            self._delivery_status(db, row['id'])
        ok = False
        try:
            config = json.loads(self.store.cipher.decrypt(row['sealed_config']))
            payload = {k: row[k] for k in ('kind', 'task_name', 'message', 'run_id')}
            result = subprocess.run([sys.executable, '-m', 'autosign.activity', '--send'],
                                    input=json.dumps([row['provider'], config, payload]).encode(), timeout=12,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ok = result.returncode == 0
        except Exception:
            pass
        with self.store.connect() as db:
            db.execute('UPDATE notice_deliveries SET status=? WHERE notice_id=? AND provider=?', ('sent' if ok else 'failed', row['id'], row['provider']))
            self._delivery_status(db, row['id'])


def deliver(url, payload):
    return deliver_channel('webhook', {'url': url}, payload)


if __name__ == '__main__' and sys.argv[1:] == ['--send']:
    try:
        sent = deliver_channel(*json.loads(sys.stdin.buffer.read(16384)))
    except Exception:
        sent = False
    sys.exit(0 if sent else 1)
