"""Multi-source topic workbench: local discovery, exact outbound preview, review."""
from datetime import datetime,timezone
from decimal import Decimal
from uuid import uuid4
import streamlit as st
from luojia.daily_organization import DailyOrganization
from luojia.organization import OrganizationRepository
from luojia.saved_searches import canonical,digest
from luojia.s6_preflight import PriceSnapshot
from luojia.theme_analysis import ThemeAnalysis


def render(repo):
    if not hasattr(repo.db,'theme_analyzer'):repo.db.theme_analyzer=ThemeAnalysis(repo.db)
    service=repo.db.theme_analyzer
    with st.expander('多资料主题关联',key='theme_panel'):
        st.caption('一次选择3至20份资料，按主题关键词推荐相关段落及最多20组联系，再由AI逐组分析、人工审核。筛选是字面匹配，不自动合并同义概念。')
        if not service.available():
            st.info('明确启用后先备份数据库。读取与推荐在本机完成，不调用模型。')
            if st.button('启用多资料主题关联',key='theme_enable'):service.enable(confirmed=True);st.rerun()
            return
        try:_prepare(service);_history(service)
        except (ValueError,OSError) as exc:st.error(str(exc))


def _prepare(service):
    org=OrganizationRepository(service.db)
    folders={'all':'全部资料',**{str(f['id']):f['path'] for f in org.folder_tree()}}
    if st.session_state.get('theme_folder','all') not in folders:st.session_state.theme_folder='all'
    folder=st.selectbox('主题资料文件夹（含子文件夹）',list(folders),format_func=folders.get,key='theme_folder')
    query=st.text_input('查找主题资料',key='theme_query')
    docs,total=org.list_documents(query=query,folder_id=None if folder=='all' else int(folder),include_descendants=True,limit=500)
    labels={r['id']:r['filename'] for r in docs}
    if total>500:st.caption('显示前500份，请缩小搜索或文件夹范围。')
    for did in st.session_state.get('theme_documents',[]):
        row=service.db.query_one('SELECT filename FROM documents WHERE id=?',(did,))
        if row:labels[did]=row[0]
    st.session_state.theme_documents=[i for i in st.session_state.get('theme_documents',[]) if i in labels]
    with st.form('theme_discover_form'):
        selected=st.multiselect('选择主题资料（3至20份）',list(labels),format_func=labels.get,key='theme_documents',max_selections=20)
        theme=st.text_input('主题关键词（以空格分开，最多8个）',key='theme_words',max_chars=200)
        discover=st.form_submit_button('读取并推荐主题关联',key='theme_discover')
    context=digest(canonical([selected,theme]))
    if context!=st.session_state.get('theme_context'):
        st.session_state.theme_context=context;st.session_state.pop('theme_discovery',None);st.session_state.pop('theme_plan',None)
    if discover:
        with st.spinner('正在本机读取所选资料并筛选段落…'):st.session_state.theme_discovery=service.discover(selected,theme)
        st.session_state.pop('theme_plan',None)
    discovery=st.session_state.get('theme_discovery')
    if not discovery:return
    st.write(f"命中主题 {len(discovery['sources'])} 份 · 未纳入 {len(discovery['skipped'])} 份 · 推荐 {len(discovery['pairs'])} / {discovery['possible_pairs']} 组")
    st.caption('每份选取前200个段落中关键词覆盖最多的一段，连续摘录最多1500字；最多推荐20组，优先覆盖资料，再按共同关键词排序。不是全库扫描或穷尽比较。')
    names={s['document']['id']:s['document']['filename'] for s in discovery['sources']}
    with st.expander('核对主题原文与未纳入资料'):
        for source in discovery['sources']:
            st.write(source['document']['filename']+' · 匹配：'+'、'.join(source['terms']));st.code(source['spec']['quote'],language=None)
            if source['truncated']:st.caption('原文段落超过200，仅在前200个段落内筛选。')
        for item in discovery['skipped']:st.caption('资料 '+str(item['document_id'])+'：'+item['reason'])
    pairs=discovery['pairs']
    if not pairs:st.info('至少两份资料命中主题才能推荐联系，请调整关键词。');return
    index_key='theme_pairs_'+discovery['discovery_hash'][:16]
    indices=st.multiselect('本次交给AI分析的组合',list(range(len(pairs))),default=list(range(len(pairs))),
        format_func=lambda i:names[pairs[i]['left']['document_id']]+' ↔ '+names[pairs[i]['right']['document_id']]+' · 共同关键词：'+('、'.join(pairs[i]['common_terms']) or '分别命中主题'),key=index_key)
    try:cfg,public=DailyOrganization(service.db).configuration()
    except ValueError as exc:st.info(str(exc));return
    st.caption('本次模型：'+public['model']+' · '+public['endpoint'])
    from luojia.automatic_ai import usage_only_price
    controls=digest(canonical([discovery['discovery_hash'],indices,public]))
    if controls!=st.session_state.get('theme_controls'):
        st.session_state.theme_controls=controls;st.session_state.pop('theme_plan',None)
    if st.button('预览主题分析发送内容',key='theme_prepare',disabled=not indices):
        st.session_state.theme_plan=service.prepare(discovery,indices,price=usage_only_price(public),budget='1',price_confirmed=True)
    plan=st.session_state.get('theme_plan')
    if not plan:return
    st.caption('仅发送每组所列文件名、位置及摘录。同一段落参与多组时会重复发送，将分别记录用量，不自动重试。')
    with st.expander('完整查看主题队列实际发送内容'):
        for n,p in enumerate(plan['plans']):st.write('组合 '+str(n+1));st.json(p['payload'])
    consent=st.checkbox('同意将所示主题组合摘录发送至所示模型，进行分析',key='theme_consent_'+plan['plan_hash'])
    if st.button('授权并开始主题分析',key='theme_start',disabled=not consent):
        request=st.session_state.setdefault('theme_request_'+plan['plan_hash'],uuid4().hex)
        gid=service.authorize(plan,request_key=request,confirmed=consent);service.start(gid)
        st.session_state.theme_current=gid;st.session_state.pop('theme_plan',None);st.rerun()


