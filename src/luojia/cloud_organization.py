"""Opt-in cloud transport and single-ledger workflow. No default credentials/UI."""
from dataclasses import replace
import ipaddress
import json
from urllib.parse import urlsplit

import httpx

from luojia.ai_task_store import AITaskStore,TaskError,now
from luojia.ai_suggestions import SuggestionService
from luojia.cloud_authorization import CloudAuthorization,DispatchedCloudRequest,restore_cloud_authorization
from luojia.organization_protocol import organizing_messages,decode_organization_http,OrganizationProviderFailure,decode_unique,canonical,organization_options,response_byte_limit
from luojia.organization_workflow import OrganizationWorkflow
from luojia.real_ingestion import Approval


def public_cloud_endpoint(endpoint):
    host=urlsplit(endpoint).hostname
    if not host or host.lower()=='localhost' or host.lower().endswith(('.localhost','.invalid','.local')):
        raise TaskError('public_cloud_endpoint_required')
    try:
        address=ipaddress.ip_address(host)
    except ValueError:return
    if not address.is_global:raise TaskError('public_cloud_endpoint_required')


def redact(value,secret):
    if isinstance(value,str):return value.replace(secret,'[REDACTED]')
    if isinstance(value,list):return [redact(v,secret) for v in value]
    if isinstance(value,dict):
        result={}
        for key,item in value.items():
            safe=key.replace(secret,'[REDACTED]')
            if safe in result:raise OrganizationProviderFailure('provider_protocol_failed')
            result[safe]=redact(item,secret)
        return result
    return value


