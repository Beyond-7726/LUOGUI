"""Course + concept entry; local scope preview, explicit cloud consent and review."""
from uuid import uuid4
import re
import streamlit as st
from luojia.automatic_ai import usage_only_price
from luojia.theme_analysis import ThemeAnalysis
from luojia.knowledge_map import entries,graph_data
from luojia.pair_analysis import RELATIONSHIPS
from luojia.workspace_navigation import show_original
from luojia.saved_searches import canonical,digest


def source_location(side):
    value=side['block'].get('locator') or ''
    value=re.sub(r'^[a-f0-9]{64}_','',value)
    return '正文' if not value or value==side['document']['filename'].rsplit('.',1)[0] else value


def open_discovery(state,course_id,text=''):
    if type(course_id) is not int or course_id<=0:raise ValueError('请先为内容选择所属知识库。')
    state['discovery_seed']=dict(course_id=course_id,text=text[:200]);state['page']='discovery'


def service_for(db):
    if not getattr(db,'theme_analyzer',None):db.theme_analyzer=ThemeAnalysis(db,pair=getattr(db,'pair_analyzer',None))
    return db.theme_analyzer


def _prepare_local(service,cid,theme):
    from luojia.daily_organization import DailyOrganization
    d=service.discover_course(cid,theme)
    if not d['pairs']:return d,None
    try:_,public=DailyOrganization(service.db).configuration()
    except ValueError:return d,None
    plan=service.prepare(d,list(range(len(d['pairs']))),price=usage_only_price(public),budget='1',price_confirmed=True)
    return d,plan


@st.fragment(run_every="2s")
def _waiting(token):
    job=st.session_state.get('background_jobs',{}).get(token)
    if not job or job['future'].done():st.rerun()
    st.info('正在本机查找资料并准备分析。可以离开本页，稍后从任务中心打开。尚未发送资料。')
    if st.button('查看任务中心',key='kd_scan_tasks'):
        st.session_state.page='task_center';st.rerun()


def saved_maps(repo):
    s=service_for(repo.db)
    if not s.available():
        st.info('请先在「发现」启用知识发现。');return
    spaces={r['id']:r['name'] for r in repo.db.query('SELECT id,name FROM courses')}
    cid=st.session_state.get('active_space')
    if not spaces:return
    if not cid:cid=st.selectbox('资料空间',list(spaces),format_func=spaces.get,key='maps_space')
    from luojia.knowledge_map import discovery_maps
    maps=discovery_maps(s,cid)
    maps['confirmed']='全部已确认联系'
    target=st.session_state.pop('open_discovery_map',None)
    if target in maps:st.session_state['maps_pick_'+str(cid)]=target
    gid=st.selectbox('选择已保存图谱',list(maps),format_func=maps.get,key='maps_pick_'+str(cid))
    theme='' if gid=='confirmed' else s.get(gid)['plan']['theme']
    items=entries(s,None if gid=='confirmed' else gid,course_id=cid,theme=theme)
    visible=[i for i in items if i['state'] in ('候选','已确认')]
    if visible:
        result_views(s,visible,theme or '当前空间','maps_'+str(cid)+gid,batch_course=cid if gid!='confirmed' else None)
    else:st.info('还没有图谱，在「发现」中输入主题即可开始。')
    st.markdown('#### 最近的发现任务')
    for row in s.recent():
        group=s.get(row['group_id'])
        plan=group['plan']
        if plan['document_ids'] and all(repo.db.scalar('SELECT course_id FROM documents WHERE id=?',(i,))==cid for i in plan['document_ids']):
            if st.button(plan['theme']+' · '+row['created_at'],key='kd_old_'+row['group_id']):
                st.session_state.discovery_seed=dict(course_id=cid,text=plan['theme'],group_id=row['group_id']);st.rerun()


