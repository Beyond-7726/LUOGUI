"""User-facing ordinary-library organization: choose, consent, review."""
from dataclasses import asdict
from datetime import datetime,timezone
import json
import sqlite3
from uuid import uuid4

import streamlit as st

from luojia.daily_organization import DailyOrganization
from luojia.organization import OrganizationRepository
from luojia.s6_preflight import PriceSnapshot
from luojia.suggestion_workspace import SuggestionWorkspace
from luojia.ui.components import page_header
from luojia.research_notes import ResearchNotes

PRICE_SOURCE='https://api-docs.deepseek.com/zh-cn/quick_start/pricing/'


def service_for(db):
    if not hasattr(db,'daily_organizer'):db.daily_organizer=DailyOrganization(db)
    return db.daily_organizer


def render(db):
    service=service_for(db)
    page_header('AI 整理资料','选择资料，让 AI 推荐放置位置，由你确认。')
    if st.button('整批规划文件夹',key='daily_batch_filing'):
        selected=st.session_state.get('daily_handoff') or st.session_state.get('daily_documents')
        if selected:st.session_state.batch_filing_handoff=list(selected)
        st.session_state.page='batch_filing';st.rerun()
    if not service.available():
        st.info('首次启用会备份资料库，原文件不会改变。')
        if st.button('启用 AI 资料整理',key='daily_enable'):
            try:service.enable(confirmed=True);st.rerun()
            except (ValueError,OSError) as exc:st.error(str(exc))
        identifier=st.session_state.get('aic_doc')
        if type(identifier) is int and identifier>0 and st.button('返回资料与原文',key='aic_return_unavailable'):
            from luojia.workspace_navigation import show_original
            show_original(st.session_state,identifier);st.rerun()
        return
    if target:=st.session_state.pop('daily_tab_target',None):st.session_state.daily_tabs=target
    if notice:=st.session_state.pop('daily_recovery_notice',None):
        if notice['failed']:st.warning(notice['message'])
        else:st.success(notice['message'])
    batches=service.batches()
    if batches:
        latest=batches[0]['id'];summary=service.progress(latest)
        if st.session_state.get('daily_current') not in {b['id'] for b in batches}:st.session_state.daily_current=latest
        st.info(f"最近一次：{summary['documents_completed']} / {summary['total']} 份已完成。")

        if summary['recoverable']:_recovery_action(service,latest,'latest')
        if summary['suggestions'] and st.button('查看整理方案',key='daily_latest_results'):
            st.session_state.daily_result_batch=latest;st.session_state.daily_tab_target='整理方案';st.rerun()
    create,review,history=st.tabs(['开始整理','整理方案','历史记录'],key='daily_tabs',on_change='rerun')
    if create.open:
        with create:
            try:
                _prepare(service)
                current=st.session_state.get('daily_current')
                if current and service.state(current)['state'] in ('preparing','authorized','running'):
                    _current(service,current,namespace='create')
            except (ValueError,OSError,sqlite3.Error) as exc:st.error(str(exc))
    if review.open:
        with review:
            seed=st.session_state.pop('daily_review_target',None)
            if seed:
                st.session_state.daily_review_mode='逐条核对与审核';st.session_state.aic_doc=seed['document_id'];st.session_state.aic_detail=seed['suggestion_id']
                st.session_state.aic_status='';st.session_state.aic_kind='';st.session_state.aic_selected=[];st.session_state.pop('aic_preview',None)
            with st.expander('更多查看方式'):
                mode=st.radio('查看方式',['归类方案','按资料查看结果','逐条核对与审核'],format_func=lambda v:{'归类方案':'文件放在哪里','按资料查看结果':'查看摘要','逐条核对与审核':'逐条核对'}[v],key='daily_review_mode')
            try:
                if mode=='归类方案':
                    from luojia.pages.classification_plan import render as render_plan
                    render_plan(service)
                elif mode=='按资料查看结果':_results(service)
                else:
                    from luojia.pages.suggestion_center import _workspace
                    _workspace(SuggestionWorkspace(db))
            except (ValueError,OSError,sqlite3.Error) as exc:st.error('查看或审核未完成：'+str(exc))
    if history.open:
        with history:
            try:_history(service)
            except (ValueError,OSError,sqlite3.Error) as exc:st.error('任务记录暂不可用：'+str(exc))