class OrganizationCloudProvider:
    """真实网络出口。

    ``provider_id`` / ``model_id`` 是**用户当前实际选择的配置**，必须由调用方独立传入，
    绝不从 ``approval`` 复制。RC7_FIX4 §P0-A：一旦从授权对象复制，``AITaskStore`` 里的
    授权范围比较就退化成自比较（左值恒等于右值），校验永不触发。
    """
    def __init__(self,approval,credential_loader,*,provider_id,model_id,enabled=False,transport=None):
        approval.validate()
        if transport is not None and type(transport) is not httpx.MockTransport:raise TaskError('unsupported_transport_override')
        # 实际配置缺失时明确拒绝，不静默回落到授权对象。
        if type(provider_id) is not str or not provider_id.strip():raise TaskError('actual_provider_config_missing')
        if type(model_id) is not str or not model_id.strip():raise TaskError('actual_model_config_missing')
        self.approval=approval;self.provider_id=provider_id;self.model_id=model_id
        self.credential_loader=credential_loader;self.enabled=enabled;self.transport=transport
    @property
    def origin(self):return 'http_fixture' if self.transport is not None else 'real_provider'

    async def analyze_async(self,request,*,timeout_seconds,organization_context,dispatch_guard):
        if self.enabled is not True:raise TaskError('cloud_runtime_disabled')
        if self.transport is not None and type(self.transport) is not httpx.MockTransport:raise TaskError('unsupported_transport_override')
        if type(dispatch_guard) is not DispatchedCloudRequest or dispatch_guard.origin!=self.origin:raise TaskError('durable_dispatch_required')
        if type(timeout_seconds) not in (int,float) or not 0<timeout_seconds<=600:raise TaskError('invalid_timeout')
        if self.transport is None:
            public_cloud_endpoint(self.approval.endpoint)
            public_cloud_endpoint(dispatch_guard.authorization.price.source_url)
        key=None
        try:
            dispatch_guard.check(request,organization_context)
            try:key=self.credential_loader()
            # 凭据加载器同时承担「执行时重新核对实际配置」的职责（daily_organization）。
            # 只放行已知的配置类错误码：其余一律归一为 credential_unavailable，
            # 否则任意异常文本（可能夹带凭据）会原样出现在错误记录里。
            except TaskError as exc:
                code=str(exc)
                raise TaskError(code if code in ('model_config_changed','model_config_unavailable') else 'credential_unavailable') from None
            except Exception:raise TaskError('credential_unavailable') from None
            if not isinstance(key,str) or not key:raise TaskError('credential_unavailable')
            dispatch_guard.check(request,organization_context)  # Revocation during credential lookup.
            transport=self.transport if self.transport is not None else httpx.AsyncHTTPTransport(retries=0,trust_env=False)
            async with httpx.AsyncClient(transport=transport,timeout=timeout_seconds,follow_redirects=False,trust_env=False) as client:
                async with client.stream('POST',self.approval.endpoint.rstrip('/')+'/chat/completions',
                    headers={'Authorization':'Bearer '+key},json={'model':self.model_id,'messages':organizing_messages(request,organization_context),
                    **organization_options(self.provider_id,self.approval.max_output_tokens)}) as response:
                    body=bytearray()
                    async for part in response.aiter_bytes(chunk_size=65536):
                        if len(body)+len(part)>response_byte_limit(request):raise OrganizationProviderFailure('provider_response_too_large')
                        body.extend(part)
                    # Never persist headers or unfiltered response content.
                    if 300<=response.status_code<400:raise OrganizationProviderFailure('provider_redirect_refused')
                    if response.status_code>=400:
                        raise OrganizationProviderFailure({401:'authentication_failed',402:'quota_exhausted',403:'permission_denied',429:'rate_limited',503:'service_unavailable'}.get(response.status_code,'provider_http_error'))
                    decoded=decode_unique(bytes(body).decode('utf8'))
                    if isinstance(decoded,dict) and isinstance(decoded.get('choices'),list):
                        for choice in decoded['choices']:
                            message=choice.get('message') if isinstance(choice,dict) else None
                            if isinstance(message,dict) and isinstance(message.get('content'),str):
                                try:inner=decode_unique(message['content'])
                                except (ValueError,RecursionError):pass  # Decoder rejects it and retains reported usage.
                                else:message['content']=canonical(redact(inner,key))
                    safe=canonical(redact(decoded,key))
                    copied=httpx.Response(response.status_code,content=safe.encode('utf8'))
            result=decode_organization_http(copied,request,organization_context,self.model_id)
            return replace(result,observation_kind=self.origin)
        except (TaskError,OrganizationProviderFailure):raise
        except Exception as exc:
            raise OrganizationProviderFailure('request_timeout' if isinstance(exc,httpx.TimeoutException) else 'provider_transport_failed') from None
        finally:key=None


