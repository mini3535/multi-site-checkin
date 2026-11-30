"""Per-run diagnostics and a bounded notification inbox, committed with the run."""
from datetime import timedelta
from urllib.parse import urlsplit
import json
import subprocess
import sys

from .evidence import image_bytes
from .runner import _normalize_url
from .schedule import stamp, utcnow

SCHEMA = '''
CREATE TABLE IF NOT EXISTS run_images (run_id INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    expires TEXT NOT NULL, sealed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS notices (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
    kind TEXT NOT NULL, task_name TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0, delivery TEXT NOT NULL, UNIQUE(run_id,kind));
CREATE TABLE IF NOT EXISTS notice_config (id INTEGER PRIMARY KEY CHECK(id=1), sealed_url BLOB);
'''
ERRORS = {'failed': '签到未成功，请查看执行记录。', 'needs_login': '账号登录已过期，请重新连接。',
          'needs_verification': '网站要求人工验证。', 'unsupported': '该网站的签到方式或活动暂不支持。',
          'interrupted': '签到执行中断，请到官网核对。'}


def webhook_url(value):
    try:
        url = _normalize_url(value)
        p = urlsplit(url)
        if p.scheme == 'https' and p.port in (None, 443):
            return url
    except (ValueError, TypeError):
        pass
    raise ValueError('请输入有效的公网 HTTPS Webhook 地址。')


class Activity:
    def __init__(self, store):
        self.store = store

    def expire(self, db):
        db.execute('DELETE FROM run_images WHERE expires<=?', (stamp(),))

    def add_notice(self, db, run, kind, message):
        delivery = 'pending' if db.execute('SELECT 1 FROM notice_config WHERE sealed_url IS NOT NULL').fetchone() else 'off'
        db.execute('INSERT OR IGNORE INTO notices(run_id,kind,task_name,message,created,delivery) VALUES(?,?,?,?,?,?)',
                   (run['id'], kind, run['task_name'], message, stamp(), delivery))
        db.execute('DELETE FROM notices WHERE id NOT IN (SELECT id FROM notices ORDER BY id DESC LIMIT 200)')

    def record(self, db, run, values, snapshot, result):
        task = db.execute('SELECT config_revision,sealed_spec FROM tasks WHERE id=?', (run['task_id'],)).fetchone()
        if not task or task['config_revision'] != run['config_revision']:
            return
        previous = (run['task_id'], run['config_revision'], run['id'])
        if run['status'] in ERRORS:
            last = db.execute('SELECT status FROM runs WHERE task_id=? AND config_revision=? AND id<? ORDER BY id DESC LIMIT 1', previous).fetchone()
            if not last or last['status'] != run['status']:
                self.add_notice(db, run, 'error', ERRORS[run['status']])
            if result.get('_image') and snapshot and self.store.spec(snapshot).get('failure_screenshot'):
                raw = image_bytes(result['_image'])
                if raw:
                    db.execute('INSERT OR REPLACE INTO run_images VALUES(?,?,?)',
                               (run['id'], stamp(utcnow() + timedelta(days=7)), self.store.cipher.encrypt(raw)))
                    db.execute('DELETE FROM run_images WHERE run_id NOT IN (SELECT run_id FROM run_images ORDER BY run_id DESC LIMIT 20)')
        after = values.get('balance_after')
        if after is not None:
            last = db.execute('SELECT balance_after FROM runs WHERE task_id=? AND config_revision=? AND id<? AND balance_after IS NOT NULL ORDER BY id DESC LIMIT 1', previous).fetchone()
            before = last['balance_after'] if last else values.get('balance_before')
            if before is not None and before != after:
                self.add_notice(db, run, 'balance', f'账号余额从 {before} 变为 {after}。')
        self.expire(db)

    def image(self, run_id):
        with self.store.connect() as db:
            self.expire(db)
            row = db.execute('SELECT sealed FROM run_images WHERE run_id=?', (run_id,)).fetchone()
        return self.store.cipher.decrypt(row['sealed']) if row else None

    def inbox(self):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM notices ORDER BY id DESC LIMIT 200')]

    def unread(self):
        with self.store.connect() as db:
            return db.execute('SELECT count(*) FROM notices WHERE seen=0').fetchone()[0]

    def mark_seen(self, through):
        with self.store.connect() as db:
            db.execute('UPDATE notices SET seen=1 WHERE id<=?', (through,))

    def has_webhook(self):
        with self.store.connect() as db:
            return bool(db.execute('SELECT 1 FROM notice_config WHERE sealed_url IS NOT NULL').fetchone())

    def set_webhook(self, value):
        sealed = self.store.cipher.encrypt(webhook_url(value).encode()) if value else None
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO notice_config VALUES(1,?)', (sealed,))
            db.execute("UPDATE notices SET delivery='off' WHERE delivery='pending'")

    def send_next(self):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT n.id,n.kind,n.task_name,n.message,n.run_id,c.sealed_url FROM notices n,notice_config c WHERE n.delivery='pending' AND c.sealed_url IS NOT NULL ORDER BY n.id LIMIT 1").fetchone()
            if not row:
                return
            db.execute("UPDATE notices SET delivery='sending' WHERE id=?", (row['id'],))
        ok = False
        try:
            url = self.store.cipher.decrypt(row['sealed_url']).decode()
            payload = {k: row[k] for k in ('kind', 'task_name', 'message', 'run_id')}
            result = subprocess.run([sys.executable, '-m', 'autosign.activity', '--send'],
                                    input=json.dumps([url, payload]).encode(), timeout=12,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ok = result.returncode == 0
        except Exception:
            pass
        with self.store.connect() as db:
            db.execute('UPDATE notices SET delivery=? WHERE id=?', ('sent' if ok else 'failed', row['id']))


def deliver(url, payload):
    from .site_adapters import _fetch
    url = webhook_url(url)
    reply = _fetch('POST', url, {'Content-Type': 'application/json'}, json.dumps(payload, ensure_ascii=False),
                   allow_private=False, allowed_requests={('POST', url)})
    return 200 <= reply['status_code'] < 300


if __name__ == '__main__' and sys.argv[1:] == ['--send']:
    try:
        sent = deliver(*json.loads(sys.stdin.buffer.read(16384)))
    except Exception:
        sent = False
    sys.exit(0 if sent else 1)
