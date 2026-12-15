"""Read-only S6 planning. No authorization, dispatch, secrets or default database."""
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
from urllib.parse import urlsplit

from luojia.ai_task_store import canonical
from luojia.ingestion_ai import AnalysisRequest
from luojia.original_preview import read_original
from luojia.real_ingestion import messages_for
from luojia.sources import blocks_from_parsed, text_hash, validate_block


def decimal_value(value):
    if not isinstance(value,str):raise ValueError('explicit_decimal_string_required')
    try:result=Decimal(value)
    except InvalidOperation:raise ValueError('invalid_price_or_budget') from None
    if not result.is_finite() or result<0:raise ValueError('invalid_price_or_budget')
    return result


def https_url(value):
    if not isinstance(value,str) or value!=value.strip():raise ValueError('unsafe_endpoint')
    try:
        parsed=urlsplit(value);parsed.port
        valid=parsed.scheme=='https' and parsed.hostname and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
    except ValueError:valid=False
    if not valid:raise ValueError('unsafe_endpoint')


@dataclass(frozen=True)
class PilotLimits:
    calls_per_document: int
    calls_total: int
    input_chars: int
    output_tokens: int
    cost_cny: str

    def validate(self):
        if any(type(v) is not int or v<=0 for v in (self.calls_per_document,self.calls_total,self.input_chars,self.output_tokens)):
            raise ValueError('invalid_limits')
        decimal_value(self.cost_cny)


@dataclass(frozen=True)
class PriceSnapshot:
    provider: str
    model: str
    input_per_million_cny: str
    output_per_million_cny: str
    source_url: str
    checked_at: str
    version: str

    def validate(self):
        decimal_value(self.input_per_million_cny);decimal_value(self.output_per_million_cny)
        https_url(self.source_url)
        try:stamp=datetime.fromisoformat(self.checked_at)
        except (TypeError,ValueError):raise ValueError('price_timestamp_required') from None
        if stamp.tzinfo is None or not isinstance(self.version,str) or not self.version.strip():
            raise ValueError('price_snapshot_required')


