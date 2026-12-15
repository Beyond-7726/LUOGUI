"""Task-scoped opt-in capability, checked again inside S1's dispatch transaction."""
from dataclasses import asdict,dataclass
from datetime import datetime,timezone
from decimal import Decimal
import json

from luojia.ai_task_store import TaskError,canonical
from luojia.organization_protocol import organization_context
from luojia.s6_preflight import PilotLimits,PriceSnapshot,prepare_plan
from luojia.sources import text_hash


def _now():return datetime.now(timezone.utc)


def recent(value):
    try:
        stamp=datetime.fromisoformat(value)
        if stamp.tzinfo is None:raise ValueError()
        age=(_now()-stamp).total_seconds()
        if not -300<=age<=86400:raise ValueError()
    except (ValueError,TypeError,OverflowError):raise TaskError('fresh_authorization_and_price_required') from None


def current_plan(store,task_id,price,limits):
    task=store.task(task_id);grant=store._grant(task['grant_id']);ap=grant['approval'];data=json.loads(task['request_json'])
    if grant['transport']!='cloud' or 'organization_context' not in data:raise TaskError('cloud_context_authorization_required')
    if (price.provider,price.model,price.version)!=(ap['provider'],ap['model'],ap['price_version']):raise TaskError('price_scope_mismatch')
    if (Decimal(price.input_per_million_cny),Decimal(price.output_per_million_cny))!=(Decimal(ap['input_price_per_million']),Decimal(ap['output_price_per_million'])):
        raise TaskError('price_scope_mismatch')
    if (limits.calls_per_document,limits.input_chars,limits.output_tokens,Decimal(limits.cost_cny))!=(ap['max_calls_per_document'],ap['max_input_chars'],ap['max_output_tokens'],Decimal(ap['total_cost_limit_cny'])):
        raise TaskError('plan_budget_scope_mismatch')
    recent(ap['approved_at']);recent(price.checked_at)
    # A capability is for this document; total call limits apply across its Grant.
    return prepare_plan(store.db,document_ids=[task['document_id']],provider=ap['provider'],model=ap['model'],endpoint=ap['endpoint'],
        purpose=grant['purpose'],limits=limits,price=price,parser_version=data['parser_version'],prompt_version=data['prompt_version'],
        organization_contexts={task['document_id']:organization_context(store.db,task['document_id'])},source_partition=data.get('source_partition'))


@dataclass(frozen=True)
class CloudAuthorization:
    task_id: str
    grant_id: str
    plan_hash: str
    confirmed_plan_hash: str
    grant_hash: str
    request_hash: str
    price: PriceSnapshot
    limits: PilotLimits
    enabled: bool = False

    def check(self,store,task_id,*,reserving=False):
        if self.enabled is not True or task_id!=self.task_id or self.plan_hash!=self.confirmed_plan_hash:
            raise TaskError('cloud_execution_not_authorized')
        if type(self.price) is not PriceSnapshot or type(self.limits) is not PilotLimits:raise TaskError('explicit_price_and_limits_required')
        self.price.validate();self.limits.validate()
        task=store.task(task_id);grant=store._grant(self.grant_id)
        if task['grant_id']!=self.grant_id or text_hash(canonical(grant))!=self.grant_hash or text_hash(task['request_json'])!=self.request_hash:
            raise TaskError('cloud_authorization_identity_mismatch')
        data=json.loads(task['request_json'])
        if data.get('dispatch_plan_hash')!=self.plan_hash:raise TaskError('task_plan_not_bound')
        store.request(task_id,check_context=True)
        plan=current_plan(store,task_id,self.price,self.limits)['manifest']
        if plan['plan_hash']!=self.plan_hash or not plan['source_and_budget_preflight_passed']:
            raise TaskError('approved_plan_changed_or_invalid')
        if canonical(grant.get('cloud_plan'))!=canonical({'manifest':plan,'confirmed_plan_hash':self.confirmed_plan_hash}):
            raise TaskError('persisted_cloud_plan_confirmation_required')
        calls=store.db.query('''SELECT t.request_json FROM ai_org_calls c JOIN ai_org_tasks t ON t.task_id=c.task_id
            WHERE c.grant_id=?''',(self.grant_id,))
        if any(json.loads(r['request_json']).get('dispatch_plan_hash')!=self.plan_hash for r in calls):
            raise TaskError('grant_already_used_for_other_plan')
        if reserving and len(calls)>=self.limits.calls_total:raise TaskError('total_call_limit_exceeded')