def _prepare(service):
    try:config,public=service.configuration()
    except ValueError as exc:
        st.info(str(exc))
        if st.button('前往模型管理',key='daily_models'):
            st.session_state.page='models';st.rerun()
        return
    st.caption('使用模型：'+config.display_name)
    if st.session_state.get('daily_retry_notice'):st.warning('正在重新选择未完成资料。再次确认发送会产生新的调用费用，原费用和失败记录保留；不会覆盖已成功结果。')
    handoff=st.session_state.pop('daily_handoff',None)
    if handoff is not None:
        st.session_state.daily_documents=handoff;st.session_state.daily_query='';st.session_state.daily_folder='all'
    resume=st.session_state.get('daily_resume')
    retry=st.session_state.get('daily_retry_source');locked=bool(resume or retry)
    if locked:
        st.info('仅处理原队列中尚未发送的分段。请重新核对模型和发送内容后预览。' if resume else '仅重新发送所选失败分段，已完成分段不会重复发送。请重新预览发送内容。')
        if st.button('退出接续，重新选择资料',key='daily_resume_clear'):
            st.session_state.pop('daily_resume',None);st.session_state.pop('daily_retry_source',None);st.session_state.pop('daily_retry_notice',None);st.session_state.pop('daily_preview',None);st.rerun()
    org=OrganizationRepository(service.db)
    folders={'all':'全部资料','unfiled':'未归档资料',**{str(f['id']):f['path'] for f in org.folder_tree()}}
    if st.session_state.get('daily_folder','all') not in folders:st.session_state.daily_folder='all'
    with st.expander('按文件夹或文件名筛选'):
        folder=st.selectbox('待整理文件夹',list(folders),format_func=folders.get,key='daily_folder',disabled=locked)
        query=st.text_input('查找待整理资料',key='daily_query',placeholder='按文件名搜索；也可直接选择下面的资料')
    docs,total=org.list_documents(query=query,limit=500,folder_id=int(folder) if folder not in ('all','unfiled') else None,unfiled=folder=='unfiled',include_descendants=True)
    labels={d['id']:d['filename']+' · '+d['course_name'] for d in docs}
    if total>500:st.caption('当前显示前500份，请用文件名缩小范围。')
    if handoff is None and 'daily_documents' not in st.session_state and st.session_state.get('aic_doc') in labels:
        st.session_state.daily_documents=[st.session_state.aic_doc]
    # Keep a selection across filename/folder filters and across the 500-row view.
    kept=[]
    for did in st.session_state.get('daily_documents',[]):
        row=service.db.query_one('SELECT d.filename,c.name FROM documents d JOIN courses c ON c.id=d.course_id WHERE d.id=?',(did,))
        if row:labels[did]=row[0]+' · '+row[1];kept.append(did)
    st.session_state.daily_documents=kept
    if st.button('加入筛选结果（最多50份）',key='daily_select_filter',disabled=locked or not docs):
        st.session_state.daily_documents=list(dict.fromkeys([*kept,*[d['id'] for d in docs]]))[:service.MAX_DOCUMENTS]
    selected=st.multiselect('选择要整理的资料',list(labels),format_func=labels.get,key='daily_documents',max_selections=service.MAX_DOCUMENTS,disabled=locked,placeholder='选择文件')
    if not selected:
        st.caption('每次最多选择50份。')
    with st.expander('更换模型'):
        # 不再按供应商/模型名给死三选一（旧版只列 deepseek-flash / deepseek-v4-pro）。
        # 预设只作建议，任何模型名都能填；是否可用由执行时的真实返回决定。
        from luojia.providers import get_provider
        suggested=[m for m in get_provider(config.provider_key).models if m!=config.model_id]
        model=st.text_input('本次整理模型',value=config.model_id,key='daily_custom_model',
            help='默认取模型管理里当前的模型。供应商预设：'+('、'.join(suggested) or '无')+'。也可以填任意模型名。')
    from luojia.automatic_ai import usage_only_price
    price=usage_only_price(public,model)
    controls=json.dumps([selected,public,model,resume,retry],sort_keys=True)
    if controls!=st.session_state.get('daily_controls'):
        st.session_state.pop('daily_preview',None);st.session_state.daily_controls=controls
    st.caption('系统自动分段处理并记录Token用量；不需要设置费用额度。供应商收费和账户限制仍适用。')
    if st.button('下一步：确认发送',key='daily_preview_button',disabled=not selected):
        options=dict(price=price,budget='1',model=model,price_confirmed=True,output_tokens=None,
                     model_output_limit=min(8192,service.model_output_ceiling({**public,'model':model})))
        st.session_state.daily_preview=service.prepare_remaining(resume,**options) if resume else service.prepare_retry(retry,**options) if retry else service.prepare(selected,**options)
    preview=st.session_state.get('daily_preview')
    if not preview:return
    st.markdown('#### 本次处理范围')
    st.write('资料：'+'、'.join(dict.fromkeys(p['manifest']['documents'][0].get('filename','未知') for p in preview['plans'])))
    st.write(f"模型：{preview['model']} · 接收地址：{preview['config']['endpoint']}")
    st.caption('将按资料长度自动分段；已完成的结果保留，可停止后续处理。')
    st.caption('会将所选资料正文及文件夹、标签信息发送给上方模型。分析完成后，你仍需确认才会调整资料位置。')
    if not preview['valid']:
        st.error('预览未通过来源或任务范围检查，尚未授权。请检查原文件和未完成的任务。')
        if preview.get('preflight_errors'):st.warning('所选资料有正在处理或费用/结果待核对的请求。请先停止原队列并核对供应商用量；未知请求需确认费用风险后才能重新预览，程序不会自动重复发送。')
        for item in preview['plans']:
            for error in item['manifest']['preflight_errors']:
                st.caption('资料处理设置需要重新预览。' if error.get('code')=='automatic_output_budget_too_small' else str(error))
    with st.expander('查看实际发送内容'):
        for p in preview['plans']:
            for item in p['outbound_preview']:st.json(item['messages'])
    confirmed=st.checkbox('同意将上述资料发送给所示模型分析',key='daily_consent_'+preview['id'])
    if preview['valid'] and not confirmed:st.info('请勾选上方的发送同意，才能点击“同意并开始分析”。')
    if st.button('同意并开始分析',key='daily_start',disabled=not confirmed or not preview['valid']):
        state=service.authorize(preview,confirmed=confirmed)
        service.start(state['id']);st.session_state.daily_current=state['id'];st.session_state.pop('daily_history',None)
        st.session_state.pop('daily_preview',None);st.session_state.pop('daily_resume',None);st.session_state.pop('daily_retry_source',None);st.session_state.pop('daily_retry_notice',None);st.rerun()