def render(repo, *, history=None):
    s=service_for(repo.db)
    if not s.available():
        st.caption('首次启用会先备份数据库；不会发送原文。')
        if st.button('启用 AI 知识发现',key='kd_enable'):s.enable(confirmed=True);st.rerun()
        return
    courses={r['id']:r['name'] for r in repo.db.query('SELECT id,name FROM courses ORDER BY id')}
    if cid:=st.session_state.get('active_space'):courses={k:v for k,v in courses.items() if k==cid}
    if not courses:st.info('请先到「资料空间」创建空间并导入资料。');return
    seed=st.session_state.pop('discovery_seed',None)
    if seed and seed['course_id'] not in courses:seed=None
    if seed:
        st.session_state.kd_course=seed['course_id'];st.session_state.kd_theme=seed['text']
        for k in ('kd_discovery','kd_plan','kd_current','kd_selected','kd_task'):st.session_state.pop(k,None)
        st.session_state.kd_task=seed.get('task_id')
        if seed.get('group_id'):
            st.session_state['kd_map_'+seed['group_id']+'_view']='图谱'
            st.session_state.kd_current=seed['group_id'];st.session_state.kd_context=(seed['course_id'],seed['text'])
    if st.session_state.get('kd_course') not in courses:st.session_state.kd_course=next(iter(courses))
    cid=st.session_state.kd_course
    if len(courses)>1:
        cid=st.selectbox('资料空间',list(courses),format_func=courses.get,key='kd_course')
    eligible=repo.db.scalar("""SELECT COUNT(*) FROM documents d WHERE course_id=? AND status='indexed'
        AND EXISTS(SELECT 1 FROM chunks c WHERE c.document_id=d.id AND c.course_id=d.course_id)""",(cid,))
    panel=st.container(key='discover_topic')
    panel.markdown("#### 想探索什么主题？")
    form_col,concepts=panel.columns([5,1.2],vertical_alignment='center')

    with concepts.popover('选概念',icon=':material/lightbulb:',width='stretch'):
        if st.button('读取概念列表',key='kd_concepts'):
            from luojia.concepts import extract_concepts
            chunks=repo.db.query('SELECT chunk_uid,content FROM chunks WHERE course_id=? ORDER BY id LIMIT 200',(cid,))
            st.session_state.kd_concept_options=(cid,[x['term'] for x in extract_concepts([dict(ref=r['chunk_uid'],excerpt=r['content']) for r in chunks],limit=20)])
        options=st.session_state.get('kd_concept_options')
        if options and options[0]==cid:
            st.caption('从前200个已索引片段提取字面术语；可直接在下方输入其他概念。')
            if options[1]:
                term=st.selectbox('选择概念',options[1],key='kd_term')
                if st.button('使用此概念',key='kd_use_concept'):st.session_state.kd_theme=term;st.rerun()
            else:st.caption('没有提取到稳定的共同术语，请直接输入。')
    with form_col.form('kd_search',border=False):
        search,action=st.columns([4,1.3],vertical_alignment='bottom')
        theme=search.text_input('想发现哪个概念的联系',label_visibility='collapsed',max_chars=200,key='kd_theme',placeholder='例如：二叉树、指针、递归；可用空格分开相关词')
        with action:
            submitted=st.form_submit_button('开始发现',width='stretch',key='kd_discover',type='primary')
    if eligible<2:
        panel.caption(f'当前空间有 {eligible} 份资料可用。至少需要两份已建立问答索引的资料。')
        if panel.button('去建立问答索引',key='kd_empty_index'):
            from luojia.pages.spaces import enter
            enter(cid,'space_index');st.rerun()
    else:
        panel.caption(f'在 {min(500,eligible)} 份已索引资料中查找 · 先在本机匹配，确认后才发送摘录')
    context=(cid,theme)
    if context!=st.session_state.get('kd_context'):
        st.session_state.kd_context=context
        for k in ('kd_discovery','kd_plan','kd_current','kd_selected','kd_task'):st.session_state.pop(k,None)
    if seed or submitted:
        st.session_state.pop('kd_dispatch',None)
    dispatch=st.session_state.get('background_jobs',{}).get(st.session_state.get('kd_dispatch'))
    if dispatch and (dispatch['cid'],dispatch['topic'])==context:
        gid=dispatch['ticket'].get('group')
        if gid:
            st.session_state.kd_current=gid
        elif not dispatch['future'].done():
            _authorizing(st.session_state.kd_dispatch)
            return
        else:
            st.warning('资料、模型或授权状态可能已变化。请重新开始发现并核对范围。')
            return
    if seed and seed.get('scan'):
        st.session_state.kd_scan=seed['scan']
    if submitted and not theme.strip():
        panel.warning('请输入一个主题，或从资料中选一个概念。')
        return
    if submitted:
        from luojia.pages.background import launch
        for k in ('kd_discovery','kd_plan','kd_current','kd_selected','kd_task'):st.session_state.pop(k,None)
        st.session_state.kd_scan=launch(repo.db,'scan',cid,'查找资料 · '+theme,theme,
                                         lambda:_prepare_local(s,cid,theme))
    token=st.session_state.get('kd_scan')
    job=st.session_state.get('background_jobs',{}).get(token)
    if job and (job['cid'],job['key'])==context:
        future=job['future']
        if not future.done():
            _waiting(token)
            return
        if future.exception():
            err=future.exception()
            st.warning(str(err) if isinstance(err,ValueError) else '本机查找未完成，请检查资料索引后重试。')
            if st.button('查看资料与问答索引',key='kd_scan_index'):
                from luojia.pages.spaces import enter
                enter(cid,'space_index');st.rerun()
            return
        d,plan= future.result()
        st.session_state.pop('kd_scan',None)
        if any(repo.db.scalar('SELECT course_id FROM documents WHERE id=?',(i,))!=cid for i in d['document_ids']):
            st.warning('资料已移动或移除，请重新开始发现。')
            return
        st.session_state.kd_discovery=d
        st.session_state.kd_plan=plan
    elif token:st.session_state.pop('kd_scan',None)
    d=st.session_state.get('kd_discovery')
    if d and not st.session_state.get('kd_current'):
        if not d['pairs']:st.info('没有找到可以配对的资料。换一个更常见的关键词试试。')
        else:st.markdown(f"#### 找到 {len(d['sources'])} 份相关资料 · 可分析 {len(d['pairs'])} 组联系")
        with st.popover('查看资料范围',icon=':material/folder_open:'):
            if d.get('expanded_terms'):st.caption('从命中摘录扩展的共同字面概念：'+'、'.join(d['expanded_terms']))
            names={r['id']:r['filename'] for r in repo.db.query('SELECT id,filename FROM documents WHERE course_id=?',(cid,))}
            for source in d['sources']:st.write(source['document']['filename']+' · 已读取原文')
            for item in d['skipped']:st.caption(names.get(item['document_id'],'资料已移除')+' · '+item['reason'])
            if d['skipped'] and st.button('查看资料与问答索引',key='kd_open_index'):
                from luojia.pages.spaces import enter
                enter(cid,'space_index')
                st.rerun()
        if d['pairs']:
            from luojia.daily_organization import DailyOrganization
            from luojia.model_readiness import preview_notice, readiness
            try:_,public=DailyOrganization(repo.db).configuration()
            except ValueError as exc:st.info(str(exc));public=None
            # 预览只看「有没有配置」，不看模型名。历史上用过的模型名（deepseek-flash 等）
            # 只能出现在开发日志里，不能成为准入条件（RC7_FIX3 §P0-A-3/§P0-A-4）。
            status=readiness(repo.db,public) if public else None
            if status and (notice:=preview_notice(status)):st.caption(notice)
            if not st.session_state.get('kd_plan') and st.button('重新准备分析',key='kd_prepare',disabled=not public):
                st.session_state.kd_plan=s.prepare(d,list(range(len(d['pairs']))),price=usage_only_price(public),budget='1',price_confirmed=True)
    plan=st.session_state.get('kd_plan')
    if plan and not st.session_state.get('kd_current'):
        from luojia.cloud_consent import auto_authorize,set_auto_authorize
        auto=auto_authorize(repo.db)
        cfg=plan['plans'][0]['config']
        st.text('主题「'+plan['theme']+'」 · '+cfg['provider']+' · '+cfg['model'])
        st.caption('仅发送本次分析的文件名和摘录。供应商可能收费。')
        with st.expander('查看将要发送的全部摘录'):
            for n,p in enumerate(plan['plans']):
                st.write('分析 '+str(n+1))
                for side in p['sides']:st.write(side['document']['filename']+' · '+source_location(side));st.text(side['quote'])
        # 自动授权时预勾选：开关只省掉「逐次确认」这一步，发送范围与预算一律不变。
        consent=st.checkbox('同意将以上摘录发送给此模型，仅用于本次知识发现',value=auto,key='kd_consent_'+plan['plan_hash'])
        if status and status.get('state')!='verified':
            st.caption('模型尚未通过验证，分析可能失败。')
        remember=st.checkbox('下次预先勾选同意，仍需点击开始',value=auto,key='kd_remember_'+plan['plan_hash'])
        if remember!=auto:
            set_auto_authorize(repo.db,remember);st.rerun()
        a,b=st.columns(2)
        if a.button('授权并开始发现',disabled=not consent,key='kd_start',type='primary'):
            _submit_analysis(s,plan,cid,theme,confirmed=consent)
            st.rerun()
        if b.button('取消',key='kd_cancel_preview'):
            jobs=st.session_state.get('background_jobs',{})
            for token,job in list(jobs.items()):
                if job['kind']=='scan' and job['cid']==cid and job['key']==theme:
                    jobs.pop(token,None)
            st.session_state.pop('kd_plan',None);st.session_state.pop('kd_discovery',None);st.rerun()
    gid=st.session_state.get('kd_current')
    if gid:
        if dispatch and dispatch['ticket'].get('group')==gid and dispatch['future'].done():
            if dispatch['future'].exception():
                st.warning('后台启动未完成。请核对任务中心后再操作，不会自动重发。')
            else:st.session_state.kd_task=dispatch['future'].result()
        group=s.get(gid);runs=[s.pair.get(r) for r in group['runs']]
        states=[r['state'] for r in runs]
        done=states.count('completed')
        failed=[r for r in runs if r['state'] in ('failed','unknown')]
        skipped=[r for r in runs if r['state']=='cancelled']
        parts=[]
        if failed:parts.append(f'{len(failed)} 组未完成')
        if skipped:parts.append(f'{len(skipped)} 组被中止')
        if parts or done<len(states):st.write(f"分析进度：{done} / {len(states)} 组已完成"+('，'+'，'.join(parts) if parts else ''))
        if group['state'] in ('running','authorized','preparing'):
            _monitor(s,gid,states)
            with st.container(horizontal=True):
                if st.button('刷新进度',key='kd_refresh'):st.rerun()
                if st.button('停止未发送的分析',key='kd_stop'):_stop(s,gid);st.rerun()
                if st.button('查看后台任务',key='kd_goto_task'):
                    st.session_state.page='task_center';st.rerun()
        if note:=st.session_state.pop('kd_task_note',None):
            st.info(note)
        # 只有「已派出但没有任何结论」才算结果未知。模型明确不合格（有 error_code）
        # 是已知失败，下面会逐条说原因，不能笼统写成「等待或结果未知」。
        in_flight=[r for r in runs if r['state']=='dispatched' or (r['state']=='unknown' and not r['error_code'])]
        if in_flight:st.warning('有几组请求已发出但还没拿到结果，不会自动重发。已有结果保留，可停止尚未发送的分析。')
        for run in runs:
            if run['error_code']:
                from luojia.provider_status import display_error
                st.warning(display_error(run['error_code']))
        if skipped:
            st.caption('「被中止」的组在上一轮没有发送出去（不会重复计费）。要补跑请重新点上面的「发现相关知识」再授权；这一轮起，单组失败不会再拖停整批。')
    items=entries(s,gid,course_id=cid,theme=theme) if gid else []
    if items:
        visible=[x for x in items if x['state'] in ('候选','已确认')]
        if gid and visible:
            st.caption(f'已自动保存到「我的图谱」 · {len(visible)} 条联系 · AI 推测尚未核实')
            from luojia.pages.spaces import new_discovery
            st.button('发现新主题',key='kd_new',on_click=new_discovery)
        result_views(s,items,theme,'kd_map_'+str(gid or cid),batch_course=cid if gid else None)
    if history is None:
        return
    if gid and group['state'] in ('finished','cancelled','interrupted'):
        if plan and st.button('重新分析（再次调用模型并计费）',key='kd_restart'):
            # 计划摘要相同 ⇒ 授权请求号相同 ⇒ 会命中上一批，什么都不会发生。
            # 重新跑必须换一个带随机后缀的请求号，且由用户显式点一次。
            _submit_analysis(s,plan,cid,theme,confirmed=True,restart=True)
            st.rerun()


