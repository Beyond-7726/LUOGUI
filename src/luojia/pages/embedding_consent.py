"""Shared operation-bound consent; opening/rerunning the page never dispatches."""
import streamlit as st
from luojia.embedding_workflow import EmbeddingWorkflow,index_batches
from luojia.cloud_authorization import embedding_text_hash

STATES={'previewed':'等待核对和授权','authorizing':'正在登记授权','ready':'已授权，尚未发送',
    'running':'正在处理','completed':'本次处理已完成','failed':'本次未完成，请核对','cancelled':'后续授权已撤销',
    'interrupted':'任务已中断，需要核对'}


def render_request(db,*,slot,context,prepare,show_answer=False):
    service=EmbeddingWorkflow(db);key='emb_op_'+slot
    identifier=st.session_state.get(key)
    previous=service.get(identifier) if identifier else None
    busy=bool(previous and previous['state'] in ('running','authorizing'))
    st.markdown('#### 本次云端向量处理')
    price='0';budget='1';checked=True
    actual_context={**context,'usage_policy':'usage-only-v1'}
    st.caption('只统计用量，不设置应用费用额度。必须先核对接收模型和发送内容，再授权。供应商仍按其规则收费。')
    if st.button('生成本次发送预览',key=slot+'_preview',disabled=busy or not checked):
        try:
            new_id=prepare(service,actual_context,price,budget)
            if previous and previous['state'] in ('previewed','ready'):service.cancel(previous['id'])
            st.session_state[key]=new_id;identifier=new_id
        except (ValueError,ArithmeticError,OSError) as exc:
            st.error('无法生成预览，请检查资料是否可读、索引模型和范围是否一致。未发送云端请求。')
            st.caption('真实原因：'+type(exc).__name__+'：'+str(exc))
    if identifier:render_operation(db,identifier,slot=slot,context=actual_context,price_checked=checked,show_answer=show_answer)


def render_operation(db,identifier,*,slot,context,price_checked,show_answer=False):
    service=EmbeddingWorkflow(db)
    # Poll status only; never recreate grants, start a worker or retry a request.
    @st.fragment(run_every='2s' if service.active(identifier) else None)
    def panel():
        record=service.get(identifier);p=record['payload'];query=p['kind']=='query'
        st.info(STATES.get(record['state'],'状态待核对'))
        st.caption('预览时间：'+record['created_at']+'。本次计划与授权最多24小时有效，资料、问题、范围或模型改变后须重新预览。')
        plan=p['plans'][0]
        st.caption('接收服务：'+plan['provider']+' · '+plan['endpoint']+' · 模型：'+plan['model'])
        st.write('用途：'+('为本次问题生成查询向量' if query else '为本次所选资料建立／重建索引'))
        with st.expander(('实际检索范围' if query else '本次发送资料')+'：'+str(len(p['documents']))+'份'):
            st.text('\n'.join(d['course_name']+' / '+d['filename'] for d in p['documents']))
        if query:
            st.caption('向量服务仅接收以下问题文字，不接收原文片段或旧对话：');st.text(p['question'])
            llm=p['llm'];st.caption('随后回答模型：'+llm['name']+' · '+llm['model']+' · '+llm['endpoint'])
            if p.get('history'):
                st.caption('连续追问：以下完整历史还将发送给回答模型，不发送给向量服务。')
                with st.expander('核对本次追问历史'):
                    for item in p['history']:
                        st.text(('问题：' if item['role']=='user' else '回答：')+item['content'])
            else:st.caption('独立提问：不发送旧对话。')
            st.caption('回答模型接收本次问题、命中的原文片段及上方已预览的追问历史（如有）；费用由供应商按实际调用收取。')
        else:
            st.caption('将发送各文件解析后的全部索引文字，按计划分次处理；不是抽样，也不发送原文件二进制。共'+str(sum(len(x['requests']) for x in p['plans']))+'次请求。')
            if st.checkbox('查看具体发送文字（可选）',key=slot+'_inspect_'+identifier):
                n=st.selectbox('查看哪份资料',list(range(len(p['documents']))),format_func=lambda i:p['documents'][i]['filename'],key=slot+'_inspect_doc_'+identifier)
                try:
                    batches=index_batches(db,p['documents'][n]['id'])
                    batch=st.selectbox('查看哪次请求',list(range(len(batches))),format_func=lambda i:'第'+str(i+1)+'次',key=slot+'_inspect_batch_'+identifier)
                    if embedding_text_hash(batches[batch])!=p['plans'][n]['requests'][batch]['text_hash']:raise ValueError()
                    st.text('\n\n'.join(batches[batch]))
                except (ValueError,OSError,IndexError):st.warning('资料已变化，请重新预览，旧计划不会自动更新。')
        valid=price_checked
        if record['state'] in ('previewed','ready'):
            try:service._validate(record,context)
            except (ValueError,OSError,ArithmeticError):
                valid=False;st.warning('问题、范围、模型、资料或授权时效已变化，请重新预览；未自动发送。')
        if record['state']=='previewed':
            consent=st.checkbox('同意仅按以上计划向显示的向量服务发送文字',key=slot+'_consent_'+identifier)
            llm_consent=st.checkbox('同意向以上回答模型发送本次问题和所选范围内的命中片段（另计费用）'+('，以及上方预览的追问历史' if p.get('history') else ''),key=slot+'_llm_consent_'+identifier) if query else False
            blocked=not valid or not consent or (query and not llm_consent)
            with st.container(horizontal=True):
                start_now=st.button('授权并开始处理',key=slot+'_confirm_start',type='primary',disabled=blocked)
                with st.popover('稍后执行'):
                    st.caption('仅授权，暂不发送。之后仍需在有效期内点击开始。')
                    authorize_only=st.button('确认本次授权',key=slot+'_confirm',disabled=blocked)
            if start_now or authorize_only:
                try:
                    service.confirm(identifier,plan_hash=record['plan_hash'],context=context,confirmed=consent,llm_confirmed=llm_consent)
                except (ValueError,OSError,ArithmeticError):
                    st.error('授权未能完成，请重新核对发送范围。')
                else:
                    if not start_now:st.rerun()
                    try:service.start(identifier,context=context)
                    except (ValueError,OSError,ArithmeticError):st.warning('已授权，请核对任务状态。不会自动重试。')
                    else:st.rerun()
        if record['state']=='ready':
            if st.button('开始本次处理',key=slot+'_start',disabled=not valid):
                try:service.start(identifier,context=context);st.rerun()
                except (ValueError,OSError):st.warning('计划已变化或已经执行，请核对状态；不会重复开始。')
        if record['state'] in ('previewed','authorizing','ready','running','failed','interrupted'):
            if st.button('取消并撤销后续授权',key=slot+'_cancel'):
                service.cancel(identifier);st.rerun()
            st.caption('已完成的索引和已发出的请求不能被此按钮撤回；尚未发送的后续请求将停止。')
        if record['state']=='running' and not service.active(identifier):
            st.warning('当前窗口无法确认原任务仍在运行；不会自动恢复或重发。请停止后续授权并核对记录。')
        costs=service.costs(identifier)
        if record['grants']:
            st.caption('调用用量将记入设置中的AI使用统计；供应商未提供时显示不可用。')
        if record['results']:st.caption('已完成 '+str(len(record['results']))+' / '+str(len(p['documents']))+' 份资料；已完成结果保留。')
        if record.get('error'):st.warning(record['error'])
        if query and record['state']=='completed':
            if show_answer:
                from luojia.chat_store import ChatStore
                messages=ChatStore(db).ui_messages(record['result_session_id'])
                answer=next((m for m in reversed(messages) if m.get('role')=='assistant'),None)
                if answer:
                    from luojia.pages.chat import _render_assistant
                    _render_assistant(answer)
                    from luojia.pages.research_notes import render_save
                    render_save(db,answer.get('message_id'),slot='embedding_'+slot)
            elif st.button('刷新并查看回答',key=slot+'_show_answer'):st.rerun()
    panel()