def _history(service):
    rows=service.recent()
    if not rows:return
    ids=[r['group_id'] for r in rows];current=st.session_state.get('theme_current');key='theme_history_'+digest(canonical(ids))[:16]
    states={'preparing':'准备中','authorized':'待开始','running':'正在分析','finished':'执行结束','cancelled':'已停止','interrupted':'执行中断'}
    gid=st.selectbox('主题分析记录',ids,index=ids.index(current) if current in ids else 0,format_func=lambda i:i[:8]+' · '+states.get(next(r['state'] for r in rows if r['group_id']==i),'待核对'),key=key)
    if not gid:return
    group=service.get(gid);runs=[service.pair.get(rid) for rid in group['runs']]
    st.write('主题：'+group['plan']['theme'])
    complete=sum(r['state']=='completed' for r in runs)
    st.progress(complete/len(group['plan']['plans']),text=f"已完成 {complete} / {len(group['plan']['plans'])} 组")
    known=sum((Decimal(r['usage']['estimated_cost']) for r in runs if r['usage']),Decimal(0))
    retained=sum((Decimal(r['plan']['reservation']) for r in runs if not r['usage'] and r['state'] in ('dispatched','unknown','completed')),Decimal(0))
    if group['state']=='running' and not service.running(gid):st.warning('上次执行中断。请核对已派发结果并停止后续授权，不会自动重发。')
    if st.button('刷新主题分析进度',key='theme_refresh'):st.rerun()
    if group['state'] in ('authorized','running','preparing') and st.button('停止主题队列并撤销后续授权',key='theme_cancel'):service.cancel(gid);st.rerun()
    st.caption('AI输出仍是待审核候选；接受后才加入正式知识联系。结果未知的组合保留费用预留，不自动重试。')
    from luojia.pages.pair_analysis import _candidate,STATES
    for n,run in enumerate(runs):
        sides=run['plan']['sides']
        with st.expander('组合 '+str(n+1)+'：'+sides[0]['document']['filename']+' ↔ '+sides[1]['document']['filename']+' · '+STATES[run['state']]):
            if run['usage']:st.caption('按报告用量估算 '+str(run['usage']['estimated_cost'])+' 元')
            elif run['state'] in ('dispatched','unknown','completed'):st.caption('用量不完整，保留 '+run['plan']['reservation']+' 元预留')
            if run['error_code']:st.warning(run['error_code'])
            if run['state']=='completed':
                if not run['result']['candidates']:st.info('没有可审核候选。')
                for i,item in enumerate(run['result']['candidates']):_candidate(service.pair,run,i,item,namespace='theme_')
