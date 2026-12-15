"""One durable dispatch per approved call, no automatic retry or model fallback."""
import asyncio,time
from decimal import Decimal
import httpx
from luojia.ai_task_store import canonical
from luojia.cloud_authorization import recent
from luojia.cloud_organization import redact
from luojia.daily_organization import DailyOrganization
from luojia.organization import _transaction
from luojia.organization_protocol import decode_unique
from luojia.s6_preflight import decimal_value
from luojia.sources import text_hash


async def execute(service,cid,*,timeout=180):
    call=service.call(cid)
    if call['state']!='authorized':return call
    group=service.get(call['group_id']);snapshot=group['snapshot'];plan=call['plan']
    sent=False;received=False;secret=None;started=time.monotonic()
    try:
        expected='http_fixture' if service.transport is not None else 'real_provider'
        if group['origin']!=expected:raise ValueError('origin_changed')
        pricing=plan.get('pricing',snapshot['price'])
        recent(call['approved_at']);recent(pricing['checked_at']);service._current(snapshot,plan['document_ids'])
        cfg,_=DailyOrganization(service.db).configuration()
        if service.loader:secret=service.loader()
        else:
            from luojia.security import load_secret
            secret=load_secret(cfg.secret_ref)
        if not isinstance(secret,str) or not secret:raise ValueError('credential_unavailable')
        with _transaction(service.db) as c:
            if service.get(group['group_id'])['stopped']:return service.call(cid)
            service._current(snapshot,plan['document_ids'])
            # Pending reservations are already charged against the same group
            # ceiling. Recheck usage overruns before making the next decision.
            committed=service.committed_cost(group['group_id'])
            from luojia.automatic_ai import usage_only
            if not usage_only(pricing) and committed>Decimal(service.settings(group['group_id'])['budget']):raise ValueError('budget_exceeded')
            if c.execute("UPDATE batch_filing_calls SET state='dispatched' WHERE call_id=? AND state='authorized'",(cid,)).rowcount!=1:return service.call(cid)
        sent=True
        transport=service.transport if service.transport is not None else httpx.AsyncHTTPTransport(retries=0,trust_env=False)
        async with asyncio.timeout(timeout),httpx.AsyncClient(transport=transport,timeout=timeout,follow_redirects=False,trust_env=False) as client:
            async with client.stream('POST',snapshot['config']['endpoint'].rstrip('/')+'/chat/completions',headers={'Authorization':'Bearer '+secret},json=plan['payload']) as response:
                data=bytearray()
                async for part in response.aiter_bytes(chunk_size=65536):
                    if len(data)+len(part)>min(16*1024*1024,plan['payload']['max_tokens']*32+262144):raise ValueError('response_too_large')
                    data.extend(part)
                received=True
                if response.status_code!=200:
                    from luojia.provider_status import http_error
                    raise ValueError(http_error(response.status_code))
                outer=redact(decode_unique(data.decode('utf8')),secret)
        # 返回的 model 字段只作记录。旧版在这里用「字符串相等」拦截，实测会把
        # DeepSeek 官方（deepseek-chat → 回写 deepseek-flash）判成失败并冻结费用。
        # 价格可靠性改由「用户授权的地址+模型」与用量记录保证（RC7_FIX3 §P0-A）。
        usage=outer.get('usage')
        if type(usage) is dict and all(type(usage.get(k)) is int and usage[k]>=0 for k in ('prompt_tokens','completion_tokens')):
            price=pricing;cost=(Decimal(usage['prompt_tokens'])*decimal_value(price['input_per_million_cny'])+Decimal(usage['completion_tokens'])*decimal_value(price['output_per_million_cny']))/1000000
            service.db.execute('UPDATE batch_filing_calls SET usage_json=? WHERE call_id=?',(canonical(dict(prompt_tokens=usage['prompt_tokens'],completion_tokens=usage['completion_tokens'],estimated_cost=str(cost))),cid))
        choices=outer.get('choices')
        if type(choices) is not list or len(choices)!=1:raise ValueError('invalid_output')
        if choices[0].get('finish_reason')=='length':raise ValueError('output_incomplete')
        if choices[0].get('finish_reason')!='stop':raise ValueError('invalid_output')
        value=service.validate_output(redact(decode_unique(choices[0]['message']['content']),secret),plan,snapshot)
        with _transaction(service.db) as c:
            service._current(snapshot,plan['document_ids'])
            body=canonical(value)
            c.execute("UPDATE batch_filing_calls SET state='completed',result_json=?,result_hash=? WHERE call_id=? AND state='dispatched'",(body,text_hash(body),cid))
    except (Exception,asyncio.CancelledError) as exc:
        state='failed' if received or not sent else 'unknown'
        code='invalid_or_incomplete_response' if received else 'result_unknown' if sent else 'preflight_failed'
        if received and isinstance(exc,ValueError) and str(exc) in ('provider_http_error','model_mismatch','output_incomplete','invalid_output','provider_quota_exhausted','provider_rate_limited','provider_auth_failed'):code=str(exc)
        service.db.execute("UPDATE batch_filing_calls SET state=?,error_code=? WHERE call_id=? AND state IN ('authorized','dispatched')",(state,code,cid))
    finally:
        secret=None
        from luojia.ai_usage import UsageLedger
        UsageLedger(service.db).refresh()
        service.db.execute('UPDATE ai_usage_calls SET duration_ms=? WHERE usage_id=?',(int((time.monotonic()-started)*1000),'filing:'+cid))
    return service.call(cid)