def render_index_request(db,document_ids,*,kind,slot):
    context=dict(kind=kind,document_ids=list(document_ids))
    render_request(db,slot=slot,context=context,prepare=lambda service,ctx,price,budget:service.prepare(
        kind=kind,document_ids=list(document_ids),context=ctx,input_price=price,budget=budget))


def render_query_request(db,question,scope,*,slot,session_id=None,top_k=5,min_score=.5,filters=None,show_answer=False,continuous=False):
    context=dict(question=question.strip(),scope=scope.to_dict(),session_id=session_id,top_k=top_k,min_score=min_score)
    context['continuous']=bool(continuous)
    if filters is not None:context['filters']=filters
    render_request(db,slot=slot,context=context,show_answer=show_answer,
        prepare=lambda service,ctx,price,budget:service.prepare(kind='query',question=question,scope=scope,
            session_id=session_id,top_k=top_k,min_score=min_score,context=ctx,input_price=price,budget=budget,continuous=continuous))


def render_history(db,*,key,course_id=None):
    service=EmbeddingWorkflow(db)
    with st.expander('云端向量处理记录'):
        for record in service.recent(course_id=course_id):
            st.caption(record['created_at'][:19]+' · '+STATES.get(record['state'],'待核对')+' · '+str(len(record['payload']['documents']))+'份资料')
            with st.expander('本次范围和接收服务 · '+record['id'][:8]):
                payload=record['payload'];plan=payload['plans'][0]
                st.caption(('查询问题' if payload['kind']=='query' else '上传后索引' if payload['kind']=='upload' else '重建索引')+' · '+plan['provider']+' · '+plan['model'])
                st.text('\n'.join(d['course_name']+' / '+d['filename'] for d in payload['documents']))
                if payload['kind']=='query':st.text(payload['question'])
            costs=service.costs(record['id'])
            if not record['cancelled_at'] and record['state']!='completed':
                if st.button('撤销这次后续授权',key=key+'_revoke_'+record['id']):service.cancel(record['id']);st.rerun()
