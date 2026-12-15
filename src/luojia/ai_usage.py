"""Metadata-only, idempotent AI usage ledger; never stores prompts or credentials."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime,timezone
import json,sqlite3,threading,time
from uuid import uuid4
from luojia.db import backup_connection

_scope=ContextVar('ai_usage_scope',default=None)
_lock=threading.RLock()
_inflight=set()


def stamp():return datetime.now(timezone.utc).isoformat()


def token_counts(usage,*,embedding=False):
    usage=usage if isinstance(usage,dict) else {}
    def number(*keys):
        for key in keys:
            value=usage.get(key)
            if type(value) is int and value>=0:return value
        return None
    inp=number('prompt_tokens','input_tokens','promptTokenCount')
    out=0 if embedding else number('completion_tokens','output_tokens','candidatesTokenCount')
    total=number('total_tokens','totalTokenCount')
    if total is None and inp is not None and out is not None:total=inp+out
    return inp,out,total,'actual' if inp is not None or (out is not None and not embedding) or total is not None else 'unavailable'


def ensure_usage_schema(db):
    with _lock:
        if db.get_setting('ai_usage_schema_version')=='1':return
        if db.get_setting('ai_usage_schema_version') not in ('','1'):raise ValueError('AI用量记录版本不兼容。')
        if db.conn.in_transaction:raise ValueError('请等待当前数据操作完成后启用用量记录。')
        backup=db.path.parent/'backups'/('before-ai-usage-'+uuid4().hex+'.sqlite')
        backup.parent.mkdir(parents=True,exist_ok=True)
        with backup_connection(backup) as target:db.conn.backup(target)
        with db.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS ai_usage_calls(
                usage_id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,task_id TEXT,
                operation_type TEXT NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,
                input_tokens INTEGER,output_tokens INTEGER,total_tokens INTEGER,
                usage_source TEXT NOT NULL CHECK(usage_source IN ('actual','estimated','unavailable')),
                status TEXT NOT NULL,duration_ms INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                processed_items INTEGER,processed_chars INTEGER)''')
            conn.execute('CREATE INDEX IF NOT EXISTS ai_usage_time_type ON ai_usage_calls(created_at,operation_type)')
            for key,value in [('ai_usage_schema_version','1'),('ai_usage_backup',str(backup))]:
                conn.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',(key,value,stamp()))


class UsageLedger:
    def __init__(self,db):self.db=db

    def record(self,usage_id,*,operation_type,provider='unknown',model='',usage=None,status='succeeded',
               operation_id=None,task_id=None,duration_ms=0,created_at=None,embedding=False,source=None,
               processed_items=None,processed_chars=None):
        ensure_usage_schema(self.db)
        inp,out,total,kind=token_counts(usage,embedding=embedding)
        if source is not None:
            if source not in ('actual','estimated','unavailable'):raise ValueError('invalid usage source')
            kind=source
        if kind=='unavailable':inp=out=total=None
        if status not in ('running','succeeded','failed','interrupted','partial','unknown','cancelled'):raise ValueError('invalid usage status')
        with _lock:
            if status=='running':_inflight.add(usage_id)
            else:_inflight.discard(usage_id)
        created=created_at or stamp()
        if created_at:
            from datetime import timedelta
            value=datetime.fromisoformat(created_at)
            if value.tzinfo is None:value=value.replace(tzinfo=timezone(timedelta(hours=8)))
            created=value.astimezone(timezone.utc).isoformat()
        # 列名必须显式写出来：Phase 5.2 给这张表加了可空的 course_id，
        # 位置参数写法（VALUES(16 个 ?) 不带列名）会立刻变成
        # 「table has 17 columns but 16 values were supplied」。
        # 显式列名还让后续加列不再牵连这条 INSERT。
        self.db.execute('''INSERT INTO ai_usage_calls(
            usage_id,operation_id,task_id,operation_type,provider,model,
            input_tokens,output_tokens,total_tokens,usage_source,status,duration_ms,
            created_at,updated_at,processed_items,processed_chars)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(usage_id) DO UPDATE SET
            input_tokens=CASE WHEN ai_usage_calls.usage_source='actual' AND excluded.usage_source!='actual' THEN ai_usage_calls.input_tokens ELSE excluded.input_tokens END,
            output_tokens=CASE WHEN ai_usage_calls.usage_source='actual' AND excluded.usage_source!='actual' THEN ai_usage_calls.output_tokens ELSE excluded.output_tokens END,
            total_tokens=CASE WHEN ai_usage_calls.usage_source='actual' AND excluded.usage_source!='actual' THEN ai_usage_calls.total_tokens ELSE excluded.total_tokens END,
            usage_source=CASE WHEN ai_usage_calls.usage_source='actual' THEN 'actual' ELSE excluded.usage_source END,
            status=excluded.status,duration_ms=MAX(ai_usage_calls.duration_ms,excluded.duration_ms),
            model=CASE WHEN excluded.model='' THEN ai_usage_calls.model ELSE excluded.model END,
            provider=CASE WHEN excluded.provider='unknown' THEN ai_usage_calls.provider ELSE excluded.provider END,
            processed_items=COALESCE(excluded.processed_items,ai_usage_calls.processed_items),
            processed_chars=COALESCE(excluded.processed_chars,ai_usage_calls.processed_chars),
            updated_at=excluded.updated_at''',
            (usage_id,operation_id or usage_id,task_id,operation_type,str(provider),str(model),inp,out,total,kind,status,
             max(0,int(duration_ms)),created,stamp(),processed_items,processed_chars))

    @contextmanager
    def scope(self,operation_type,*,task_id=None,operation_id=None):
        context=dict(ledger=self,operation_type=operation_type,task_id=task_id,
                     operation_id=operation_id or uuid4().hex,ids=[])
        token=_scope.set(context)
        try:yield context
        finally:_scope.reset(token)

    def refresh(self):
        """Project pre-existing durable call receipts, never double count native IDs."""
        ensure_usage_schema(self.db)
        # Native wrappers register live calls in this single desktop process.
        # A persisted running wrapper without that registration is an old
        # interrupted attempt, never an instruction to resend it.
        for row in self.db.query("SELECT usage_id FROM ai_usage_calls WHERE status='running' AND (usage_id LIKE 'llm:%' OR usage_id LIKE 'embedding-local:%')"):
            with _lock:live=row[0] in _inflight
            if not live:self.db.execute("UPDATE ai_usage_calls SET status='interrupted',updated_at=? WHERE usage_id=? AND status='running'",(stamp(),row[0]))
        tables={r[0] for r in self.db.query("SELECT name FROM sqlite_master WHERE type='table'")}
        state=lambda s:'succeeded' if s in ('completed','validated','accepted') else 'partial' if s=='usage_unknown' else 'running' if s=='dispatched' else 'interrupted' if s in ('outcome_unknown','unknown','interrupted') else 'cancelled' if s.startswith('cancelled') else 'failed'
        for table,prefix,kind in [('ai_org_calls','org:','organization'),('batch_filing_calls','filing:','classification'),('pair_analysis_runs','pair:','knowledge_relation')]:
            if table not in tables:continue
            for row in self.db.query('SELECT * FROM '+table):
                r=dict(row);identifier=r.get('call_id') or r.get('run_id')
                if r['state']=='authorized':continue
                plan=json.loads(r.get('plan_json') or '{}')
                cfg=plan.get('config',{})
                source_state=r['state']
                if table=='ai_org_calls':
                    grant=self.db.query_one('SELECT snapshot FROM ai_org_grants WHERE grant_id=?',(r['grant_id'],))
                    if grant:cfg=json.loads(grant[0]).get('approval',{})
                    task=self.db.query_one('SELECT state FROM ai_org_tasks WHERE task_id=?',(r['task_id'],))
                    if task:source_state=task[0]
                elif table=='batch_filing_calls':
                    group=self.db.query_one('SELECT snapshot_json FROM batch_filing_groups WHERE group_id=?',(r['group_id'],))
                    if group:cfg=json.loads(group[0]).get('config',{})
                if plan.get('concept_theme'):kind_now='knowledge_discovery'
                else:kind_now=kind
                call_status=state(source_state)
                if table=='pair_analysis_runs' and source_state=='unknown' and r.get('error_code') not in ('result_unknown',''):call_status='failed'
                self.record(prefix+identifier,operation_type=kind_now,provider=cfg.get('provider','unknown'),
                    model=r.get('model_returned') or cfg.get('model',''),usage=json.loads(r['usage_json']) if r.get('usage_json') else None,
                    status=call_status,task_id=r.get('task_id') or r.get('group_id') or identifier,
                    created_at=r.get('started_at') or r.get('approved_at'))
        for row in self.db.query("SELECT key,value FROM app_settings WHERE key LIKE 'remote_embedding.grant.%'"):
            record=json.loads(row['value']);plan=record['plan']
            for call in record['calls']:
                value=call.get('usage');usage={'prompt_tokens':value} if type(value) is int else value
                self.record('embedding:'+call['call_id'],operation_type='embedding',provider=plan.get('provider','remote'),
                    model=plan['model'],usage=usage,embedding=True,status=state(call['state']),task_id=row['key'].rsplit('.',1)[-1],created_at=call.get('started_at'))
        for row in self.db.query("SELECT id,session_id,status,model,trace_json,created_at FROM messages WHERE role='assistant'"):
            r=dict(row);meta=json.loads(r['trace_json'] or '{}');agent=meta.get('agent') or {}
            if meta.get('usage_call_id') or agent.get('usage_call_ids'):continue
            if not r['model'] and not meta.get('model') and not agent:continue
            usage={k:meta[k] for k in ('prompt_tokens','completion_tokens') if type(meta.get(k)) is int}
            if not any(usage.values()):usage=None  # legacy zero is ambiguous, never invent free usage
            self.record('message:'+str(r['id']),operation_type='research' if agent else 'question_answer',model=r['model'],usage=usage,
                task_id=str(r['session_id']),status='failed' if r['status']=='failed' else 'partial' if r['status']=='refused' else 'succeeded',
                created_at=r['created_at'],duration_ms=meta.get('latency_ms',0))

    def rows(self,*,start=None,end=None,operation_type=None,limit=200):
        clauses=[];args=[]
        if start:clauses.append('created_at>=?');args.append(start)
        if end:clauses.append('created_at<?');args.append(end)
        if operation_type:clauses.append('operation_type=?');args.append(operation_type)
        return [dict(r) for r in self.db.query('SELECT * FROM ai_usage_calls'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY created_at DESC LIMIT ?',(*args,min(5000,max(1,int(limit)))))]

    def embedding_receipt(self,grant_id,record):
        plan=record['plan']
        for call in record['calls']:
            status={'completed':'succeeded','usage_unknown':'partial','outcome_unknown':'interrupted','dispatched':'running','cancelled_before_send':'cancelled'}.get(call['state'],'failed')
            value=call.get('usage')
            self.record('embedding:'+call['call_id'],operation_type='embedding',provider=plan.get('provider','remote'),
                model=plan['model'],usage={'prompt_tokens':value} if type(value) is int else None,
                embedding=True,status=status,task_id=grant_id,created_at=call.get('started_at'))


def metered_chat(handler,**kwargs):
    context=_scope.get()
    if context is None:return handler(**kwargs)
    ledger=context['ledger'];identifier='llm:'+uuid4().hex;context['ids'].append(identifier)
    fields=dict(operation_type=context['operation_type'],provider=kwargs.get('provider','custom'),model=kwargs['model'],
                operation_id=context['operation_id'],task_id=context['task_id'])
    ledger.record(identifier,status='running',**fields)
    started=time.monotonic()
    try:
        result=handler(**kwargs)
    except BaseException as exc:
        ledger.record(identifier,status='interrupted' if not isinstance(exc,Exception) else 'failed',duration_ms=(time.monotonic()-started)*1000,**fields)
        raise
    ledger.record(identifier,usage=result.usage,status='succeeded',duration_ms=(time.monotonic()-started)*1000,**fields)
    result.usage_call_id=identifier
    return result
