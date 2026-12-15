"""Two-document cloud analysis: explicit quotes, prices, dispatch and review."""
import asyncio,json
from datetime import datetime,timezone
from html import escape
from uuid import uuid4
import streamlit as st
from luojia.pair_analysis import PairAnalysis
from luojia.knowledge_relations import KINDS
from luojia.organization import OrganizationRepository
from luojia.s6_preflight import PriceSnapshot
from luojia.saved_searches import canonical,digest
from luojia.research_notes import ResearchNotes

STATES={'authorized':'待发送','dispatched':'已派发，结果待确认','completed':'已完成','failed':'发送前失败','unknown':'结果或有效性待确认','cancelled':'已取消'}


def render(repo):
    if not hasattr(repo.db,'pair_analyzer'):repo.db.pair_analyzer=PairAnalysis(repo.db)
    service=repo.db.pair_analyzer
    with st.expander('AI分析两份资料的联系',key='pair_ai_panel'):
        st.caption('只发送你选择的双方连续原文。模型提出的关系是待审核候选，不直接写入正式联系。每次授权最多调用一次，不自动重试。')
        if not service.available():
            st.info('首次启用会先备份数据库。打开面板不会读取原文、密钥或调用模型。')
            if st.button('启用双资料AI分析',key='pair_enable'):service.enable(confirmed=True);st.rerun()
            return
        try:_prepare(service)
        except (ValueError,OSError) as exc:st.error(str(exc))
        _history(service)


def _prepare(service):
    from luojia.daily_organization import DailyOrganization
    try:cfg,public=DailyOrganization(service.db).configuration()
    except ValueError as exc:st.info(str(exc));return
    st.caption('本次模型：'+public['provider']+' / '+public['model']+' · '+public['endpoint'])
    query=st.text_input('查找分析资料',key='pair_doc_query')
    docs,total=OrganizationRepository(service.db).list_documents(query=query,limit=500)
    labels={d['id']:d['filename'] for d in docs}
    if total>500:st.caption('显示前500份，请缩小文件名搜索。')
    if len(labels)<2:st.info('至少需要两份不同资料。');return
    for k in ['pair_left','pair_right']:
        if st.session_state.get(k) not in labels:st.session_state.pop(k,None)
    a,b=st.columns(2)
    with a:left=st.selectbox('待分析左侧资料',list(labels),format_func=labels.get,key='pair_left');ql=st.text_input('左侧原文关键词',key='pair_ql',max_chars=100)
    with b:right=st.selectbox('待分析右侧资料',list(labels),index=1,format_func=labels.get,key='pair_right');qr=st.text_input('右侧原文关键词',key='pair_qr',max_chars=100)
    context=[left,right,ql,qr]
    if context!=st.session_state.get('pair_source_context'):
        st.session_state.pair_source_context=context;st.session_state.pop('pair_catalogs',None);st.session_state.pop('pair_plan',None)
    if st.button('读取待分析的双方原文',key='pair_read',disabled=left==right):
        st.session_state.pair_catalogs=[service.repo.catalog(left,ql),service.repo.catalog(right,qr)]
        st.session_state.pair_nonce=uuid4().hex;st.session_state.pop('pair_plan',None)
    catalogs=st.session_state.get('pair_catalogs')
    if not catalogs:return
    specs=[]
    for n,(col,cat) in enumerate(zip(st.columns(2),catalogs)):
        with col:
            blocks={b['source_block_id']:b for b in cat['blocks']}
            if not blocks:st.info('没有匹配原文，请调整关键词。');return
            if cat['truncated']:st.caption('只显示前200个匹配段落。')
            bid=st.selectbox('左侧分析段落' if n==0 else '右侧分析段落',list(blocks),format_func=lambda k,bs=blocks:bs[k]['text_snapshot'][:70],key=f'pair_block_{n}_'+st.session_state.pair_nonce)
            quote=st.text_area('左侧发送摘录' if n==0 else '右侧发送摘录',value=blocks[bid]['text_snapshot'][:1000],max_chars=8000,key=f'pair_quote_{n}_'+bid+'_'+st.session_state.pair_nonce)
            specs.append(dict(document_id=cat['document']['id'],block_id=bid,quote=quote))
    from luojia.automatic_ai import usage_only_price
    controls=digest(canonical([specs,public]))
    if controls!=st.session_state.get('pair_controls'):
        st.session_state.pair_controls=controls;st.session_state.pop('pair_plan',None)
    if st.button('预览双资料分析发送内容',key='pair_prepare'):
        st.session_state.pair_plan=service.prepare(*specs,price=usage_only_price(public),budget='1',price_confirmed=True)
    plan=st.session_state.get('pair_plan')
    if not plan:return
    st.caption('本次发送双方摘录，仅分析一次；AI结果需要审核。')
    with st.expander('完整查看本次模型请求',expanded=True):st.json(plan['payload'])
    consent=st.checkbox('同意将所示双方摘录发送至所示模型分析',key='pair_consent_'+plan['plan_hash'])
    if st.button('授权这一次分析',key='pair_authorize',disabled=not consent):
        key=st.session_state.setdefault('pair_auth_'+plan['plan_hash'],uuid4().hex)
        st.session_state.pair_view=service.authorize(plan,request_key=key,confirmed=consent)
        st.session_state.pop('pair_plan',None);st.rerun()