class ControlledOrganizationWorkflow(OrganizationWorkflow):
    """Host must opt in and register a task-specific confirmed capability."""
    def __init__(self,db,credential_loader,*,enabled=False,transport=None,actual_config=None):
        if transport is not None and type(transport) is not httpx.MockTransport:raise TaskError('unsupported_transport_override')
        self._initialize(db)
        self._worker_name='s6-controlled-worker'
        self.credential_loader=credential_loader;self.enabled=enabled;self.transport=transport;self.authorizations={}
        #: 无参可调用对象，返回用户**当前**实际选择的 {'provider','model','endpoint'}。
        #: 与授权范围彼此独立；未注入或取不到时 run() 明确拒绝，绝不回落到 approval。
        self.actual_config=actual_config

    def _actual(self):
        """独立读取实际配置。

        返回 ``(value, code)``：``value`` 为 None 表示不可得（**不是「与授权一致」**），
        ``code`` 是明确的失败原因（加载器可抛 ``TaskError`` 指定）。
        """
        if self.actual_config is None:return None,'actual_model_config_missing'
        try:value=self.actual_config()
        except TaskError as exc:
            code=str(exc)
            return None,code if code in ('model_config_changed','model_config_unavailable') else 'actual_model_config_missing'
        except Exception:return None,'actual_model_config_missing'
        if type(value) is not dict:return None,'actual_model_config_missing'
        provider,model=value.get('provider'),value.get('model')
        if type(provider) is not str or not provider.strip():return None,'actual_provider_config_missing'
        if type(model) is not str or not model.strip():return None,'actual_model_config_missing'
        endpoint=value.get('endpoint')
        return {'provider':provider,'model':model,'endpoint':endpoint if type(endpoint) is str else None},None

    def _mark_rejected(self,task_id,code):
        """未派发就被拒的任务标记为 failed，并撤销授权。

        否则 ``OrganizationWorkflow`` 的收尾会把仍处于 queued 的任务记成
        「用户取消」（cancelled），掩盖真实的授权范围问题。
        """
        try:
            task=self.tasks.task(task_id)
            with self.tasks.transaction() as conn:
                conn.execute("UPDATE ai_org_tasks SET state='failed',error_code=?,finished_at=? WHERE task_id=? AND state='queued'",(code,now(),task_id))
                conn.execute('UPDATE ai_org_grants SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL',(now(),task['grant_id']))
        except Exception:pass

    def register(self,authorization):
        if type(authorization) is not CloudAuthorization:raise TaskError('cloud_authorization_required')
        authorization.check(self.tasks,authorization.task_id)
        self.authorizations[authorization.task_id]=authorization

    def restore(self,task_id):
        self.register(restore_cloud_authorization(self.tasks,task_id,enabled=self.enabled))

    def enqueue(self,*,grant_id,document_id,request_key,dispatch_plan_hash=None,prompt_version='s6-organization-prompt-v1',source_partition=None):
        if not dispatch_plan_hash:raise TaskError('explicit_dispatch_plan_required')
        return super().enqueue(grant_id=grant_id,document_id=document_id,request_key=request_key,dispatch_plan_hash=dispatch_plan_hash,prompt_version=prompt_version,source_partition=source_partition)

    async def run(self,task_id,*,timeout=30,cancellation=None):
        task=self.tasks.task(task_id)
        if task['state']=='completed':return self.suggestions.import_verified(task_id)
        if self.enabled is not True:raise TaskError('cloud_runtime_disabled')
        authorization=self.authorizations.get(task_id)
        if authorization is None:raise TaskError('cloud_authorization_required')
        grant=self.tasks._grant(task['grant_id'])
        approval=Approval(**{**grant['approval'],'document_hashes':tuple(grant['approval']['document_hashes'])})
        # 授权范围校验：实际配置 vs 授权范围，两侧独立取值。
        # 全部在构造 provider 之前完成，因此不一致时网络请求为零。
        actual,code=self._actual()
        if code is None:
            if (actual['provider'],actual['model'])!=(approval.provider,approval.model):
                code='authorization_scope_mismatch'
            elif actual['endpoint'] is not None and actual['endpoint']!=approval.endpoint:
                code='authorization_scope_mismatch'
        if code is not None:
            self._mark_rejected(task_id,code)
            raise TaskError(code)
        provider=OrganizationCloudProvider(approval,self.credential_loader,
            provider_id=actual['provider'],model_id=actual['model'],enabled=True,transport=self.transport)
        await self.tasks.execute_authorized(task_id,provider,authorization,timeout=timeout,cancellation=cancellation)
        return self.suggestions.import_verified(task_id)

    async def regenerate(self,*a,**kw):
        raise TaskError('new_generation_requires_explicit_preview_and_authorization')

    async def regenerate_authorized(self,parent_id,new_task_id,*,timeout=30):
        parent=self.suggestions._row(parent_id);task=self.tasks.task(new_task_id)
        if task['document_id']!=parent['document_id'] or new_task_id==parent['task_id']:
            raise TaskError('regeneration_requires_new_task_same_document')
        ids=await self.run(new_task_id,timeout=timeout)
        with self.tasks.transaction() as conn:
            conn.execute('INSERT OR IGNORE INTO ai_org_regenerations VALUES(?,?,?)',(parent_id,new_task_id,now()))
        return ids