def _recovery_action(service,identifier,namespace):
    pending=service.progress(identifier)['recoverable']
    if not pending:return
    st.info(f'{pending} 份资料的模型结果已保存在本机，但尚未显示为建议，可以直接找回，无需重新调用模型。')
    if st.button('找回已返回的整理建议（不调用模型）',key='daily_recover_saved_'+namespace+identifier):
        result=service.recover_saved_results(identifier,confirmed=True)
        message=f"已从本机找回 {len(result['recovered'])} 段/份结果、{result['suggestion_count']} 条建议。没有新增模型调用。"
        if result['failures']:message+=f"另有 {len(result['failures'])} 份未通过原文或结果复核；原结果和费用记录保留。"
        st.session_state.daily_recovery_notice=dict(failed=bool(result['failures']),message=message)
        if result['recovered']:st.session_state.daily_result_batch=identifier;st.session_state.daily_tab_target='整理方案'
        st.rerun()


def _results(service):
    from luojia.pages.suggestion_center import _stage,_preview
    from luojia.suggestion_workspace import KINDS,STATES
    batches=service.batches()
    if not batches:st.info('还没有整理任务，请先选择资料开始整理。');return
    ids=[b['id'] for b in batches]
    if st.session_state.get('daily_result_batch') not in ids:st.session_state.daily_result_batch=ids[0]
    identifier=st.selectbox('查看哪次整理结果',ids,format_func=lambda i:('最新 · ' if i==ids[0] else '历史 · ')+next(ResearchNotes.display_time(b['approved_at'])+' · '+b['model'] for b in batches if b['id']==i),key='daily_result_batch')
    summary=service.progress(identifier)
    st.write(f"本批范围已完成 {summary['documents_completed']} / {summary['total']} 份，保存 {summary['suggestions']} 条建议。")
    if identifier!=ids[0]:_recovery_action(service,identifier,'results')
    rows=service.result_rows(identifier)
    if not rows:
        st.info('这批还没有已保存建议。可在历史记录查看进行中、失败或中断原因。');return
    docs={r['document_id']:r['filename'] for r in rows}
    key='daily_result_document_'+identifier
    did=st.selectbox('选择资料查看整理结果',list(docs),format_func=lambda i:docs[i]+' · '+str(sum(r['document_id']==i for r in rows))+'条建议',key=key)
    if not did:return
    items=[r for r in rows if r['document_id']==did]
    st.subheader(docs[did]);st.caption('以下为本批已保存的AI建议；采用前会重新核验原文。原文文件保持不变。')
    choice='all'
    stages=[r for r in service.usage(identifier) if r['document_id']==did and r['source_partition']]
    if stages:
        st.caption('以下按原文顺序汇集本批分段建议，未完成段不代表已整理；不自动生成全文结论。审核与导出均保留段号。')
        st.write('本批处理范围：'+'、'.join(f"第{r['source_partition']['index']+1}/{r['source_partition']['total']}段" for r in stages))
        parts={r['task_id']:r['source_partition'] for r in stages}
        choice=st.selectbox('查看分段',['all',*parts],format_func=lambda t:'汇集全部已完成分段' if t=='all' else f"第{parts[t]['index']+1}/{parts[t]['total']}段",key='daily_result_part_'+identifier+str(did))
        if choice!='all':items=[r for r in items if r['task_id']==choice]
        st.caption('当前显示与下载范围：'+('汇集全部已完成分段' if choice=='all' else f"第{parts[choice]['index']+1}/{parts[choice]['total']}段"))
    context=[identifier,did,choice]
    if context!=st.session_state.get('daily_result_context'):
        st.session_state.daily_result_context=context;st.session_state.pop('aic_preview',None)
    try:
        report=service.result_markdown(identifier,did,task_id=None if choice=='all' else choice)
        st.download_button('下载本资料整理结果',report,file_name='organization-'+identifier[:8]+'-'+str(did)+('-'+choice[:8] if choice!='all' else '')+'.md',mime='text/markdown',key='daily_export_result')
    except ValueError:st.info('当前范围还没有可下载结果，或报告过大；可选择已完成分段分别下载。')
    workspace=SuggestionWorkspace(service.db)
    for row in items:
        with st.container(border=True):
            if stages:
                part=parts[row['task_id']];st.caption(f"第{part['index']+1}/{part['total']}段")
            st.markdown('**'+KINDS[row['kind']]+'** · '+STATES[row['status']])
            reviewed=json.loads(row['review_context'])['payload'] if row['review_context'] else None
            try:st.write(workspace.describe(row,payload=reviewed))
            except ValueError:st.caption('建议的标签或文件夹已经变化，请到逐条审核核对。')
    a,b=st.columns(2)
    content=[r for r in items if r['kind'] in ('overview','topic','keyword','knowledge_point','structure') and r['status']=='pending' and r['validity']=='current']
    if a.button('预览采用本资料的内容建议',key='daily_accept_content',disabled=not content):
        _stage([dict(suggestion_id=r['suggestion_id'],decision='accept') for r in content])
    if b.button('核对原文或修改建议',key='daily_review_document',disabled=not items):
        st.session_state.daily_review_target=dict(document_id=did,suggestion_id=items[0]['suggestion_id']);st.rerun()
    pending=st.session_state.get('aic_preview')
    if pending:
        evidence=[];seen=set()
        for action in pending['actions']:
            slices,warning=workspace.evidence(action['suggestion_id'])
            if warning:st.warning(warning)
            for item in slices:
                token=(item['block_id'],item['start'],item['end'])
                if token not in seen:evidence.append(item);seen.add(token)
        with st.expander('采用前核对原文依据',expanded=True):
            for item in evidence:st.caption(item['locator'] or item['section'] or '原文片段');st.code(item['text'],language=None)
        _preview(workspace,docs)
    if message:=st.session_state.pop('aic_flash',None):st.success(message)