def result_views(service,items,theme,key,*,batch_course=None):
    from luojia.pages.knowledge_map import render as map_render
    visible=[x for x in items if x['state'] in ('候选','已确认')]
    tabs_key=key+'_view'
    pending=st.session_state.pop(key+'_focus',None)
    if pending:
        st.session_state[tabs_key]='来源与编辑'
    with st.container(key='graph_views'):
        chart,reader,detail=st.tabs(['图谱','连续阅读','来源与编辑'],key=tabs_key,on_change='rerun')
    with chart:
        if not visible:
            st.info('暂无可展示的联系。')
        else:
            from luojia.knowledge_map import concept_map
            styles, filters = st.columns([1,1], vertical_alignment='bottom')
            style = styles.segmented_control('图谱结构', ['概念导图','关系详图'],
                default='概念导图', key=key+'_style', label_visibility='collapsed')
            terms = sorted({t.strip() for item in visible for t in item['concepts'] if t.strip()})
            term = filters.selectbox('聚焦概念', terms, index=None, placeholder='搜索或选择概念',
                key=key+'_term', label_visibility='collapsed')
            subset = [item for item in visible if not term or term in [t.strip() for t in item['concepts']]]
            if style=='概念导图' and all(len(x['concepts'])==len(x['sides'])==2 for x in subset):
                data = concept_map(theme, subset)
                st.caption('相同概念下的同一份资料只显示一次。点概念查看一条依据，切换关系详图查看全部联系。')
            else:
                data = graph_data(theme, subset)
            clicked=map_render(data,key=key).clicked
            if clicked and clicked.startswith('source:'):
                _,doc,branch=clicked.split(':',2)
                side=next((side for item in visible if item['id']==branch for side in item['sides']
                           if str(side['document']['id'])==doc),None)
                if side:
                    actual=service.pair.repo._evidence(dict(document_id=int(doc),block_id=side['block']['source_block_id'],quote=side['quote']))
                    if actual['document']!=side['document']:raise ValueError('来源已变化。')
                    show_original(st.session_state,int(doc));st.rerun()
            elif clicked and not pending:
                branch=next((x['id'] for x in visible if clicked in (x['id'],x['id']+':c0',x['id']+':c1')),None)
                if branch:
                    st.session_state[key+'_focus']=branch
                    st.rerun()
    with reader:
        show_summary(visible)
    with detail:
        labels={x['id']:f"{n}. {x['state']} · {x['title']}" for n,x in enumerate(items,1)}
        choice_key='kd_choice_'+digest(canonical(labels))[:16]
        if pending in labels:st.session_state[choice_key]=pending
        selected=st.selectbox('选择联系',list(labels),format_func=labels.get,key=choice_key)
        review(service,next(x for x in items if x['id']==selected))
    if batch_course:
        _batch_review(service,items,batch_course)


