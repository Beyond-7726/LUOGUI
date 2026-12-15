"""S1 durable authorization/task infrastructure. Explicit install, no UI/index writes.

Dispatch means a durable local send decision, not proof a remote server received it.
After that decision, uncertainty always retains the budget. This release exposes
only mock/HTTP-fixture execution; a production transport is deliberately absent.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3
from uuid import uuid4

from luojia.ingestion_ai import AnalysisRequest, MockAIProvider, validate_analysis
from luojia.original_preview import read_original
from luojia.real_ingestion import Approval, Cancellation, RealAIProvider, messages_for
from luojia.sources import SourceBlock, blocks_from_parsed, text_hash, validate_block


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def now():
    return datetime.now(timezone.utc).isoformat()


class TaskError(ValueError):
    pass


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ai_org_grants(
        grant_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, revoked_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS ai_org_tasks(
        task_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
        grant_id TEXT NOT NULL REFERENCES ai_org_grants(grant_id),
        document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        document_hash TEXT NOT NULL, request_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','dispatched','completed','failed','cancelled','timed_out','unknown','stale')),
        created_at TEXT NOT NULL, finished_at TEXT, cancel_at TEXT,
        error_code TEXT NOT NULL DEFAULT '', result_json TEXT)""",
    "CREATE INDEX IF NOT EXISTS ai_org_task_doc ON ai_org_tasks(document_id,document_hash)",
    """CREATE TABLE IF NOT EXISTS ai_org_calls(
        call_id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE,
        grant_id TEXT NOT NULL REFERENCES ai_org_grants(grant_id),
        document_hash TEXT NOT NULL, reserved_cost TEXT NOT NULL,
        usage_json TEXT, estimated_cost TEXT, origin TEXT NOT NULL,
        state TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
        model_returned TEXT)""",
    "CREATE INDEX IF NOT EXISTS ai_org_call_grant ON ai_org_calls(grant_id)",
    """CREATE TRIGGER IF NOT EXISTS ai_org_grant_snapshot_immutable
        BEFORE UPDATE OF grant_id,snapshot ON ai_org_grants
        BEGIN SELECT RAISE(ABORT,'immutable grant'); END""",
    """CREATE TRIGGER IF NOT EXISTS ai_org_grant_no_unrevoke
        BEFORE UPDATE OF revoked_at ON ai_org_grants WHEN OLD.revoked_at IS NOT NULL
        BEGIN SELECT RAISE(ABORT,'revocation is final'); END""",
    """CREATE TRIGGER IF NOT EXISTS ai_org_task_identity_immutable
        BEFORE UPDATE OF task_id,request_key,grant_id,document_id,document_hash,request_json ON ai_org_tasks
        BEGIN SELECT RAISE(ABORT,'immutable task identity'); END""",
)


@dataclass(frozen=True)
class Grant:
    approval: Approval
    document_ids: tuple[int, ...]
    purpose: str
    context_hash: str
    transport: str  # mock, local_model, cloud; never inferred from a model name.
    cloud_plan: dict | None = None  # Explicit confirmed plan, never inferred for old grants.