def _current(service,identifier,namespace='history'):
    live=service.running(identifier)
    st.fragment(run_every=2 if live else None)(_current_body)(service,identifier,namespace,live)


def _current_body(service,identifier,namespace,watch=False):
    if watch and not service.running(identifier):st.rerun()
    _progress(service,identifier)
    state=service.state(identifier)
    if identifier!=service.batches()[0]['id']:_recovery_action(service,identifier,namespace)
    labels={'preparing':'准备中，尚未派发','authorized':'已授权，尚未派发','running':'正在整理','finished':'本批执行结束，请核对各资料的成功或失败状态','interrupted':'执行中断，需核对任务记录','cancelled':'已取消，授权已撤销'}
    if state['state']=='running' and not service.running(identifier):
        st.warning('上次执行尚未确认结束，请核对下方历史记录；不会自动重发。')
    else:st.info(labels.get(state['state'],state['state']))
    if st.button('刷新整理进度',key='daily_refresh_'+namespace+identifier):st.rerun()
    if state['state'] in ('preparing','authorized','running') and st.button('停止队列并撤销后续授权',key='daily_cancel_'+namespace+identifier):
        service.cancel(identifier);st.rerun()
    remaining=service.remaining(identifier)
    if remaining and not service.running(identifier):
        if st.button('继续未发送资料（'+str(len(remaining))+'份）',key='daily_resume_'+namespace+identifier):
            st.session_state.daily_resume=identifier;st.session_state.pop('daily_retry_source',None);st.session_state.daily_handoff=remaining;st.session_state.daily_tab_target='开始整理';st.session_state.pop('daily_preview',None);st.rerun()
        st.caption('接续使用新的发送预览，仅包含从未派发的资料；原队列已发送、失败或未知的请求不会自动重试。')
    child=service.db.get_setting(service._continuation_key(identifier),None)
    if child:
        st.caption('未发送资料已移交到后续队列：'+child[:8])
    completed=service.progress(identifier)['ready']
    if completed:
        st.success(f"{completed} 份资料已生成建议，请进入「整理方案」核对原文。")
        if st.button('定位最新建议',key='daily_result_'+namespace+identifier):
            ids=[r['suggestion_id'] for r in service.result_rows(identifier)]
            if ids:st.session_state.aic_detail=ids[0]
            st.session_state.aic_doc=0;st.session_state.aic_status='pending';st.session_state.daily_result_batch=identifier;st.session_state.daily_tab_target='整理方案';st.rerun()
    errors=[r.get('error') for r in state['results'] if r.get('error')]
    if errors:st.warning('部分资料未生成有效建议；不会自动重试。详情见历史记录。')
    if state.get('stop_reason') in ('output_truncated','output_incomplete_or_refused'):
        st.warning('已因模型输出不完整停止后续派发，避免整批连续失败。已发送请求可能计费；未发送资料可重新预览后接续，失败资料需另行选择，程序不会自动重试。')
    if state['state']=='running' and not service.running(identifier) and service.owner_alive(state) is not True:
        st.warning('上次窗口或处理进程已结束，剩余请求的结果尚未核对。已完成建议可以直接查看。')
        if st.button('核对中断状态（不重新发送）',key='daily_reconcile_'+namespace+identifier):
            service.reconcile(identifier,confirmed=True);st.rerun()
    if not service.running(identifier) and state['state'] in ('finished','cancelled','interrupted'):
        failed=[r for r in service.usage(identifier) if r['state'] in ('failed','unknown','timed_out','stale') or r['state']=='cancelled' and r['call_state'] in ('outcome_unknown','acknowledged_unknown')]
        if failed:
            uncertain=any(r['call_state']=='outcome_unknown' for r in failed)
            accepted=st.checkbox('我已核对供应商用量，接受重新发送可能产生额外费用',key='daily_retry_consent_'+namespace+identifier) if uncertain else False
            if st.button('重新选择未完成资料',key='daily_retry_'+namespace+identifier,disabled=uncertain and not accepted):
                selected=service.prepare_retry_selection(identifier,confirmed_unknown=accepted)
                st.session_state.daily_handoff=selected;st.session_state.daily_retry_source=identifier;st.session_state.daily_retry_notice=True;st.session_state.pop('daily_resume',None)
                st.session_state.pop('daily_preview',None);st.session_state.daily_tab_target='开始整理';st.rerun()