def _submit_analysis(service,plan,cid,theme,*,confirmed,restart=False):
    """Register the job before expensive per-pair source checks. Never retry a send."""
    from luojia.pages.background import launch
    from luojia.taskruntime import manager
    from luojia.taskruntime.schema import is_initialized
    db=service.db
    request='discovery-'+plan['plan_hash']
    if restart:request+='-'+uuid4().hex[:8]
    ticket={}
    def submit():
        gid=service.authorize(plan,request_key=request,confirmed=confirmed)
        ticket['group']=gid
        group=service.get(gid)
        if group['state']!='authorized':return None
        # Mock transports must never move to a process with a real HTTP client.
        if service.pair.transport is None and is_initialized(db):
            try:
                task=manager.submit(kind='discovery',title='知识发现 · '+theme,
                    payload={'group_id':gid,'runs':group['runs']},db_path=db.path,
                    course_id=cid,request_key='discovery-run-'+gid)
                return task['task_id']
            except manager.WorkerUnavailable:
                pass
        service.start(gid)
        service.wait(gid,timeout=None)
        return None
    token=launch(db,'discovery',cid,'知识发现 · '+theme,request,submit)
    jobs=st.session_state.background_jobs
    jobs[token].setdefault('ticket',ticket)
    jobs[token]['topic']=theme
    st.session_state.kd_dispatch=token
    for old,job in list(jobs.items()):
        if job['kind']=='scan' and job['cid']==cid and job['key']==theme:
            jobs.pop(old,None)
    for key in ('kd_current','kd_task','kd_discovery'):
        st.session_state.pop(key,None)


