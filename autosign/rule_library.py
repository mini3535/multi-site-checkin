"""Reusable page rules. The library never copies an account, an origin or fill values."""
import json

from .checkin_api import uses_api

SCHEMA = 'CREATE TABLE IF NOT EXISTS rule_templates (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, rules BLOB NOT NULL)'
FIELDS = ('steps', 'success_text', 'already_done_text', 'auto_success', 'authenticated_selector', 'login_selector', 'verification_selector', 'balance_selector', 'reward_selector')


class RuleLibrary:
    def __init__(self, store):
        self.store = store

    def save(self, name, source):
        name = name.strip()
        if not 1 <= len(name) <= 50 or any(ord(c) < 32 for c in name):
            raise ValueError('请填写 1 至 50 字的模板名称。')
        if source.get('engine') != 'browser' or uses_api(source) or not source.get('steps'):
            raise ValueError('请选择已经配置网页签到步骤的任务。')
        if any(s['action'] not in ('click', 'wait') for s in source['steps']):
            raise ValueError('此任务含有填写操作，不能复制为共享规则。')
        rules = {k: source[k] for k in FIELDS if k in source}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM rule_templates WHERE name=?', (name,)).fetchone():
                raise ValueError('已有同名模板，请使用其他名称。')
            if db.execute('SELECT count(*) FROM rule_templates').fetchone()[0] >= 32:
                raise ValueError('最多保存 32 个网页模板，请先删除不用的模板。')
            sealed = self.store.cipher.encrypt(json.dumps(rules).encode())
            return db.execute('INSERT INTO rule_templates(name,rules) VALUES(?,?)', (name, sealed)).lastrowid

    def choices(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute('SELECT id,name FROM rule_templates ORDER BY name')]

    def get(self, key):
        with self.store.connect() as db:
            row = db.execute('SELECT rules FROM rule_templates WHERE id=?', (key,)).fetchone()
            return json.loads(self.store.cipher.decrypt(row['rules'])) if row else None

    def remove(self, key):
        with self.store.connect() as db:
            db.execute('DELETE FROM rule_templates WHERE id=?', (key,))