def _history(service):
    rows=service.recent()
    if not rows:return
    labels={r['run_id']:ResearchNotes.display_time(r['approved_at'])+' · '+STATES[r['state']] for r in rows}
    current=st.session_state.get('pair_view')
    if current and current not in labels:
        old=service.get(current);labels[current]=ResearchNotes.display_time(old['approved_at'])+' · '+STATES[old['state']]
    ids=list(labels);key='pair_history_'+digest(canonical(list(labels.items())))[:16]
    rid=st.selectbox('双资料分析记录',ids,index=ids.index(current) if current in ids else 0,format_func=labels.get,key=key)
    if rid is None:return
    st.session_state.pair_view=rid;run=service.get(rid)
    st.write(STATES[run['state']]);st.caption('分析编号 '+rid+' · '+('HTTP模拟响应' if run['origin']=='http_fixture' else '实际云端传输'))
    if run['state']=='authorized':
        a,b=st.columns(2)
        if a.button('发送已授权分析（仅一次）',key='pair_send'):
            with st.spinner('正在分析双方摘录，网络请求最长45秒；不会自动重试…'):asyncio.run(service.execute(rid))
            st.rerun()
        if b.button('取消尚未发送的分析',key='pair_cancel'):service.cancel(rid);st.rerun()
    elif run['state'] in ('dispatched','unknown'):
        st.warning('此分析已经派发或结果待确认，不会恢复或重试发送。缺少用量时保留预留费用；重新分析需重新预览和授权。')
    if run['usage']:
        st.caption(f"输入Token {run['usage']['prompt_tokens']} · 输出Token {run['usage']['completion_tokens']}")
        # §3.2：请求模型与服务端返回的 model 分开显示。回写名不同不代表失败。
        returned=run['usage'].get('model_returned')
        if returned:
            st.caption(f"请求模型 <code>{escape(run['plan']['config']['model'])}</code> · 服务端返回 <code>{escape(returned)}</code>",
                       unsafe_allow_html=True)
    elif run['state'] in ('dispatched','unknown','completed'):st.caption('用量未完整提供；保留预留 '+run['plan']['reservation']+' 元，不按零费用处理。')
    if run['error_code']:st.warning('未形成可审核结果：'+run['error_code'])
    if run['state']!='completed':return
    if not run['result']['candidates']:st.info('本次没有生成有双侧摘录支持的候选。');return
    for index,item in enumerate(run['result']['candidates']):_candidate(service,run,index,item)


def _candidate(service,run,index,item,namespace=''):
    rid=run['run_id'];suffix=namespace+rid+'_'+str(index)
    st.markdown('#### 候选 '+str(index+1)+'：'+item['title']);st.write(item['description'])
    st.caption(KINDS[item['kind']]+' · AI推断待审核，不是已证明的原文事实。')
    for label,quote in [('左侧',item['left_quote']),('右侧',item['right_quote'])]:st.write(label+'引用');st.code(quote,language=None)
    review=service.db.query_one('SELECT * FROM pair_analysis_reviews WHERE run_id=? AND candidate_index=?',(rid,index))
    if review:
        st.caption('已接受并保存为联系' if review['decision']=='accepted' else '已拒绝')
        if review['relation_id'] and st.button('打开此候选保存的联系',key='pair_open_'+suffix):
            st.session_state.relation_id=review['relation_id'];st.rerun()
        return
    kind=st.selectbox('审核联系类型',list(KINDS),index=list(KINDS).index(item['kind']),format_func=KINDS.get,key='pair_kind_'+suffix)
    title=st.text_input('审核联系标题',value=item['title'],max_chars=160,key='pair_title_'+suffix)
    description=st.text_area('审核联系说明',value=item['description'],max_chars=4000,key='pair_description_'+suffix)
    intent=digest(canonical([kind,title,description]));state_key='pair_review_preview_'+suffix
    if st.session_state.get(state_key,{}).get('intent')!=intent:st.session_state.pop(state_key,None)
    if st.button('预览接受此候选',key='pair_review_'+suffix):
        preview=service.preview_candidate(rid,index,kind=kind,title=title,description=description)
        old=service.db.query_one('SELECT revision_id FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 1',(preview['relation_id'],))
        st.session_state[state_key]=dict(intent=intent,preview=preview,expected=old[0] if old else None)
    pending=st.session_state.get(state_key)
    if pending:
        if pending['expected']:st.warning('已有同类联系。确认会新增版本并保留旧内容，归档的联系会恢复使用。')
        st.caption('保存原始模型判断、双方摘录和你审核后的类型与说明。')
        consent=st.checkbox('已核对双方原文，确认接受并保存此AI候选',key=namespace+'pair_accept_check_'+pending['preview']['preview_hash'])
        if st.button('确认接受并保存联系',key='pair_accept_'+suffix,disabled=not consent):
            request=st.session_state.setdefault('pair_review_request_'+pending['preview']['preview_hash'],uuid4().hex)
            root=service.repo.save(pending['preview'],request_key=request,confirmed=consent,expected_revision_id=pending['expected'])
            st.session_state.relation_id=root;st.rerun()
    rejected=st.checkbox('确认拒绝此候选',key='pair_reject_check_'+suffix)
    if st.button('拒绝此候选',key='pair_reject_'+suffix,disabled=not rejected):service.reject(rid,index,confirmed=rejected);st.rerun()
