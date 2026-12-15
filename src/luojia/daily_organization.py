"""Ordinary-library opt-in cloud organization using the existing S1/S2 workflow."""
from dataclasses import asdict
from datetime import datetime,timezone
from decimal import Decimal,ROUND_DOWN
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import os
from uuid import uuid4

from luojia.ai_task_store import AITaskStore,Grant,TaskError,canonical,now
from luojia.ai_suggestions import SuggestionService
from luojia.cloud_authorization import confirm_cloud_plan
from luojia.cloud_organization import ControlledOrganizationWorkflow,public_cloud_endpoint
from luojia.model_configs import LLMConfigRepository
from luojia.organization_protocol import organization_context
from luojia.real_ingestion import Approval,Cancellation
from luojia.s6_preflight import PilotLimits,PriceSnapshot,prepare_plan
from luojia.sources import text_hash
from luojia.db import backup_connection


class DailyOrganization:
    PREFIX='daily.organization.batch.'
    MAX_DOCUMENTS=50
    PURPOSE='个人资料概览、主题、关键词与归档标签建议；用户审核后采用'

    def __init__(self,db,*,transport=None,credential_loader=None):
        if credential_loader is not None and transport is None:
            raise ValueError('credential_override_requires_fixture')
        self.db=db;self.transport=transport;self.fixture_loader=credential_loader
        self._lock=threading.Lock();self._workers={};self._cancellations={}

    def available(self):
        return self.db.get_setting('daily_organization_enabled')=='1'

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认启用资料整理。')
        if self.available():return self.db.get_setting('daily_organization_backup')
        for key in ('ai_org_schema_version','ai_suggestion_schema_version'):
            if self.db.get_setting(key) not in ('','1'):raise ValueError('整理数据版本不兼容，未更改数据库。')
        directory=self.db.path.parent/'backups';directory.mkdir(exist_ok=True)
        backup=directory/('before-ai-organization-'+uuid4().hex+'.sqlite')
        if self.db.conn.in_transaction:raise ValueError('数据库正在处理其他操作，请稍后重试。')
        with backup_connection(backup) as copy:self.db.conn.backup(copy)
        AITaskStore(self.db).install();SuggestionService(self.db).install()
        self.db.set_setting('daily_organization_backup',str(backup))
        self.db.set_setting('daily_organization_enabled','1')
        return str(backup)

    def configuration(self):
        config=LLMConfigRepository(self.db).get_active()
        if config is None:raise ValueError('请先到模型管理添加对话模型并设为当前。')
        if config.protocol!='openai':raise ValueError('此整理入口目前支持 OpenAI 兼容协议的云端模型。')
        try:public_cloud_endpoint(config.base_url)
        except ValueError:raise ValueError('请为本次整理选择HTTPS云端模型地址；本入口不会自动切换本地模型。') from None
        fingerprint=text_hash(canonical(asdict(config)))
        return config,{'config_id':config.id,'provider':config.provider_key,'model':config.model_id,
                       'endpoint':config.base_url,'fingerprint':fingerprint}

    #: 供应商/模型未声明时的保守输出上限。**不按模型名称放行**：
    #: 历史上验收用过的名字（deepseek-flash / deepseek-v4-pro 等）不能成为准入条件。
    DEFAULT_OUTPUT_CEILING=8192

    @classmethod
    def model_output_ceiling(cls,public,*,declared=None):
        """本次允许的最大输出 Token，取值顺序与「模型名字」无关。

        1. 预览时用户显式填写的 ``model_output_limit``（由 :meth:`prepare` 优先判断）；
        2. 模型管理中该配置自己声明的 ``max_tokens``（``declared``）；
        3. :attr:`DEFAULT_OUTPUT_CEILING` 保守值。

        这样「长输出模型」由用户声明，而不是由一张写死的名字表决定；
        未知模型拿保守值，属于「待验证」而不是「不可用」。
        """
        try:value=int(declared or 0)
        except (TypeError,ValueError):value=0
        return max(cls.DEFAULT_OUTPUT_CEILING,min(1000000,value))

    def prepare(self,document_ids,*,price,budget='1',model=None,price_confirmed=False,output_tokens=None,model_output_limit=None,work_scope=None):
        if not self.available():raise ValueError('请先启用AI资料整理。')
        if price_confirmed is not True:raise ValueError('请先核对本次模型的人民币单价。')
        if type(document_ids) not in (list,tuple) or not 1<=len(document_ids)<=self.MAX_DOCUMENTS or any(type(d) is not int or d<=0 for d in document_ids):
            raise ValueError('每个队列请选择1至50份资料。')
        if len(set(document_ids))!=len(document_ids):raise ValueError('资料选择不能重复。')
        if output_tokens is not None and (type(output_tokens) is not int or not 1<=output_tokens<=1000000):raise ValueError('手动输出上限应为1至1000000的整数，并符合模型限制。')
        cfg,public=self.configuration();model=model or cfg.model_id
        if not isinstance(model,str) or not model.strip() or len(model)>200:raise ValueError('模型名称无效。')
        ceiling=model_output_limit if model_output_limit is not None else max(output_tokens or 0,self.model_output_ceiling(public,declared=cfg.max_tokens))
        if type(ceiling) is not int or not 1<=ceiling<=1000000:raise ValueError('请核对模型允许的最大输出Token（1至1000000）。')
        if output_tokens is not None and model_output_limit is not None and output_tokens>ceiling:raise ValueError('手动输出上限不能超过本次核对的模型最大输出量。')
        if type(price) is not PriceSnapshot:raise ValueError('请填写单价和价格来源。')
        price.validate()
        from luojia.cloud_authorization import recent
        recent(price.checked_at)
        if (price.provider,price.model)!=(public['provider'],model):raise ValueError('价格与本次模型不一致。')
        public_cloud_endpoint(price.source_url)
        amount=Decimal(budget)
        if not amount.is_finite() or not Decimal('0')<amount<=Decimal('100'):raise ValueError('每批预算需大于0且不超过100元。')
        # Independent one-call grants partition the total limit; never multiply it.
        share=str((amount/len(document_ids)).quantize(Decimal('0.000001'),rounding=ROUND_DOWN));limits=PilotLimits(1,1,80000,output_tokens or 1,share)
        def make(d,limits,part=None):
            return prepare_plan(self.db,document_ids=[d],provider=public['provider'],model=model,endpoint=public['endpoint'],
                purpose=self.PURPOSE,limits=limits,price=price,parser_version='s6-organization-source-v1',
                prompt_version='s6-organization-prompt-v10' if part else 's6-organization-prompt-v9',
                organization_contexts={d:organization_context(self.db,d)},automatic_output_ceiling=ceiling if output_tokens is None else None,source_partition=part)
        initial=[make(d,limits) for d in document_ids];units=[]
        for d,item in zip(document_ids,initial):
            source=item['manifest']['documents'][0]
            if source['valid'] and source['message_chars']>limits.input_chars:
                from luojia.original_preview import read_original
                from luojia.sources import blocks_from_parsed
                from luojia.organization_parts import partition_blocks,scope
                original=read_original(self.db,d)
                blocks=blocks_from_parsed(original.parsed,document_id=d,document_hash=source['document_hash'],parser_version='s6-organization-source-v1')
                groups=partition_blocks(blocks,organization_context(self.db,d))
                units.extend(dict(document_id=d,source_partition=scope(i,len(groups),g)) for i,g in enumerate(groups))
            else:units.append(dict(document_id=d,source_partition=None))
        if work_scope is not None:
            if type(work_scope) is not list or not work_scope or len({canonical(u) for u in work_scope})!=len(work_scope) or any(u not in units for u in work_scope) or {u['document_id'] for u in work_scope}!=set(document_ids):
                raise ValueError('待处理分段范围已变化，请重新预览。')
            units=[u for u in units if u in work_scope]
        if len(units)>200:raise ValueError('本队列超过200次分段调用，请减少资料后分别预览。')
        if any(u['source_partition'] for u in units) or work_scope is not None:
            share=str((amount/len(units)).quantize(Decimal('0.000001'),rounding=ROUND_DOWN))
            limits=PilotLimits(1,1,80000,output_tokens or 1,share)
            plans=[make(u['document_id'],limits,u['source_partition']) for u in units]
        else:plans=initial
        blocked=[]
        for item in initial:
            source=item['manifest']['documents'][0]
            if source['valid'] and self.db.scalar("SELECT 1 FROM ai_org_calls WHERE document_hash=? AND state IN ('dispatched','outcome_unknown')",(source['document_hash'],),None):
                blocked.append(dict(document_id=source['document_id'],code='prior_call_requires_reconciliation'))
        return {'id':uuid4().hex,'config':public,'model':model,'price':asdict(price),'budget':str(amount),
                'document_ids':list(document_ids),'plans':plans,'units':units,'output_tokens':output_tokens,'model_output_limit':ceiling,
                'valid':not blocked and all(p['manifest']['source_and_budget_preflight_passed'] for p in plans),'preflight_errors':blocked,
                'plan_set_hash':text_hash(canonical([p['manifest']['plan_hash'] for p in plans])),
                'reservation_cny':str(sum((Decimal(p['manifest']['total_reservation_cny'] or '0') for p in plans),Decimal(0)))}

    def _key(self,identifier):
        if not isinstance(identifier,str) or len(identifier)!=32 or any(c not in '0123456789abcdef' for c in identifier):raise ValueError('批次编号无效。')
        return self.PREFIX+identifier

    def _continuation_key(self,identifier):
        self._key(identifier)
        return 'daily.organization.continuation.'+identifier

    def _stop_key(self,identifier):
        self._key(identifier)
        return 'daily.organization.stop.'+identifier

    @staticmethod
    def units(state):
        return state.get('units',[dict(document_id=d,source_partition=None) for d in state['document_ids']])

    @staticmethod
    def unit_grant(identifier,unit):
        part=unit['source_partition']
        return 'daily-'+identifier+'-'+str(unit['document_id'])+('-p'+str(part['index']) if part else '')

    def remaining_units(self,identifier):
        """Only revoked, never-dispatched tasks can enter a continuation."""
        state=self.state(identifier)
        if state['state']=='preparing' or self.db.get_setting(self._continuation_key(identifier),None):return []
        result=[]
        stopped=self.db.get_setting(self._stop_key(identifier))=='1'
        for unit in self.units(state):
            did=unit['document_id'];grant_id=self.unit_grant(identifier,unit)
            row=self.db.query_one('''SELECT g.revoked_at,t.state,c.call_id FROM ai_org_grants g
                LEFT JOIN ai_org_tasks t ON t.grant_id=g.grant_id
                LEFT JOIN ai_org_calls c ON c.grant_id=g.grant_id WHERE g.grant_id=?''',(grant_id,))
            eligible=(row is None and stopped) or (row is not None and row['revoked_at'] is not None and row['call_id'] is None and row['state'] in (None,'queued','cancelled','failed','stale'))
            if eligible and self.db.scalar('SELECT 1 FROM documents WHERE id=?',(did,)):result.append(unit)
        return result

    def remaining(self,identifier):
        return list(dict.fromkeys(u['document_id'] for u in self.remaining_units(identifier)))

    def prepare_remaining(self,identifier,**kwargs):
        ids=self.remaining(identifier)
        if not ids:raise ValueError('没有可继续的未发送资料；已派发、结果未知或已接续的任务不会重复发送。')
        plan=self.prepare(ids,work_scope=self.remaining_units(identifier),**kwargs);plan['resume_from']=identifier
        return plan

    def progress(self,identifier):
        state=self.state(identifier);rows=self.usage(identifier)
        counts={k:sum(r['state']==k for r in rows) for k in ('queued','dispatched','completed','failed','cancelled','timed_out','unknown','stale')}
        saved={t:self.db.scalar('SELECT COUNT(*) FROM ai_org_suggestions WHERE task_id=?',(t,)) for t in state['tasks']}
        recoverable=sum(r['state']=='completed' and r['has_result'] and not saved[r['task_id']] for r in rows)
        units=self.units(state)
        completed=sum(sum(r['document_id']==d and r['state']=='completed' for r in rows)==sum(u['document_id']==d for u in units) for d in state['document_ids'])
        return dict(total=len(state['document_ids']),steps_total=len(units),documents_completed=completed,counts=counts,missing=len(units)-len(rows),suggestions=sum(saved.values()),recoverable=recoverable,ready=len({r['document_id'] for r in rows if saved[r['task_id']]}),
                    estimated=str(sum((Decimal(r['estimated_cost'] or '0') for r in rows),Decimal(0))),
                    retained=str(sum((Decimal(r['reserved_cost'] or '0') for r in rows if r['estimated_cost'] is None),Decimal(0))))

    def state(self,identifier):
        raw=self.db.get_setting(self._key(identifier),None)
        if not raw:raise ValueError('整理批次不存在。')
        return json.loads(raw)

    def _save(self,state):
        self.db.set_setting(self._key(state['id']),canonical(state))

    def batches(self):
        if not self.available():return []
        return [json.loads(r['value']) for r in self.db.query("SELECT value FROM app_settings WHERE key LIKE ? ORDER BY json_extract(value,'$.approved_at') DESC LIMIT 20",(self.PREFIX+'%',))]

    def preferences(self,public,model):
        """Reuse confirmed values for this exact configuration; never a secret."""
        for batch in self.batches():
            if batch['config']!=public or batch['model']!=model:continue
            if batch.get('preferences'):return batch['preferences']
            if batch['tasks']:
                row=self.db.query_one('SELECT snapshot FROM ai_org_grants WHERE grant_id=?',('daily-'+batch['id']+'-'+str(batch['document_ids'][0]),))
                if row:
                    price=json.loads(row[0]).get('cloud_plan',{}).get('manifest',{}).get('price')
                    if price:
                        cfg=LLMConfigRepository(self.db).get(public.get('config_id'))
                        return dict(price=price,output_tokens=None,model_output_limit=self.model_output_ceiling(public,declared=cfg.max_tokens if cfg else None))
        return {}

    def result_rows(self,identifier):
        state=self.state(identifier);rows=[]
        for task_id in state['tasks']:
            rows.extend(dict(r) for r in self.db.query('SELECT s.*,d.filename FROM ai_org_suggestions s JOIN documents d ON d.id=s.document_id WHERE s.task_id=? ORDER BY s.slot',(task_id,)))
        return rows

    def recover_saved_results(self,identifier,*,confirmed=False):
        """Import already validated local responses; never dispatch or load credentials."""
        if confirmed is not True:raise ValueError('请确认从本机找回已返回结果，不调用模型。')
        if not self.available():raise ValueError('请先启用AI资料整理。')
        state=self.state(identifier);service=SuggestionService(self.db);recovered=[];failures=[]
        for tid in state['tasks']:
            row=self.db.query_one('SELECT state,result_json,document_id FROM ai_org_tasks WHERE task_id=?',(tid,))
            if row is None or row['state']!='completed' or row['result_json'] is None:continue
            if self.db.scalar('SELECT COUNT(*) FROM ai_org_suggestions WHERE task_id=?',(tid,)):continue
            try:
                ids=service.import_verified(tid)
                recovered.append(dict(task_id=tid,document_id=row['document_id'],suggestions=len(ids)))
            except (ValueError,OSError,sqlite3.Error):
                failures.append(dict(task_id=tid,document_id=row['document_id'],reason='保存的结果或当前原文未通过复核；原结果和费用记录保留'))
        return dict(recovered=recovered,failures=failures,suggestion_count=sum(r['suggestions'] for r in recovered))

    def result_markdown(self,identifier,document_id,*,task_id=None):
        """Historical derived text only. No current-source read, secret or binary export."""
        from luojia.relation_exports import text,code
        from luojia.suggestion_workspace import KINDS,STATES
        state=self.state(identifier)
        if type(document_id) is not int or document_id not in state['document_ids']:raise ValueError('资料不在这个整理批次中。')
        rows=[r for r in self.result_rows(identifier) if r['document_id']==document_id]
        if task_id is not None:rows=[r for r in rows if r['task_id']==task_id]
        if not rows:raise ValueError('这份资料还没有可导出的整理建议。')
        title=rows[0]['filename'].replace('\r',' ').replace('\n',' ')
        lines=['# '+text(title)+' · 整理结果','','本报告是历史AI派生建议，保留当前审核状态。本次导出未核验当前原文，不证明结论正确；分享前请核对内容范围。',
               '',f'资料编号：{document_id}','批次：'+identifier,'模型：'+text(state['model']),'授权时间（UTC）：'+text(state['approved_at']),
               '导出时间（UTC）：'+now(),'','说明：标签和文件夹按保存时的编号或名称记录；不包含原始文件、原文全文、密钥或完整会话。','']
        parts={r['task_id']:r['source_partition'] for r in self.usage(identifier) if r['document_id']==document_id and r['source_partition'] and (task_id is None or r['task_id']==task_id)}
        if parts:
            lines.extend(['处理范围：'+'、'.join(f"第{p['index']+1}/{p['total']}段" for p in parts.values()),
                '以下仅汇集本批已保存的分段建议；失败、未发送段及其他批次的建议不在本报告中，不代表全文已完成或已生成全文结论。',''])
        for row in rows:
            payload=json.loads(row['payload']);value=payload.get('text',payload.get('name',canonical(payload)))
            task=self.db.query_one('SELECT document_hash FROM ai_org_tasks WHERE task_id=?',(row['task_id'],))
            part=parts.get(row['task_id']);prefix=f"第{part['index']+1}/{part['total']}段 · " if part else ''
            lines.extend(['## '+prefix+KINDS[row['kind']]+' · '+STATES[row['status']],'',code(str(value)),'',
                '推荐理由：'+text(row['reason']),'建议编号：'+row['suggestion_id'],'任务编号：'+row['task_id'],
                '来源版本SHA256：'+task['document_hash'],'历史引用片段：'+text('、'.join(json.loads(row['evidence'])['segment_ids'])),
                '来源类型：'+text(row['provenance']),'保存时间（UTC）：'+text(row['generated_at']),''])
            if row['review_context']:
                reviewed=json.loads(row['review_context'])['payload']
                if reviewed!=payload:lines.extend(['审核后保留的内容：','',code(str(reviewed.get('text',reviewed.get('name',canonical(reviewed))))),''])
        result='\n'.join(lines).encode('utf8')
        if len(result)>2*1024*1024:raise ValueError('整理结果超过2MiB，请分开导出。')
        return result

    def owner_alive(self,state):
        pid=state.get('owner_pid')
        if not pid:return None
        import psutil
        try:return abs(psutil.Process(pid).create_time()-state['owner_created'])<.01
        except psutil.NoSuchProcess:return False
        except (psutil.Error,KeyError,TypeError,ValueError):return None

    def reconcile(self,identifier,*,confirmed=False):
        """Close a stopped local worker's ledger, never resend a remote request."""
        if confirmed is not True:raise ValueError('请确认仅整理中断状态，不重新发送请求。')
        state=self.state(identifier)
        if self.running(identifier) or self.owner_alive(state) is True:raise ValueError('该队列的处理进程仍在运行，请先停止队列。')
        if self.owner_alive(state) is None:
            from datetime import datetime,timezone
            try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(state['approved_at'])).total_seconds()
            except (KeyError,TypeError,ValueError):raise ValueError('旧任务的开始时间无法核对，未修改记录。') from None
            if age<120:raise ValueError('旧任务仍在等待期，请稍后核对，避免影响尚在进行的请求。')
        if self.db.conn.in_transaction:raise ValueError('资料库正在处理其他操作，请稍后再修复。')
        backup=self.db.path.parent/'backups'/('before-interrupted-repair-'+uuid4().hex+'.sqlite')
        backup.parent.mkdir(exist_ok=True)
        with backup_connection(backup) as copy:self.db.conn.backup(copy)
        self.cancel(identifier)
        self.mark_interrupted(identifier)
        return self.progress(identifier)

    def prepare_retry_selection(self,identifier,*,confirmed_unknown=False):
        """User selects a NEW paid attempt; old unknown reservations stay intact."""
        state=self.state(identifier)
        if self.running(identifier) or state['state'] in ('preparing','authorized','running'):raise ValueError('请先停止或核对中断状态，再选择未完成资料。')
        rows=[]
        for tid in state['tasks']:
            row=self.db.query_one('''SELECT t.task_id,t.document_id,t.state,c.call_id,c.state AS call_state
                FROM ai_org_tasks t LEFT JOIN ai_org_calls c ON c.task_id=t.task_id WHERE t.task_id=?''',(tid,))
            if row and (row['state'] in ('failed','unknown','timed_out','stale') or row['state']=='cancelled' and row['call_state'] in ('outcome_unknown','acknowledged_unknown')):rows.append(dict(row))
        uncertain=[r for r in rows if r['call_state']=='outcome_unknown']
        if uncertain and confirmed_unknown is not True:raise ValueError('请先核对供应商用量，并确认接受重新发送可能产生的额外费用。')
        if uncertain:
            with AITaskStore(self.db).transaction() as c:
                c.execute('''CREATE TABLE IF NOT EXISTS ai_org_resend_acknowledgements(
                    call_id TEXT PRIMARY KEY REFERENCES ai_org_calls(call_id),batch_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,actor TEXT NOT NULL,created_at TEXT NOT NULL,reason TEXT NOT NULL)''')
                for action in ('UPDATE','DELETE'):
                    c.execute(f"CREATE TRIGGER IF NOT EXISTS ai_org_resend_no_{action.lower()} BEFORE {action} ON ai_org_resend_acknowledgements BEGIN SELECT RAISE(ABORT,'immutable resend acknowledgement'); END")
                for row in uncertain:
                    c.execute('INSERT OR IGNORE INTO ai_org_resend_acknowledgements VALUES(?,?,?,?,?,?)',(row['call_id'],identifier,row['task_id'],'本机用户',now(),'user_accepts_possible_duplicate_charge'))
                    c.execute("UPDATE ai_org_calls SET state='acknowledged_unknown' WHERE call_id=? AND state='outcome_unknown'",(row['call_id'],))
        return list(dict.fromkeys(r['document_id'] for r in rows))

    def retry_units(self,identifier):
        state=self.state(identifier)
        if self.running(identifier) or state['state'] in ('preparing','authorized','running'):raise ValueError('请先停止或核对原队列。')
        result=[]
        for row in self.usage(identifier):
            if row['call_state']=='outcome_unknown':raise ValueError('请先核对未知费用并确认重新发送。')
            if row['state'] in ('failed','unknown','timed_out','stale') or row['state']=='cancelled' and row['call_state']=='acknowledged_unknown':
                result.append(dict(document_id=row['document_id'],source_partition=row['source_partition']))
        return result

    def prepare_retry(self,identifier,**kwargs):
        units=self.retry_units(identifier)
        if not units:raise ValueError('没有可重新选择的失败分段。')
        result=self.prepare(list(dict.fromkeys(u['document_id'] for u in units)),work_scope=units,**kwargs)
        result['retry_from']=identifier
        return result

    def mark_interrupted(self,identifier):
        """Caller has established worker termination. Preserve all charged calls."""
        with AITaskStore(self.db).transaction() as c:
            state=self.state(identifier)
            # A crash can occur after task creation but before the batch's task
            # list is saved. Recover only this batch's immutable grant namespace.
            prefix='daily-'+identifier+'-'
            related=[r[0] for r in c.execute('SELECT task_id FROM ai_org_tasks WHERE substr(grant_id,1,?)=?',(len(prefix),prefix))]
            state['tasks']=list(dict.fromkeys([*state['tasks'],*related]))
            for tid in state['tasks']:
                c.execute("UPDATE ai_org_calls SET state='outcome_unknown' WHERE task_id=? AND state='dispatched'",(tid,))
                c.execute("UPDATE ai_org_tasks SET state='unknown',error_code='worker_interrupted',finished_at=? WHERE task_id=? AND state='dispatched'",(now(),tid))
            statuses=[c.execute('SELECT state FROM ai_org_tasks WHERE task_id=?',(tid,)).fetchone() for tid in state['tasks']]
            values=[r[0] for r in statuses if r]
            state['state']='interrupted' if 'unknown' in values else 'finished' if len(values)==len(self.units(state)) and all(v=='completed' for v in values) else 'cancelled'
            state['finished_at']=now()
            c.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=?',(canonical(state),now(),self._key(identifier)))

    def _workflow(self,public):
        def actual():
            """用户当前实际选择的配置；与授权快照独立读取。"""
            try: _config,current=self.configuration()
            except ValueError: raise TaskError('model_config_unavailable') from None
            if current!=public:raise TaskError('model_config_changed')
            return current
        def load():
            try: config,current=self.configuration()
            except ValueError: raise TaskError('model_config_unavailable') from None
            if current!=public:raise TaskError('model_config_changed')
            if self.fixture_loader:return self.fixture_loader()
            from luojia.security import load_secret
            return load_secret(config.secret_ref)
        return ControlledOrganizationWorkflow(self.db,load,enabled=True,transport=self.transport,actual_config=actual)

    def authorize(self,preview,*,actor='本机用户',confirmed=False):
        if confirmed is not True or not actor.strip():raise ValueError('请确认本次资料外发范围和预算。')
        key=self._key(preview['id'])
        existing=self.db.get_setting(key,None)
        if existing:
            state=json.loads(existing)
            if state['plan_set_hash']!=preview['plan_set_hash'] or state.get('resume_from')!=preview.get('resume_from'):raise ValueError('同一批次的预览内容已变化。')
            return state
        current=self.prepare(preview['document_ids'],price=PriceSnapshot(**preview['price']),budget=preview['budget'],model=preview['model'],price_confirmed=True,output_tokens=preview.get('output_tokens',4096),model_output_limit=preview.get('model_output_limit'),work_scope=preview.get('units'))
        if not current['valid'] or current['config']!=preview['config'] or canonical(current['plans'])!=canonical(preview['plans']) or current['plan_set_hash']!=preview['plan_set_hash']:
            raise ValueError('原文件、目录标签、价格或模型配置已变化，请重新生成预览。')
        state={k:preview[k] for k in ('id','config','model','budget','plan_set_hash','document_ids')}
        state['units']=current['units']
        import psutil
        state['owner_pid']=os.getpid();state['owner_created']=psutil.Process().create_time()
        state['preferences']={k:preview[k] for k in ('price','output_tokens','model_output_limit') if k in preview}
        parent=preview.get('resume_from')
        if parent:state['resume_from']=parent
        retry=preview.get('retry_from')
        if retry:state['retry_from']=retry
        state.update(state='preparing',approved_by=actor,approved_at=now(),tasks=[],results=[])
        # Claim this request before creating grants. A partial batch cannot run.
        with AITaskStore(self.db).transaction() as conn:
            if conn.execute('SELECT 1 FROM app_settings WHERE key=?',(key,)).fetchone():return self.state(preview['id'])
            if parent:
                if self.remaining_units(parent)!=state['units']:raise ValueError('待接续范围已变化或已被其他队列接续，请重新预览。')
                conn.execute('INSERT INTO app_settings VALUES(?,?,?)',(self._continuation_key(parent),state['id'],now()))
            if retry and self.retry_units(retry)!=state['units']:raise ValueError('待重新发送的分段范围已变化，请重新预览。')
            conn.execute('INSERT INTO app_settings VALUES(?,?,?)',(key,canonical(state),now()))
        try:return self._authorize_tasks(state,preview)
        except Exception:
            # Never leave an executable partial queue after authorization failure.
            self.cancel(state['id'])
            state['state']='interrupted';state['stop_reason']='authorization_incomplete';self._save(state)
            raise

    def _authorize_tasks(self,state,preview):
        workflow=self._workflow(state['config']);price=PriceSnapshot(**preview['price'])
        for unit,item in zip(state['units'],preview['plans']):
            if self.db.get_setting(self._stop_key(state['id']))=='1':raise ValueError('队列准备已停止。')
            plan=item['manifest'];did=plan['documents'][0]['document_id'];limits=PilotLimits(**plan['limits'])
            ap=Approval(self.unit_grant(state['id'],unit),state['approved_by'],state['approved_at'],plan['provider'],plan['model'],plan['endpoint'],(plan['documents'][0]['document_hash'],),
                max_calls_per_document=1,max_input_chars=limits.input_chars,max_output_tokens=limits.output_tokens,total_cost_limit_cny=limits.cost_cny,
                input_price_per_million=price.input_per_million_cny,output_price_per_million=price.output_per_million_cny,price_version=price.version)
            context=organization_context(self.db,did)
            workflow.tasks.authorize(Grant(ap,(did,),self.PURPOSE,text_hash(canonical(context)),'cloud',{'manifest':plan,'confirmed_plan_hash':plan['plan_hash']}))
            task=workflow.enqueue(grant_id=ap.approval_id,document_id=did,request_key=ap.approval_id,dispatch_plan_hash=plan['plan_hash'],prompt_version=plan['prompt_version'],source_partition=unit['source_partition'])
            state['tasks'].append(task);self._save(state)
            workflow.register(confirm_cloud_plan(workflow.tasks,task,plan=plan,confirmed_plan_hash=plan['plan_hash'],price=price,limits=limits,enabled=True))
        with AITaskStore(self.db).transaction() as conn:
            if self.db.get_setting(self._stop_key(state['id']))=='1':raise ValueError('队列准备已停止。')
            state['state']='authorized'
            conn.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=?',(canonical(state),now(),self._key(state['id'])))
        return state

    def start(self,identifier):
        with self._lock:
            with AITaskStore(self.db).transaction() as conn:
                state=self.state(identifier)
                if state['state']!='authorized' or self.db.get_setting(self._stop_key(identifier))=='1':raise ValueError('此批已启动、已停止或尚未授权，不会重复派发。')
                state['state']='running';state['started_at']=now()
                import psutil
                state['owner_pid']=os.getpid();state['owner_created']=psutil.Process().create_time()
                conn.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=?',(canonical(state),now(),self._key(identifier)))
            cancellation=Cancellation();self._cancellations[identifier]=cancellation
            def work():
                try:asyncio.run(self._run(identifier,cancellation))
                finally:self.db.conn.close()
            worker=threading.Thread(target=work,name='daily-organization',daemon=False)
            self._workers[identifier]=worker;worker.start()
        return True

    async def _run(self,identifier,cancellation):
        state=self.state(identifier);workflow=self._workflow(state['config'])
        try:
            for task in state['tasks']:
                if cancellation.cancelled or self.db.get_setting(self._stop_key(identifier))=='1':break
                # A stop issued by another app instance is also durable.
                grant=workflow.tasks.task(task)['grant_id']
                if self.db.scalar('SELECT revoked_at FROM ai_org_grants WHERE grant_id=?',(grant,),None):break
                try:
                    workflow.restore(task)
                    ids=await workflow.run(task,timeout=90,cancellation=cancellation)
                    item={'task_id':task,'state':'completed','suggestions':ids}
                except Exception as exc:
                    item={'task_id':task,'state':workflow.tasks.task(task)['state'],'error':str(exc) if isinstance(exc,ValueError) else 'worker_failed'}
                state['results'].append(item);self._save(state)
                if item.get('error') in ('credential_unavailable','authentication_failed','permission_denied','rate_limited','service_unavailable','provider_transport_failed','timed_out',
                    'output_truncated','provider_refused_output','provider_output_incomplete','output_incomplete_or_refused','invalid_organization_response','provider_protocol_failed','invalid_analysis_or_source','output_too_long'):
                    state['stop_reason']=item['error'];break
            state['state']='cancelled' if self.db.get_setting(self._stop_key(identifier))=='1' else 'finished';state['finished_at']=now();self._save(state)
        except Exception:
            state['state']='interrupted';self._save(state)
        finally:
            # Unstarted documents need fresh consent after a stopped batch.
            for task in state['tasks']:
                if workflow.tasks.task(task)['state']=='queued':workflow.tasks.revoke(workflow.tasks.task(task)['grant_id'])

    def cancel(self,identifier):
        if identifier in self._cancellations:self._cancellations[identifier].cancel()
        tasks=AITaskStore(self.db)
        with tasks.transaction() as conn:
            state=self.state(identifier)
            conn.execute('INSERT OR IGNORE INTO app_settings VALUES(?,?,?)',(self._stop_key(identifier),'1',now()))
            if state['state'] in ('preparing','authorized','running'):
                state['state']='cancelled'
                conn.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=?',(canonical(state),now(),self._key(identifier)))
        # Recover even grants/tasks created just before a process lost its journal update.
        for row in self.db.query('SELECT grant_id FROM ai_org_grants WHERE grant_id LIKE ?',('daily-'+identifier+'-%',)):tasks.revoke(row[0])

    def running(self,identifier):
        worker=self._workers.get(identifier)
        return bool(worker and worker.is_alive())

    def wait(self,identifier,timeout=10):
        worker=self._workers.get(identifier)
        if worker:worker.join(timeout)
        return self.state(identifier)

    def usage(self,identifier):
        state=self.state(identifier);rows=[]
        for task in state['tasks']:
            row=self.db.query_one('''SELECT t.task_id,t.document_id,t.state,t.error_code,(t.result_json IS NOT NULL) AS has_result,d.filename,c.usage_json,c.estimated_cost,c.reserved_cost,c.state AS call_state
                FROM ai_org_tasks t JOIN documents d ON d.id=t.document_id LEFT JOIN ai_org_calls c ON c.task_id=t.task_id WHERE t.task_id=?''',(task,))
            if row:
                item=dict(row)
                part=json.loads(self.db.scalar('SELECT request_json FROM ai_org_tasks WHERE task_id=?',(task,))).get('source_partition')
                item['source_partition']=part;rows.append(item)
        return rows