def _progress(service,identifier):
    p=service.progress(identifier);c=p['counts']
    partitioned=any(u['source_partition'] for u in service.units(service.state(identifier)))
    st.progress(c['completed']/p['steps_total'] if p['steps_total'] else 0,text=f"本批分段已完成 {c['completed']} / {p['steps_total']} 段" if partitioned else f"已生成建议 {c['completed']} / {p['total']} 份")
    st.caption('实际用量见“设置 → AI 使用统计”；未提供用量的调用不会按零消耗处理。')



def _history(service):
    batches=service.batches()
    if not batches:st.info('还没有已授权批次。打开页面不会自动调用模型。');return
    options={b['id']:b for b in batches}
    newest=batches[0]['id']
    st.caption('历史里保留旧失败记录。请核对批次；最新结果可直接从页面顶部进入。')
    if st.button('查看最新批次',key='daily_history_latest'):st.session_state.daily_history=newest
    statuses={'preparing':'准备中','authorized':'已授权','running':'处理中','finished':'已结束','interrupted':'中断待核对','cancelled':'已停止'}
    identifier=st.selectbox('整理批次',list(options),format_func=lambda i:('最新 · ' if i==newest else '历史 · ')+ResearchNotes.display_time(options[i]['approved_at'])+' · '+options[i]['model']+' · '+statuses.get(options[i]['state'],options[i]['state']),key='daily_history')
    _current(service,identifier)
    status_labels={'queued':'等待派发','dispatched':'已派发','completed':'已完成','failed':'失败','cancelled':'已取消','timed_out':'超时','unknown':'结果待核对','stale':'来源已变化'}
    errors={'quota_exhausted':'供应商返回账户额度不足，请检查供应商账户；不是应用内部预算。','provider_protocol_failed':'返回格式未通过检查','credential_unavailable':'凭据缺失或模型配置已变化','authentication_failed':'API Key认证失败','permission_denied':'供应商拒绝访问','rate_limited':'供应商限流','provider_transport_failed':'网络或传输失败','authorization_revoked':'授权已撤销',
        'output_truncated':'输出达到上限被截断；请调整输出上限并重新预览，不自动重试',
        'provider_refused_output':'模型拒绝输出；请核对资料内容与模型要求',
        'provider_output_incomplete':'模型未正常结束输出；本次不采用，不自动重试',
        'output_incomplete_or_refused':'旧版记录：输出未完成或模型拒绝；达到输出上限时可能被截断',
        'output_too_long':'返回内容超过长度限制；未采用不完整结果',
        'worker_interrupted':'上次窗口关闭或进程中断，结果待核对；不会自动重发',
        'invalid_organization_target':'AI返回的文件夹、标签或内容格式不符合本次整理要求，本次结果未采用；资料未移动。可仅选择失败资料重新预览并授权，重试可能再次收费。'}
    raw=service.usage(identifier)
    display=[]
    for row in raw:
        usage=json.loads(row['usage_json']) if row['usage_json'] else {}
        part=row['source_partition']
        display.append({'资料':row['filename']+(f" · 第{part['index']+1}/{part['total']}段" if part else ''),'状态':'已停止，结果待核对' if row['state']=='cancelled' and row['call_state'] in ('outcome_unknown','acknowledged_unknown') else status_labels.get(row['state'],row['state']),
            '输入Token':usage.get('prompt_tokens'),'输出Token':usage.get('completion_tokens'),
            '说明':errors.get(row['error_code'],row['error_code'])})
    simple=[{k:v for k,v in r.items() if k in ('资料','状态','输入Token','输出Token','说明')} for r in display]
    st.dataframe(simple,hide_index=True,use_container_width=True)
    with st.expander('查看技术详情'):
        st.dataframe(display,hide_index=True,use_container_width=True);st.json(raw)
    st.caption('用量来自供应商返回；未报告不代表零消耗。历史授权和调用记录保留。')