@dataclass(frozen=True)
class DispatchedCloudRequest:
    store: object
    task_id: str
    authorization: CloudAuthorization
    call_id: str
    origin: str
    cancellation: object

    def check(self,request,context):
        self.authorization.check(self.store,self.task_id)
        task=self.store.task(self.task_id)
        call=self.store.db.query_one('SELECT * FROM ai_org_calls WHERE call_id=? AND task_id=?',(self.call_id,self.task_id))
        if task['state']!='dispatched' or not call or call['state']!='dispatched' or call['origin']!=self.origin:
            raise TaskError('durable_dispatch_required')
        if task['cancel_at'] or self.cancellation.cancelled:raise TaskError('cancelled')
        if request!=self.store.request(self.task_id,check_context=True) or canonical(context)!=canonical(json.loads(task['request_json']).get('organization_context')):
            raise TaskError('outbound_request_scope_mismatch')


def confirm_cloud_plan(store,task_id,*,plan,confirmed_plan_hash,price,limits,enabled=False):
    """Host must obtain explicit user confirmation; this never creates a Grant."""
    if enabled is not True:raise TaskError('cloud_runtime_disabled')
    if type(price) is not PriceSnapshot or type(limits) is not PilotLimits:raise TaskError('explicit_price_and_limits_required')
    price.validate();limits.validate()
    expected=current_plan(store,task_id,price,limits)['manifest']
    supplied=plan.get('manifest',plan) if type(plan) is dict else None
    if supplied is None or canonical(supplied)!=canonical(expected) or confirmed_plan_hash!=expected['plan_hash']:raise TaskError('explicit_plan_confirmation_required')
    task=store.task(task_id);grant=store._grant(task['grant_id'])
    if canonical(grant.get('cloud_plan'))!=canonical({'manifest':expected,'confirmed_plan_hash':confirmed_plan_hash}):
        raise TaskError('persisted_cloud_plan_confirmation_required')
    auth=CloudAuthorization(task_id,task['grant_id'],expected['plan_hash'],confirmed_plan_hash,
        text_hash(canonical(grant)),text_hash(task['request_json']),price,limits,True)
    auth.check(store,task_id)
    return auth


def restore_cloud_authorization(store,task_id,*,enabled=False):
    task=store.task(task_id)
    if task['state']!='queued':raise TaskError('only_queued_authorization_can_be_restored')
    grant=store._grant(task['grant_id']);consent=grant.get('cloud_plan')
    if not consent:raise TaskError('persisted_cloud_plan_confirmation_required')
    plan=consent['manifest']
    return confirm_cloud_plan(store,task_id,plan=plan,confirmed_plan_hash=consent['confirmed_plan_hash'],
        price=PriceSnapshot(**plan['price']),limits=PilotLimits(**plan['limits']),enabled=enabled)


# Embedding has neither an organization response nor necessarily a document
# (a connection test sends fixed sample text). Keep its receipts in the existing
# app_settings namespace through AITaskStore transactions; do not install tables
# or manufacture organization documents/tasks to satisfy foreign keys.
def embedding_text_hash(texts):
    if type(texts) not in (list,tuple) or not texts or any(type(t) is not str or not t for t in texts):
        raise TaskError('invalid_embedding_texts')
    return text_hash(canonical(list(texts)))


def _embedding_endpoint(value):
    from urllib.parse import urlsplit
    if type(value) is not str or any(c.isspace() for c in value):raise TaskError('unsafe_embedding_endpoint')
    p=urlsplit(value)
    if p.scheme!='https' or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise TaskError('unsafe_embedding_endpoint')
    return value.rstrip('/')


def embedding_documents(db,identifiers):
    import hashlib
    from pathlib import Path
    if type(identifiers) not in (list,tuple) or len(identifiers)>50 or any(type(i) is not int or i<=0 for i in identifiers):
        raise TaskError('invalid_embedding_documents')
    result=[]
    for identifier in sorted(set(identifiers)):
        row=db.query_one('SELECT id,course_id,file_hash,stored_path FROM documents WHERE id=?',(identifier,))
        if not row:raise TaskError('embedding_source_changed')
        # Reuse the managed-file/path checks, then hash actual bytes, not just SQL.
        from luojia.document_open import resolve_document,STATE_OK
        target=resolve_document(identifier,db=db)
        if target.state!=STATE_OK:raise TaskError('embedding_source_changed')
        digest=hashlib.sha256()
        with Path(row['stored_path']).open('rb') as stream:
            for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
        if digest.hexdigest()!=row['file_hash']:raise TaskError('embedding_source_changed')
        result.append(dict(id=identifier,course_id=row['course_id'],file_hash=row['file_hash']))
    return result


