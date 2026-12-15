"""Append-only, explicitly confirmed budget and price revisions for new calls."""
from dataclasses import asdict
import json
import sqlite3
from uuid import uuid4
from luojia.ai_task_store import canonical,now
from luojia.batch_filing import seal,check_seal
from luojia.cloud_authorization import recent
from luojia.cloud_organization import public_cloud_endpoint
from luojia.organization import _transaction
from luojia.s6_preflight import PriceSnapshot,decimal_value
from luojia.db import backup_connection


class FilingSettings:
    def __init__(self,service):self.service=service;self.db=service.db

    def current(self,gid):
        group=self.service.get(gid);s=group['snapshot']
        current=seal(dict(group_id=gid,budget=s['budget'],price=s['price'],ceiling=s['ceiling'],previous=group['snapshot_hash']))
        if not self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='batch_filing_settings'",(),None):return current
        if self.db.get_setting('batch_filing_settings_version')!='1':raise ValueError('继续设置版本不兼容，请先检查资料库。')
        for row in self.db.query('SELECT settings_json,settings_hash FROM batch_filing_settings WHERE group_id=? ORDER BY seq',(gid,)):
            value=json.loads(row['settings_json']);check_seal(value)
            if value['hash']!=row['settings_hash'] or value['group_id']!=gid or value['previous']!=current['hash']:raise ValueError('继续设置记录无法核对。')
            if decimal_value(value['budget'])<decimal_value(current['budget']):raise ValueError('继续设置记录无法核对。')
            current=value
        return current

    def prepare(self,gid,*,budget,price,ceiling,price_confirmed=False):
        if price_confirmed is not True or type(price) is not PriceSnapshot:raise ValueError('请先核对这次继续整理的单价。')
        price.validate();recent(price.checked_at);public_cloud_endpoint(price.source_url)
        group=self.service.get(gid);current=self.current(gid)
        self.service._current(group['snapshot'])
        if self.service.running(gid) or any(c['state']=='dispatched' for c in self.service.calls(gid)):raise ValueError('请先等待当前请求结束，再调整继续设置。')
        if (price.provider,price.model)!=(group['snapshot']['config']['provider'],group['snapshot']['config']['model']):raise ValueError('继续设置不能更换本次模型。')
        amount=decimal_value(budget)
        if not decimal_value(current['budget'])<=amount<=100 or not 0<amount:raise ValueError('新总上限不能低于原上限，且不能超过100元。')
        if type(ceiling) is not int or not 512<=ceiling<=1000000:raise ValueError('请核对模型允许的最大输出量。')
        settings=seal(dict(group_id=gid,budget=str(amount),price=asdict(price),ceiling=ceiling,previous=current['hash']))
        return seal(dict(group_id=gid,settings=settings,previous_budget=current['budget'],created_at=now()))

    def authorize(self,preview,*,request_key,confirmed=False):
        if confirmed is not True:raise ValueError('请明确确认新的整次预算和继续费用设置。')
        check_seal(preview);check_seal(preview['settings']);self.service._request_key(request_key)
        recent(preview['created_at']);value=preview['settings'];gid=preview['group_id']
        exists=self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='batch_filing_settings'",(),None)
        if not exists:
            if self.db.conn.in_transaction:raise ValueError('资料库正忙，请稍后重试。')
            backup=self.db.path.parent/'backups'/('before-filing-continuation-'+uuid4().hex+'.sqlite');backup.parent.mkdir(exist_ok=True)
            with backup_connection(backup) as c:self.db.conn.backup(c)
        with _transaction(self.db) as c:
            if not exists:
                if self.db.get_setting('batch_filing_settings_version') not in ('','1'):raise ValueError('继续设置版本不兼容。')
                c.execute('''CREATE TABLE IF NOT EXISTS batch_filing_settings(seq INTEGER PRIMARY KEY AUTOINCREMENT,group_id TEXT NOT NULL REFERENCES batch_filing_groups(group_id),request_key TEXT UNIQUE NOT NULL,settings_json TEXT NOT NULL,settings_hash TEXT NOT NULL,confirmed_at TEXT NOT NULL)''')
                for action in ('UPDATE','DELETE'):
                    c.execute(f"CREATE TRIGGER IF NOT EXISTS batch_filing_settings_no_{action.lower()} BEFORE {action} ON batch_filing_settings BEGIN SELECT RAISE(ABORT,'immutable continuation consent'); END")
                c.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',('batch_filing_settings_version','1',now()))
                c.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',('batch_filing_settings_backup',str(backup),now()))
            old=c.execute('SELECT settings_json FROM batch_filing_settings WHERE request_key=?',(request_key,)).fetchone()
            if old:
                if json.loads(old[0])!=value:raise ValueError('同一继续请求的内容已变化。')
                return value['hash']
            fresh=self.prepare(gid,budget=value['budget'],price=PriceSnapshot(**value['price']),ceiling=value['ceiling'],price_confirmed=True)
            if fresh['settings']!=value or fresh['previous_budget']!=preview['previous_budget']:raise ValueError('预算或继续设置已变化，请重新预览。')
            c.execute('INSERT INTO batch_filing_settings(group_id,request_key,settings_json,settings_hash,confirmed_at) VALUES(?,?,?,?,?)',(gid,request_key,canonical(value),value['hash'],now()))
        return value['hash']
