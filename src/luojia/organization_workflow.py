"""Explicit offline task-to-review workflow; only in-memory HTTP fixtures."""
import json
import asyncio
import threading

from luojia.ai_task_store import AITaskStore,canonical,now
from luojia.ai_suggestions import SuggestionService
from luojia.organization_protocol import OrganizationFixtureProvider,organization_context
from luojia.real_ingestion import Approval
from luojia.sources import text_hash


class OrganizationWorkflow:
    def __init__(self,db,transport):
        import httpx
        if type(transport) is not httpx.MockTransport:raise ValueError('offline_mock_transport_required')
        self._initialize(db);self.transport=transport

    def _initialize(self,db):
        self.db=db;self.tasks=AITaskStore(db);self.suggestions=SuggestionService(db)
        self._workers={};self._outcomes={};self._lock=threading.Lock()

    def start(self,task_id,*,timeout=30):
        """Return immediately so another UI request can cancel/revoke persistently."""
        with self._lock:
            current=self._workers.get(task_id)
            if current and current.is_alive():return False
            self._outcomes.pop(task_id,None)
            def work():
                try:outcome={'suggestion_ids':asyncio.run(self.run(task_id,timeout=timeout)),'error':None}
                except Exception as exc:outcome={'suggestion_ids':[],'error':str(exc) if isinstance(exc,ValueError) else 'worker_failed'}
                finally:self.db.conn.close()
                with self._lock:self._outcomes[task_id]=outcome
            thread=threading.Thread(target=work,name=getattr(self,'_worker_name','s6-fixture-worker'),daemon=False)
            self._workers[task_id]=thread;thread.start();return True

    def background_status(self,task_id):
        with self._lock:
            worker=self._workers.get(task_id)
            return {'running':bool(worker and worker.is_alive()),**self._outcomes.get(task_id,{'suggestion_ids':[],'error':None})}

    def wait(self,task_id,timeout=5):
        with self._lock:worker=self._workers.get(task_id)
        if worker:worker.join(timeout)
        return self.background_status(task_id)

    def enqueue(self,*,grant_id,document_id,request_key,dispatch_plan_hash=None,prompt_version='s6-organization-prompt-v1',source_partition=None):
        grant=self.tasks._grant(grant_id)
        context=organization_context(self.db,document_id)
        if text_hash(canonical(context))!=grant['context_hash']:raise ValueError('new_context_authorization_required')
        return self.tasks.enqueue(request_key=request_key,grant_id=grant_id,document_id=document_id,
            parser_version='s6-organization-source-v1',prompt_version=prompt_version,
            purpose=grant['purpose'],context_hash=grant['context_hash'],organization_context=context,dispatch_plan_hash=dispatch_plan_hash,source_partition=source_partition)

    async def run(self,task_id,*,timeout=30,cancellation=None):
        task=self.tasks.task(task_id);grant=self.tasks._grant(task['grant_id'])
        approval=Approval(**{**grant['approval'],'document_hashes':tuple(grant['approval']['document_hashes'])})
        await self.tasks.execute_fixture(task_id,OrganizationFixtureProvider(approval,self.transport),timeout=timeout,cancellation=cancellation)
        return self.suggestions.import_verified(task_id)

    async def regenerate(self,parent_id,*,request_key,timeout=30):
        parent=self.suggestions._row(parent_id);old=self.tasks.task(parent['task_id'])
        child=self.enqueue(grant_id=old['grant_id'],document_id=parent['document_id'],request_key=request_key)
        if child==old['task_id']:raise ValueError('new_generation_request_key_required')
        ids=await self.run(child,timeout=timeout)
        with self.tasks.transaction() as conn:
            conn.execute('INSERT OR IGNORE INTO ai_org_regenerations VALUES(?,?,?)',(parent_id,child,now()))
        return ids

    def tasks_page(self,*,after=0,limit=25):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('page_limit')
        rows=self.db.query('''SELECT t.rowid AS cursor,t.task_id,t.document_id,t.state,t.error_code,t.grant_id,t.created_at,
            c.usage_json,c.estimated_cost,c.reserved_cost,c.model_returned,c.origin,c.state AS call_state
            FROM ai_org_tasks t LEFT JOIN ai_org_calls c ON c.task_id=t.task_id
            WHERE t.rowid>? ORDER BY t.rowid LIMIT ?''',(after,limit))
        return [dict(r) for r in rows]