def preview_embedding(store,*,batches,endpoint,model,purpose,document_ids=(),input_price,price_checked_at,budget):
    """Local preview only. No credentials, network, schema install or raw-text ledger."""
    if purpose not in ('document_index','query','connection_test') or type(model) is not str or not model.strip():
        raise TaskError('invalid_embedding_scope')
    if purpose=='connection_test' and document_ids or purpose!='connection_test' and not document_ids:
        raise TaskError('invalid_embedding_scope')
    if type(batches) not in (list,tuple) or not 1<=len(batches)<=1000:raise TaskError('invalid_embedding_batches')
    recent(price_checked_at)
    try:
        price=Decimal(input_price);limit=Decimal(budget)
        if not price.is_finite() or not limit.is_finite() or price<0 or limit<0:raise ValueError()
    except Exception:raise TaskError('invalid_embedding_price_or_budget') from None
    requests=[dict(text_hash=embedding_text_hash(batch),count=len(batch),
        token_reserve=sum(len(t.encode('utf-8')) for t in batch)+512) for batch in batches]
    reserve=sum(r['token_reserve'] for r in requests)*price/Decimal(1000000)
    if reserve>limit:raise TaskError('embedding_budget_insufficient')
    from urllib.parse import urlsplit
    endpoint=_embedding_endpoint(endpoint)
    plan=dict(version='remote-embedding-v1',provider=urlsplit(endpoint).netloc,endpoint=endpoint,model=model,purpose=purpose,
        documents=embedding_documents(store.db,document_ids),requests=requests,input_price=str(price),
        price_checked_at=price_checked_at,budget=str(limit),reserved_cost=str(reserve))
    plan['plan_hash']=text_hash(canonical(plan))
    return plan


def validate_embedding_plan(store,plan):
    if type(plan) is not dict or plan.get('version')!='remote-embedding-v1':raise TaskError('invalid_embedding_plan')
    if text_hash(canonical({k:v for k,v in plan.items() if k!='plan_hash'}))!=plan.get('plan_hash'):
        raise TaskError('embedding_plan_changed')
    if _embedding_endpoint(plan['endpoint'])!=plan['endpoint']:raise TaskError('invalid_embedding_plan')
    from urllib.parse import urlsplit
    if plan.get('provider')!=urlsplit(plan['endpoint']).netloc:raise TaskError('invalid_embedding_provider')
    if plan['purpose'] not in ('document_index','query','connection_test') or not plan['model'].strip():
        raise TaskError('invalid_embedding_scope')
    docs=plan['documents']
    if (plan['purpose']=='connection_test')!= (not docs):raise TaskError('invalid_embedding_scope')
    if embedding_documents(store.db,[d['id'] for d in docs])!=docs:raise TaskError('embedding_source_changed')
    recent(plan['price_checked_at'])
    price=Decimal(plan['input_price']);budget=Decimal(plan['budget'])
    if not price.is_finite() or not budget.is_finite() or min(price,budget)<0:raise TaskError('invalid_embedding_price_or_budget')
    if not 1<=len(plan['requests'])<=1000:raise TaskError('invalid_embedding_plan')
    for request in plan['requests']:
        if (type(request['count']) is not int or request['count']<=0 or type(request['token_reserve']) is not int
                or request['token_reserve']<512 or len(request['text_hash'])!=64):raise TaskError('invalid_embedding_plan')
    reserve=sum(r['token_reserve'] for r in plan['requests'])*price/Decimal(1000000)
    if reserve!=Decimal(plan['reserved_cost']) or reserve>budget:raise TaskError('embedding_budget_insufficient')


@dataclass(frozen=True)
class EmbeddingAuthorization:
    store: object
    grant_id: str
    plan_hash: str

    def dispatch(self,texts,*,endpoint,model,purpose,document_ids):
        return self.store.dispatch_embedding(self.grant_id,plan_hash=self.plan_hash,
            request_hash=embedding_text_hash(texts),endpoint=_embedding_endpoint(endpoint),model=model,
            purpose=purpose,document_ids=document_ids,request_count=len(texts),
            token_reserve=sum(len(t.encode('utf-8')) for t in texts)+512)


def confirm_embedding(store,*,plan,confirmed_plan_hash,confirmed=False):
    """Called only by a host that has displayed the plan and obtained explicit consent."""
    identifier=store.authorize_embedding(plan,confirmed_plan_hash=confirmed_plan_hash,confirmed=confirmed)
    return EmbeddingAuthorization(store,identifier,plan['plan_hash'])