@st.fragment(run_every='2s')
def _authorizing(token):
    job=st.session_state.get('background_jobs',{}).get(token)
    if not job or job['future'].done() or job['ticket'].get('group'):st.rerun()
    st.info('正在核对资料和授权，随后开始分析。可在任务中心查看进度。')
    if st.button('查看后台任务',key='kd_goto_task'):
        st.session_state.page='task_center';st.rerun()


@st.fragment(run_every='3s')
def _monitor(service,gid,states):
    current=service.get(gid)
    if current['state'] not in ('running','authorized','preparing') or [service.pair.get(r)['state'] for r in current['runs']]!=states:
        st.rerun()


def _stop(s,gid):
    s.cancel(gid)
    task_id=st.session_state.pop('kd_task',None)
    if not task_id:return
    try:
        from luojia.taskruntime.store import TaskStore,default_db_path
        store=TaskStore(default_db_path());store.start()
        try:store.cancel(task_id)
        finally:store.close()
    except Exception:pass


def review(s,item):
    st.subheader(' ↔ '.join(item['concepts']),anchor=False)
    st.text(item['description'])
    st.caption(item['reliability'])
    columns=st.columns(2)
    for n,side in enumerate(item['sides']):
        with columns[n],st.container(border=True):
            st.caption(side['document']['filename']+' · '+source_location(side))
            st.text(side['quote'])
            if st.button('打开原文',icon=':material/open_in_new:',key='kd_source_'+item['id']+'_'+str(n)):
                actual=s.pair.repo._evidence(dict(document_id=side['document']['id'],block_id=side['block']['source_block_id'],quote=side['quote']))
                if actual['document']!=side['document']:raise ValueError('来源已变化，请重新分析。')
                show_original(st.session_state,side['document']['id']);st.rerun()
    if item['state']!='候选':st.caption(item['state']);return
    suffix=item['run_id']+'_'+str(item['index'])
    kind_col,title_col=st.columns([1,2])
    relation=kind_col.selectbox('关系类型',list(RELATIONSHIPS),index=list(RELATIONSHIPS).index(item['relationship']) if item['relationship'] in RELATIONSHIPS else 0,format_func=lambda k:RELATIONSHIPS[k][0],key='kd_kind_'+suffix)
    title=title_col.text_input('联系标题',value=item['title'],max_chars=160,key='kd_title_'+suffix)
    description=st.text_area('联系说明（可以修改）',value=item['description'],max_chars=4000,key='kd_description_'+suffix)
    consent=st.checkbox('已核对双方原文，确认我的审核决定',key='kd_review_confirm_'+suffix)
    a,b=st.columns(2)
    if a.button('接受并保存联系',key='kd_accept_'+suffix,disabled=not consent):
        preview=s.pair.preview_candidate(item['run_id'],item['index'],relationship=relation,title=title,description=description)
        s.pair.repo.save(preview,request_key='discovery-accept-'+suffix,confirmed=True);st.rerun()
    if b.button('拒绝此候选',key='kd_reject_'+suffix,disabled=not consent):s.pair.reject(item['run_id'],item['index'],confirmed=True);st.rerun()