def prepare_plan(db, *, document_ids, provider, model, endpoint, purpose, limits,
                 price=None, parser_version='s6-source-v1', prompt_version='s6-preparation-v1',organization_contexts=None,automatic_output_ceiling=None,source_partition=None):
    """Preview exact existing protocol; returns manifest and separate plaintext preview.

    Supplying a price is a proposal, never proof of a verified live price or consent.
    UTF-8 bytes + 512 is S1's reservation envelope, not measured input tokens.
    """
    if type(document_ids) not in (list,tuple) or not document_ids or len(document_ids)>100 or any(type(i) is not int or i<=0 for i in document_ids):
        raise ValueError('explicit_documents_required')
    if any(not isinstance(v,str) or not v.strip() for v in (provider,model,purpose,parser_version,prompt_version)):
        raise ValueError('explicit_processing_identity_required')
    if not isinstance(limits,PilotLimits):raise ValueError('explicit_limits_required')
    limits.validate();https_url(endpoint)
    if source_partition is not None and (len(document_ids)!=1 or organization_contexts is None or prompt_version not in ('s6-organization-prompt-v4','s6-organization-prompt-v8','s6-organization-prompt-v10')):
        raise ValueError('invalid_source_partition_scope')
    if automatic_output_ceiling is not None:
        if type(automatic_output_ceiling) is not int or not 1<=automatic_output_ceiling<=1000000 or len(document_ids)!=1 or price is None:raise ValueError('invalid_automatic_output_scope')
    if organization_contexts is not None:
        from luojia.organization_protocol import organization_context
        if type(organization_contexts) is not dict or set(organization_contexts)!=set(document_ids):raise ValueError('explicit_organization_contexts_required')
        for identifier,context in organization_contexts.items():
            if canonical(organization_context(db,identifier))!=canonical(context):raise ValueError('organization_context_changed')
    if price is not None:
        if not isinstance(price,PriceSnapshot):raise ValueError('explicit_price_snapshot_required')
        price.validate()
        if (price.provider,price.model)!=(provider,model):raise ValueError('price_model_scope_mismatch')
    documents=[];previews=[];errors=[];total=Decimal(0)
    for identifier in sorted(set(document_ids)):
        row=db.query_one('SELECT * FROM documents WHERE id=?',(identifier,))
        item=dict(document_id=identifier,valid=False)
        try:
            if row is None:raise ValueError('document_missing')
            original=read_original(db,identifier)
            digest=hashlib.sha256(original.data).hexdigest()
            if row['file_hash']!=digest:raise ValueError('original_hash_not_bound')
            if not original.parsed:raise ValueError('document_not_parseable')
            blocks=blocks_from_parsed(original.parsed,document_id=identifier,document_hash=digest,parser_version=parser_version)
            if not blocks or not any(b.text_snapshot.strip() for b in blocks) or not all(validate_block(b).valid for b in blocks):
                raise ValueError('empty_or_invalid_sources')
            if source_partition is not None:
                from luojia.organization_parts import select_partition
                blocks=select_partition(blocks,organization_contexts[identifier],source_partition)
            request=AnalysisRequest(identifier,digest,blocks,prompt_version,64000)
            if source_partition is not None:
                from luojia.organization_parts import PartRequest
                request=PartRequest(identifier,digest,blocks,prompt_version,64000,source_partition)
            if organization_contexts is not None:
                from luojia.organization_protocol import organizing_messages
                messages=organizing_messages(request,organization_contexts[identifier])
                item['organization_context_hash']=text_hash(canonical(organization_contexts[identifier]))
            else:messages=messages_for(request)
            serialized=canonical(messages)
            bound=len(serialized.encode('utf8'))+512
            reserve=None
            if price:
                if automatic_output_ceiling is not None:
                    input_cost=Decimal(bound)*decimal_value(price.input_per_million_cny)
                    output_price=decimal_value(price.output_per_million_cny)
                    remaining=decimal_value(limits.cost_cny)*1000000-input_cost
                    affordable=automatic_output_ceiling if output_price==0 else int((remaining/output_price).to_integral_value(rounding=ROUND_FLOOR))
                    limits=replace(limits,output_tokens=max(1,min(automatic_output_ceiling,affordable)))
                    if limits.output_tokens<512:errors.append(dict(document_id=identifier,code='automatic_output_budget_too_small'))
                reserve=(Decimal(bound)*decimal_value(price.input_per_million_cny)+Decimal(limits.output_tokens)*decimal_value(price.output_per_million_cny))/Decimal(1000000)
                total+=reserve*limits.calls_per_document
            item.update(filename=row['filename'],document_hash=digest,valid=True,
                blocks=[dict(source_block_id=b.source_block_id,snapshot_hash=b.text_hash,ordinal=b.ordinal,
                             codepoints=len(b.text_snapshot),page_no=b.page_no,section=b.section,locator=b.locator,
                             snapshot_type=b.snapshot_type,normalization_version=b.normalization_version,
                             transformations=b.transformations) for b in blocks],
                message_hash=text_hash(serialized),message_chars=len(serialized),input_reservation_bound=bound,
                reserved_cost_per_call_cny=str(reserve) if reserve is not None else None)
            previews.append(dict(document_id=identifier,document_hash=digest,message_hash=item['message_hash'],messages=messages))
            if len(serialized)>limits.input_chars:errors.append(dict(document_id=identifier,code='full_message_input_limit_exceeded'))
        except (ValueError,OSError) as exc:
            # Do not export filesystem paths or opaque parser errors into a plan.
            known={'document_missing','original_hash_not_bound','document_not_parseable','empty_or_invalid_sources'}
            code=str(exc) if str(exc) in known else 'source_unavailable_or_changed'
            item['error']=code;errors.append(dict(document_id=identifier,code=code))
        documents.append(item)
    planned_calls=len(documents)*limits.calls_per_document
    if planned_calls>limits.calls_total:errors.append(dict(code='total_call_limit_exceeded'))
    if price is None:errors.append(dict(code='price_snapshot_missing'))
    elif total>decimal_value(limits.cost_cny):errors.append(dict(code='total_cost_limit_exceeded'))
    manifest=dict(version='s6-organization-plan-v1' if organization_contexts is not None else 's6-offline-plan-v1',provider=provider,model=model,endpoint=endpoint,purpose=purpose,
        parser_version=parser_version,prompt_version=prompt_version,limits=asdict(limits),
        price=asdict(price) if price else None,documents=documents,planned_calls=planned_calls,
        total_reservation_cny=str(total) if price and all(d['valid'] for d in documents) else None,
        preflight_errors=errors,source_and_budget_preflight_passed=not errors,
        authorized=False,real_dispatch_enabled=False,
        execution_blockers=['fresh_authorization_required','S1_production_dispatch_disabled',
            'S2_only_imports_mock_tasks','human_protocol_not_frozen'])
    manifest['plan_hash']=text_hash(canonical(manifest))
    if source_partition is not None:manifest['source_partition']=source_partition
    if organization_contexts is not None:
        from luojia.organization_protocol import organization_options
        manifest['request_options']=organization_options(provider,limits.output_tokens)
        manifest['execution_blockers'][2]='S2_real_provider_import_disabled'
        manifest['plan_hash']=text_hash(canonical({k:v for k,v in manifest.items() if k!='plan_hash'}))
    return dict(manifest=manifest,outbound_preview=previews)