class AITaskStore:
    def __init__(self, db):
        self.db = db  # explicit injection, never opens the default user database

    @contextmanager
    def transaction(self):
        """Future review service may compose connection-level writes here.

        Public OrganizationRepository methods still require their own transaction;
        no S2 acceptance implementation or nested-commit workaround is added.
        """
        if self.db.conn.in_transaction:
            raise TaskError('independent_transaction_required')
        with self.db.transaction() as conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn

    def embedding_receipt(self, identifier):
        raw=self.db.get_setting('remote_embedding.grant.'+identifier)
        if not raw:raise TaskError('embedding_authorization_missing')
        return json.loads(raw)

    def _save_embedding(self,conn,identifier,record):
        conn.execute('''INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at''',
            ('remote_embedding.grant.'+identifier,canonical(record),now()))

    def authorize_embedding(self,plan,*,confirmed_plan_hash,confirmed=False):
        from luojia.cloud_authorization import validate_embedding_plan
        if confirmed is not True or confirmed_plan_hash!=plan.get('plan_hash'):
            raise TaskError('explicit_embedding_confirmation_required')
        # Detach the persisted consent from mutable caller-owned dictionaries.
        plan=json.loads(canonical(plan))
        with self.transaction() as conn:
            validate_embedding_plan(self,plan)
            identifier=uuid4().hex
            self._save_embedding(conn,identifier,dict(plan=plan,approved_at=now(),revoked_at=None,calls=[]))
        return identifier

    def revoke_embedding(self,identifier):
        with self.transaction() as conn:
            record=self.embedding_receipt(identifier)
            if not record['revoked_at']:record['revoked_at']=now()
            self._save_embedding(conn,identifier,record)

    def dispatch_embedding(self,identifier,*,plan_hash,request_hash,endpoint,model,purpose,document_ids,request_count,token_reserve):
        from luojia.cloud_authorization import validate_embedding_plan,recent
        with self.transaction() as conn:
            record=self.embedding_receipt(identifier);plan=record['plan']
            if record['revoked_at']:raise TaskError('embedding_authorization_revoked')
            validate_embedding_plan(self,plan);recent(record['approved_at'])
            if (plan_hash,endpoint,model,purpose)!=(plan['plan_hash'],plan['endpoint'],plan['model'],plan['purpose']):
                raise TaskError('embedding_authorization_scope_mismatch')
            if type(document_ids) not in (list,tuple) or any(type(i) is not int for i in document_ids) or sorted(set(document_ids))!=[d['id'] for d in plan['documents']]:
                raise TaskError('embedding_authorization_scope_mismatch')
            calls=record['calls'];index=len(calls)
            if any(c['state']!='completed' for c in calls):raise TaskError('embedding_call_requires_reconciliation')
            if index>=len(plan['requests']) or plan['requests'][index]['text_hash']!=request_hash:
                raise TaskError('embedding_request_not_authorized_or_already_used')
            request=plan['requests'][index]
            if (request_count,token_reserve)!=(request['count'],request['token_reserve']):
                raise TaskError('embedding_input_budget_scope_mismatch')
            fingerprint=text_hash(canonical(dict(endpoint=endpoint,model=model,purpose=purpose,
                documents=plan['documents'],request_hash=request_hash)))
            pending_key='remote_embedding.pending.'+fingerprint
            if self.db.get_setting(pending_key):raise TaskError('embedding_prior_call_requires_reconciliation')
            reserve=Decimal(request['token_reserve'])*Decimal(plan['input_price'])/Decimal(1000000)
            spent=sum((Decimal(c['cost'] if c['cost'] is not None else c['reserved_cost']) for c in calls),Decimal(0))
            if spent+reserve>Decimal(plan['budget']):raise TaskError('embedding_budget_insufficient')
            call_id=uuid4().hex
            calls.append(dict(call_id=call_id,state='dispatched',request_hash=request_hash,pending_key=pending_key,
                reserved_cost=str(reserve),cost=None,usage=None,started_at=now(),finished_at=None))
            self._save_embedding(conn,identifier,record)
            conn.execute('''INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at''',
                (pending_key,call_id,now()))
            return call_id

    def check_embedding_send(self,identifier,call_id):
        from luojia.cloud_authorization import validate_embedding_plan,recent
        record=self.embedding_receipt(identifier)
        if record['revoked_at']:raise TaskError('embedding_authorization_revoked')
        validate_embedding_plan(self,record['plan']);recent(record['approved_at'])
        if not any(c['call_id']==call_id and c['state']=='dispatched' for c in record['calls']):
            raise TaskError('embedding_durable_dispatch_required')

    def finish_embedding(self,identifier,call_id,*,valid,usage=None,model_returned=None,sent=True):
        with self.transaction() as conn:
            record=self.embedding_receipt(identifier);plan=record['plan']
            call=next((c for c in record['calls'] if c['call_id']==call_id),None)
            if not call or call['state']!='dispatched':raise TaskError('embedding_call_not_in_flight')
            tokens=usage if type(usage) is int and usage>=0 and model_returned==plan['model'] else None
            call.update(usage=tokens,model_returned=model_returned,finished_at=now())
            if tokens is not None:
                call['cost']=str(Decimal(tokens)*Decimal(plan['input_price'])/Decimal(1000000))
            ok=valid and model_returned==plan['model'] and not record['revoked_at']
            call['state']=('completed' if ok else 'failed') if tokens is not None else ('usage_unknown' if ok else 'outcome_unknown')
            if not sent:
                call.update(state='cancelled_before_send',cost='0')
            if record['revoked_at'] and sent:call['cancel_requested_at']=record['revoked_at']
            if tokens is not None or not sent:
                conn.execute('UPDATE app_settings SET value=?,updated_at=? WHERE key=? AND value=?',('',now(),call['pending_key'],call_id))
            if sum((Decimal(c['cost'] if c['cost'] is not None else c['reserved_cost']) for c in record['calls']),Decimal(0))>Decimal(plan['budget']):
                call['state']='budget_exceeded';ok=False
            self._save_embedding(conn,identifier,record)
            return ok

    def install(self):
        with self.transaction() as conn:
            version = self.db.get_setting('ai_org_schema_version')
            if version not in ('', '1'):
                raise TaskError('unsupported_schema_version')
            for statement in SCHEMA:
                conn.execute(statement)
            conn.execute("INSERT OR IGNORE INTO app_settings VALUES('ai_org_schema_version','1',?)", (now(),))

    def authorize(self, grant: Grant):
        grant.approval.validate()  # existing endpoint and finite budget validation
        if (not grant.purpose.strip() or grant.transport not in ('mock', 'local_model', 'cloud')
                or len(grant.context_hash) != 64 or any(c not in '0123456789abcdef' for c in grant.context_hash)
                or not grant.document_ids or any(type(i) is not int or i <= 0 for i in grant.document_ids)):
            raise TaskError('invalid_grant_scope')
        # Bind IDs and hashes as pairs. A hash elsewhere in the corpus is no ID authorization.
        documents = []
        for identifier in sorted(set(grant.document_ids)):
            row = self.db.query_one('SELECT file_hash FROM documents WHERE id=?', (identifier,))
            if not row or row[0] not in grant.approval.document_hashes:
                raise TaskError('document_scope_mismatch')
            documents.append([identifier, row[0]])
        data={'approval': asdict(grant.approval), 'documents': documents,
            'purpose': grant.purpose, 'context_hash': grant.context_hash, 'transport': grant.transport}
        if grant.cloud_plan is not None:
            consent=grant.cloud_plan
            if grant.transport!='cloud' or type(consent) is not dict or set(consent)!={'manifest','confirmed_plan_hash'}:
                raise TaskError('invalid_cloud_plan_confirmation')
            manifest=consent['manifest']
            if type(manifest) is not dict or manifest.get('plan_hash')!=consent['confirmed_plan_hash'] or text_hash(canonical({k:v for k,v in manifest.items() if k!='plan_hash'}))!=manifest.get('plan_hash'):
                raise TaskError('invalid_cloud_plan_confirmation')
            if (manifest.get('provider'),manifest.get('model'),manifest.get('endpoint'),manifest.get('purpose'))!=(grant.approval.provider,grant.approval.model,grant.approval.endpoint,grant.purpose):
                raise TaskError('cloud_plan_scope_mismatch')
            if sorted([[d['document_id'],d['document_hash']] for d in manifest.get('documents',[])])!=documents:
                raise TaskError('cloud_plan_scope_mismatch')
            data['cloud_plan']=consent
        snapshot = canonical(data)
        with self.transaction() as conn:
            old = conn.execute('SELECT snapshot FROM ai_org_grants WHERE grant_id=?', (grant.approval.approval_id,)).fetchone()
            if old and old[0] != snapshot:
                raise TaskError('grant_is_immutable')
            conn.execute('INSERT OR IGNORE INTO ai_org_grants VALUES(?,?,NULL)', (grant.approval.approval_id, snapshot))
        return grant.approval.approval_id

    def _grant(self, identifier, *, active=True):
        row = self.db.query_one('SELECT * FROM ai_org_grants WHERE grant_id=?', (identifier,))
        if not row or (active and row['revoked_at']):
            raise TaskError('authorization_revoked_or_missing')
        return json.loads(row['snapshot'])

    def revoke(self, identifier):
        with self.transaction() as conn:
            self._grant(identifier, active=False)
            conn.execute('UPDATE ai_org_grants SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL', (now(), identifier))
            # In-flight calls retain reservations and are requested to cancel.
            conn.execute("UPDATE ai_org_tasks SET cancel_at=? WHERE grant_id=? AND state='dispatched'", (now(), identifier))
            conn.execute("UPDATE ai_org_tasks SET state='cancelled',finished_at=?,error_code='authorization_revoked' WHERE grant_id=? AND state='queued'", (now(), identifier))

    def task(self, identifier):
        row = self.db.query_one('SELECT * FROM ai_org_tasks WHERE task_id=?', (identifier,))
        if not row:
            raise TaskError('task_missing')
        return dict(row)

    def enqueue(self, *, request_key, grant_id, document_id, parser_version, prompt_version,
                purpose, context_hash, organization_context=None,dispatch_plan_hash=None,source_partition=None):
        if not isinstance(request_key, str) or not 0 < len(request_key) <= 200 or not parser_version or not prompt_version:
            raise TaskError('invalid_request_identity')
        preview = read_original(self.db, document_id)
        if not preview.parsed:
            raise TaskError('source_not_parseable')
        row = self.db.query_one('SELECT file_hash FROM documents WHERE id=?', (document_id,))
        if not row or len(row[0]) != 64:
            raise TaskError('source_hash_required')
        blocks = blocks_from_parsed(preview.parsed, document_id=document_id, document_hash=row[0], parser_version=parser_version)
        if source_partition is not None:
            if organization_context is None or prompt_version not in ('s6-organization-prompt-v4','s6-organization-prompt-v8','s6-organization-prompt-v10'):raise TaskError('invalid_source_partition_scope')
            from luojia.organization_parts import select_partition
            blocks=select_partition(blocks,organization_context,source_partition)
        request = {'document_id': document_id, 'document_hash': row[0], 'parser_version': parser_version,
                   'prompt_version': prompt_version, 'purpose': purpose, 'context_hash': context_hash,
                   'blocks': [asdict(b) for b in blocks]}
        if source_partition is not None:request['source_partition']=source_partition
        if organization_context is not None:
            from luojia.organization_protocol import organization_context as current_context
            if canonical(current_context(self.db,document_id)) != canonical(organization_context) or text_hash(canonical(organization_context)) != context_hash:
                raise TaskError('organization_context_mismatch')
            request['organization_context']=organization_context
        if dispatch_plan_hash is not None:
            if not isinstance(dispatch_plan_hash,str) or len(dispatch_plan_hash)!=64 or any(c not in '0123456789abcdef' for c in dispatch_plan_hash):
                raise TaskError('invalid_dispatch_plan_hash')
            request['dispatch_plan_hash']=dispatch_plan_hash
        encoded = canonical(request)
        with self.transaction() as conn:
            grant = self._grant(grant_id)
            if ([document_id, row[0]] not in grant['documents'] or purpose != grant['purpose'] or context_hash != grant['context_hash']):
                raise TaskError('authorization_scope_mismatch')
            old = conn.execute('SELECT * FROM ai_org_tasks WHERE request_key=?', (request_key,)).fetchone()
            if old:
                if old['request_json'] != encoded or old['grant_id'] != grant_id:
                    raise TaskError('idempotency_key_conflict')
                return old['task_id']
            identifier = uuid4().hex
            conn.execute("""INSERT INTO ai_org_tasks(task_id,request_key,grant_id,document_id,document_hash,request_json,state,created_at)
                VALUES(?,?,?,?,?,?,'queued',?)""", (identifier, request_key, grant_id, document_id, row[0], encoded, now()))
            return identifier

    def request(self, task_id, *, check_context=False):
        task = self.task(task_id)
        data = json.loads(task['request_json'])
        blocks = tuple(SourceBlock(**{**b, 'transformations': tuple(b['transformations'])}) for b in data['blocks'])
        if not blocks or not all(validate_block(b).valid for b in blocks):
            raise TaskError('snapshot_integrity_failed')
        preview = read_original(self.db, task['document_id'])  # actual bytes, not just DB hash
        current = blocks_from_parsed(preview.parsed, document_id=task['document_id'], document_hash=task['document_hash'], parser_version=data['parser_version']) if preview.parsed else ()
        if 'source_partition' in data:
            if data['prompt_version'] not in ('s6-organization-prompt-v4','s6-organization-prompt-v8','s6-organization-prompt-v10'):raise TaskError('invalid_source_partition_scope')
            from luojia.organization_parts import select_partition
            current=select_partition(current,data['organization_context'],data['source_partition'])
        if current != blocks or self.db.scalar('SELECT file_hash FROM documents WHERE id=?', (task['document_id'],)) != task['document_hash']:
            raise TaskError('source_version_changed')
        if check_context and 'organization_context' in data:
            from luojia.organization_protocol import organization_context
            if canonical(organization_context(self.db,task['document_id']))!=canonical(data['organization_context']):
                raise TaskError('organization_context_changed')
        from luojia.organization_protocol import output_character_limit
        cap=64000
        if data['prompt_version'] in ('s6-organization-prompt-v3','s6-organization-prompt-v4','s6-organization-prompt-v7','s6-organization-prompt-v8','s6-organization-prompt-v9','s6-organization-prompt-v10'):
            cap=output_character_limit(data['prompt_version'],self._grant(task['grant_id'],active=False)['approval']['max_output_tokens'])
        if 'source_partition' in data:
            from luojia.organization_parts import PartRequest
            return PartRequest(task['document_id'],task['document_hash'],blocks,data['prompt_version'],cap,data['source_partition'])
        return AnalysisRequest(task['document_id'], task['document_hash'], blocks, data['prompt_version'], cap)

    def messages(self,task_id,request=None):
        request=request or self.request(task_id)
        data=json.loads(self.task(task_id)['request_json'])
        if 'organization_context' in data:
            from luojia.organization_protocol import organizing_messages
            return organizing_messages(request,data['organization_context'])
        return messages_for(request)

    def dispatch(self, task_id, *, origin):
        if origin not in ('mock', 'http_fixture'):
            raise TaskError('production_transport_not_enabled')
        return self._dispatch(task_id,origin=origin)

    def _dispatch(self,task_id,*,origin,authorization=None):
        from luojia.cloud_authorization import CloudAuthorization
        if origin not in ('mock','http_fixture','real_provider') or (origin=='real_provider' and type(authorization) is not CloudAuthorization):
            raise TaskError('cloud_authorization_required')
        with self.transaction() as conn:
            task = self.task(task_id)
            if task['state'] != 'queued' or task['cancel_at']:
                raise TaskError('task_not_dispatchable')
            grant = self._grant(task['grant_id'])
            if authorization is not None:
                if type(authorization) is not CloudAuthorization:raise TaskError('cloud_authorization_required')
                authorization.check(self,task_id,reserving=True)
            if grant['transport'] != ('mock' if origin == 'mock' else 'cloud'):
                raise TaskError('transport_scope_mismatch')
            request = self.request(task_id,check_context=True)
            approval = grant['approval']
            if conn.execute("SELECT 1 FROM ai_org_calls WHERE document_hash=? AND state IN ('dispatched','outcome_unknown')", (task['document_hash'],)).fetchone():
                raise TaskError('prior_call_requires_reconciliation')
            serialized = canonical(self.messages(task_id,request))
            if len(serialized) > approval['max_input_chars']:
                raise TaskError('input_limit_exceeded')
            count = conn.execute('SELECT COUNT(*) FROM ai_org_calls WHERE grant_id=? AND document_hash=?', (task['grant_id'], task['document_hash'])).fetchone()[0]
            if count >= approval['max_calls_per_document']:
                raise TaskError('call_limit_exceeded')
            reserve = (Decimal(len(serialized.encode()) + 512) * Decimal(approval['input_price_per_million']) + Decimal(approval['max_output_tokens']) * Decimal(approval['output_price_per_million'])) / Decimal(1000000)
            spent = sum((Decimal(r[0]) for r in conn.execute('SELECT COALESCE(estimated_cost,reserved_cost) FROM ai_org_calls WHERE grant_id=?', (task['grant_id'],))), Decimal(0))
            if spent + reserve > Decimal(approval['total_cost_limit_cny']):
                raise TaskError('cost_limit_exceeded')
            call_id = uuid4().hex
            conn.execute('INSERT INTO ai_org_calls(call_id,task_id,grant_id,document_hash,reserved_cost,origin,state,started_at) VALUES(?,?,?,?,?,?,?,?)',
                         (call_id, task_id, task['grant_id'], task['document_hash'], str(reserve), origin, 'dispatched', now()))
            conn.execute("UPDATE ai_org_tasks SET state='dispatched' WHERE task_id=?", (task_id,))
            return call_id

    def cancel(self, task_id):
        with self.transaction() as conn:
            task = self.task(task_id)
            if task['state'] == 'queued':
                conn.execute("UPDATE ai_org_tasks SET state='cancelled',cancel_at=?,finished_at=? WHERE task_id=?", (now(), now(), task_id))
            elif task['state'] == 'dispatched':
                conn.execute('UPDATE ai_org_tasks SET cancel_at=? WHERE task_id=?', (now(), task_id))

    def finish(self, task_id, *, state, response=None, usage=None, model_returned=None, error_code=''):
        if state not in ('completed', 'failed', 'cancelled', 'timed_out', 'unknown', 'stale'):
            raise TaskError('invalid_terminal_state')
        encoded = None
        if state == 'completed':
            validate_analysis(response, self.request(task_id,check_context=True))
            encoded = canonical(asdict(response))
        with self.transaction() as conn:
            task = self.task(task_id)
            if task['state'] != 'dispatched':
                raise TaskError('task_not_in_flight')
            grant = self._grant(task['grant_id'], active=False)
            cost = None
            # RC7_FIX4 §P0-A/§3.2：返回的 model 字段**只作记录**，不作失败判据。
            # 官方 DeepSeek 会把 deepseek-chat / deepseek-reasoner 都回写成
            # deepseek-flash（2026-12-08 实测），按名字比对会把正常调用判死；
            # 且没有供应商的明确证据时，也不能断言回写名就是底层推理模型身份。
            if isinstance(usage, dict):
                a, b = usage.get('prompt_tokens'), usage.get('completion_tokens')
                if type(a) is int and type(b) is int and a >= 0 and b >= 0:
                    ap = grant['approval']
                    cost = str((Decimal(a)*Decimal(ap['input_price_per_million']) + Decimal(b)*Decimal(ap['output_price_per_million'])) / Decimal(1000000))
                    if b > ap['max_output_tokens']:
                        state, encoded, error_code = 'failed', None, 'output_budget_violation'
            if task['cancel_at']:
                state, encoded, error_code = 'cancelled', None, 'cancel_requested'
            call_state = state if cost is not None else 'usage_unknown' if encoded is not None else 'outcome_unknown'
            conn.execute('UPDATE ai_org_calls SET usage_json=?,estimated_cost=?,state=?,finished_at=?,model_returned=? WHERE task_id=?',
                         (canonical(usage) if usage is not None else None, cost, call_state, now(), model_returned, task_id))
            conn.execute('UPDATE ai_org_tasks SET state=?,result_json=?,error_code=?,finished_at=? WHERE task_id=?', (state, encoded, error_code, now(), task_id))
        from luojia.ai_usage import UsageLedger
        UsageLedger(self.db).refresh()

    def result(self, task_id):
        task = self.task(task_id)
        if task['state'] != 'completed':
            raise TaskError('no_valid_result')
        try:
            request = self.request(task_id)
            from luojia.ingestion_ai import ProviderResponse
            data = json.loads(task['result_json'])
            # RealResponse may carry extra audit fields; the source validator uses
            # only its stable ProviderResponse contract.
            analysis=validate_analysis(ProviderResponse(data['text']), request)
            origin=self.db.scalar('SELECT origin FROM ai_org_calls WHERE task_id=?',(task_id,),None)
            if origin in ('http_fixture','real_provider'):
                from dataclasses import replace
                provenance='real_ai_suggestion' if origin=='real_provider' else 'http_fixture_ai_suggestion'
                analysis=replace(analysis,annotations={k:[{**item,'provenance':provenance} for item in items] for k,items in analysis.annotations.items()})
            return analysis
        except (ValueError, TypeError, KeyError):
            with self.transaction() as conn:
                conn.execute("UPDATE ai_org_tasks SET state='stale',error_code='source_invalid' WHERE task_id=?", (task_id,))
            raise TaskError('source_invalid') from None

    def recover(self):
        """Call only after the previous worker has stopped, not alongside it."""
        with self.transaction() as conn:
            conn.execute("UPDATE ai_org_calls SET state='outcome_unknown' WHERE task_id IN (SELECT task_id FROM ai_org_tasks WHERE state='dispatched')")
            conn.execute("UPDATE ai_org_tasks SET state='unknown',error_code='worker_interrupted',finished_at=? WHERE state='dispatched'", (now(),))

    async def execute_fixture(self, task_id, provider, *, timeout=10, cancellation=None):
        """No production network capability. Tests may use real adapter + HTTP fixture."""
        return await self._execute_provider(task_id,provider,timeout=timeout,cancellation=cancellation)

    async def execute_authorized(self,task_id,provider,authorization,*,timeout=30,cancellation=None):
        from luojia.cloud_organization import OrganizationCloudProvider
        from luojia.cloud_authorization import CloudAuthorization
        if type(provider) is not OrganizationCloudProvider or type(authorization) is not CloudAuthorization:
            raise TaskError('cloud_authorization_required')
        if provider.enabled is not True:raise TaskError('cloud_runtime_disabled')
        authorization.check(self,task_id)
        return await self._execute_provider(task_id,provider,timeout=timeout,cancellation=cancellation,authorization=authorization)

    async def _execute_provider(self,task_id,provider,*,timeout,cancellation,authorization=None):
        if not 0 < timeout <= 600:
            raise TaskError('invalid_timeout')
        from luojia.organization_protocol import OrganizationFixtureProvider, OrganizationProviderFailure
        from luojia.cloud_organization import OrganizationCloudProvider
        import httpx
        cloud_provider=type(provider) is OrganizationCloudProvider
        formal_fixture=type(provider) is OrganizationFixtureProvider or cloud_provider
        if cloud_provider:
            if authorization is None:raise TaskError('cloud_authorization_required')
            origin=provider.origin
        elif formal_fixture:
            origin='http_fixture'
        elif isinstance(provider, MockAIProvider):
            origin = 'mock'
        elif type(provider) is RealAIProvider and type(provider.http_transport) is httpx.MockTransport:
            origin = 'http_fixture'
        else:
            raise TaskError('production_transport_not_enabled')
        task = self.task(task_id)
        grant = self._grant(task['grant_id'])
        if (provider.provider_id, provider.model_id) != (grant['approval']['provider'], grant['approval']['model']):
            raise TaskError('provider_scope_mismatch')
        if origin in ('http_fixture','real_provider') and (provider.approval is None or canonical(asdict(provider.approval)) != canonical(grant['approval'])):
            raise TaskError('adapter_approval_mismatch')
        if task['state'] == 'completed':
            return self.result(task_id)  # local cache only; does not consume another call
        cancellation = cancellation or Cancellation()
        if cancellation.cancelled:
            self.cancel(task_id)
            raise TaskError('cancelled_before_dispatch')
        request = self.request(task_id,check_context=True)
        context=json.loads(self.task(task_id)['request_json']).get('organization_context')
        if formal_fixture != (context is not None):
            raise TaskError('organization_protocol_scope_mismatch')
        prior_adapter_calls = set()
        if origin == 'http_fixture' and not formal_fixture:
            prior_adapter_calls = {r['id'] for r in provider.ledger.export()['calls']}
        if authorization is not None:call_id=self._dispatch(task_id,origin=origin,authorization=authorization)
        else:call_id=self.dispatch(task_id, origin=origin)
        async def run():
            if self.task(task_id)['cancel_at'] or cancellation.cancelled:
                raise TaskError('cancelled')
            self._grant(task['grant_id'])
            if origin == 'mock':
                # Mock must be cooperative/short; this does not wrap blocking real I/O.
                return provider.analyze(request, timeout_seconds=timeout)
            if cloud_provider:
                from luojia.cloud_authorization import DispatchedCloudRequest
                guard=DispatchedCloudRequest(self,task_id,authorization,call_id,origin,cancellation)
                return await provider.analyze_async(request,timeout_seconds=timeout,organization_context=context,dispatch_guard=guard)
            if formal_fixture:
                return await provider.analyze_async(request,timeout_seconds=timeout,organization_context=context)
            return await provider.analyze_async(request, timeout_seconds=timeout)
        work = asyncio.create_task(run())
        deadline = asyncio.get_running_loop().time() + timeout
        response, usage, state, error = None, None, 'failed', 'provider_failed'
        try:
            while not work.done():
                if cancellation.cancelled or self.task(task_id)['cancel_at']:
                    raise TaskError('cancelled')
                if asyncio.get_running_loop().time() >= deadline:
                    raise TaskError('timed_out')
                await asyncio.sleep(.01)
            response = work.result()
            usage = getattr(response, 'usage', None)
            self.finish(task_id, state='completed', response=response, usage=usage, model_returned=getattr(response, 'model_returned', provider.model_id))
            return self.result(task_id)
        except BaseException as exc:
            code = str(exc) if isinstance(exc, TaskError) else getattr(exc, 'code', None) or ('cancelled' if isinstance(exc, asyncio.CancelledError) else 'provider_failed')
            if code == 'request_timeout':
                code = 'timed_out'
            returned_model=None
            if isinstance(exc,OrganizationProviderFailure):
                usage,returned_model=exc.usage,exc.model_returned
            if origin == 'http_fixture' and usage is None and not formal_fixture:
                # The existing adapter audits usage before rejecting invalid output.
                # Match only newly created calls for THIS request, never a prior fee.
                from luojia.build_vectors import canonical as adapter_canonical
                dedup = text_hash(adapter_canonical([asdict(request), provider.provider_id, provider.model_id]))
                audit = provider.ledger.export()
                ids = {t['id'] for t in audit['tasks'] if t['dedup'] == dedup}
                calls = [c for c in audit['calls'] if c['id'] not in prior_adapter_calls and c['task_id'] in ids]
                if len(calls) == 1 and calls[0]['usage_json']:
                    usage = json.loads(calls[0]['usage_json'])
            state = code if code in ('cancelled', 'timed_out') else 'failed'
            if self.task(task_id)['state'] == 'dispatched':
                self.finish(task_id, state=state, usage=usage, model_returned=returned_model,error_code=code)
            raise TaskError(code) from None
        finally:
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)