def _save_batch(s, selected, cid):
    import sqlite3
    saved = 0
    failed = []
    for item in selected:
        try:
            rid, index = item['run_id'], item['index']
            preview = s.pair.preview_candidate(rid, index)
            if any(side['document']['course_id'] != cid for side in preview['payload']['sides']):
                raise ValueError('资料已移动')
            s.pair.repo.save(preview, request_key=f'discovery-accept-{rid}_{index}', confirmed=True)
            saved += 1
        except (ValueError, OSError, sqlite3.Error):
            failed.append(item['title'])
    return saved, failed


def _batch_review(s, items, cid):
    notice = st.session_state.pop('kd_batch_notice', None)
    if notice:
        saved, failed = notice
        if saved:
            st.success(f'已加入 {saved} 条已确认联系。')
        if failed:
            st.warning('以下联系未保存，请逐条检查来源或审核状态。')
            st.text('、'.join(failed))
    choices = {x['id']: x for x in items if x['state'] == '候选'}
    if not choices:
        return
    key = 'kd_batch_' + digest(canonical(list(choices.values())))[:20]
    actions=st.container(horizontal=True)
    if actions.button(f'确认全部 {len(choices)} 条联系', icon=':material/done_all:', key=key+'_all'):
        st.session_state.kd_batch_notice = _save_batch(s, list(choices.values()), cid)
        st.rerun()
    with actions.popover('选择部分确认', icon=':material/checklist:',width='content'):
        st.caption('默认全选本次候选，取消勾选可留待以后处理。批量保存使用原建议，单条修改请在下方保存。')
        rows = [dict(保存=True, 联系=x['title'], 类型=RELATIONSHIPS.get(x['relationship'], (x['relationship'],))[0],
                     说明=x['description'], 左侧资料=x['sides'][0]['document']['filename'],
                     左侧原文=x['sides'][0]['quote'], 右侧资料=x['sides'][1]['document']['filename'],
                     右侧原文=x['sides'][1]['quote'], 依据局限=x['reliability'])
                for x in choices.values()]
        edited = st.data_editor(rows, key=key, hide_index=True, disabled=list(rows[0])[1:])
        selected = [x for x, row in zip(choices.values(), edited) if row['保存']]
        confirm = st.checkbox('我已核对所选联系及双方原文', key=key+'_confirm_'+digest(canonical([x['id'] for x in selected])))
        if st.button(f'确认并保存所选 {len(selected)} 条联系', key=key+'_save',
                     disabled=not selected or not confirm, type='primary'):
            st.session_state.kd_batch_notice = _save_batch(s, selected, cid)
            st.rerun()


def show_summary(items):
    for n,item in enumerate(items,1):
        status = 'AI 推测' if item['state']=='候选' else '已确认'
        with st.container(border=True):
            st.caption(f'{n:02d}   ·   {status}')
            st.subheader(item['title'],anchor=False)
            st.text(item['description'])
            st.caption('   /   '.join(side['document']['filename'] for side in item['sides']))
