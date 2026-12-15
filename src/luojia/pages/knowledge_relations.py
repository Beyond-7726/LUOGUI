"""Daily relation maintenance, with explicit bilateral evidence and confirmation."""
import sqlite3
from uuid import uuid4
import streamlit as st
from luojia.knowledge_relations import KnowledgeRelations,KINDS,BASES
from luojia.organization import OrganizationRepository
from luojia.research_notes import ResearchNotes
from luojia.saved_searches import canonical,digest
from luojia.workspace_navigation import show_original


def render(db):
    from luojia.ui.components import page_header
    repo=KnowledgeRelations(db)
    page_header('知识发现','输入主题，看看资料之间有哪些联系。生成的图谱会自动保存在「我的图谱」。')
    if not repo.available():
        st.info('首次启用前会备份当前数据库。打开页面不会自动升级、扫描原文或调用模型。')
        if st.button('启用知识联系管理',key='relations_enable'):
            try:repo.enable(confirmed=True);st.rerun()
            except (ValueError,OSError,sqlite3.Error) as exc:st.error(str(exc))
        return
    with st.container(key='relations_workspace'):
        try:
            from luojia.pages.knowledge_discovery import render as render_discovery
            if st.session_state.pop('open_maps',False):
                st.session_state.relations_tab='我的图谱'
            elif st.session_state.get('relations_suggestion_handoff'):
                st.session_state.relations_tab='手动关联'
                st.session_state.relation_method='已审核线索'
            elif st.session_state.get('discovery_seed'):
                st.session_state.relations_tab='发现'
            elif st.session_state.get('relations_edit_seed') or st.session_state.get('relations_handoff'):
                st.session_state.relations_tab='手动关联'
                st.session_state.relation_method='选择资料'
            elif st.session_state.get('relations_flash') or st.session_state.get('relations_target'):
                st.session_state.relations_tab='已确认联系'
            explore, history, library, editor = st.tabs(
                ['发现','我的图谱','已确认联系','手动关联'],key='relations_tab',on_change='rerun')
            if history.open:
                from luojia.pages.knowledge_discovery import saved_maps
                with history:saved_maps(repo)
            if explore.open:
                with explore:render_discovery(repo,history=history)
            if library.open:
                with library:_library(repo)
            if not editor.open:return
            with editor:
                method=st.segmented_control('关联方式',['选择资料','已审核线索'],default='选择资料',
                                            key='relation_method',label_visibility='collapsed')
                if method=='已审核线索':
                    from luojia.pages.relation_candidates import render as from_clues
                    from_clues(repo)
                else:_editor(repo)
        except (ValueError,OSError,sqlite3.Error) as exc:st.error('联系操作未完成：'+str(exc))


def _editor(repo):
    seed=st.session_state.pop('relations_edit_seed',None)
    if seed:
        p=seed['payload'];st.session_state.relations_edit_root=seed['relation_id'];st.session_state.relations_expected=seed['revision_id']
        st.session_state.relations_kind=p['relation_type'];st.session_state.relations_basis=p['basis']
        st.session_state.relations_title=p['title'];st.session_state.relations_description=p['description']
        st.session_state.relations_focus_seed=[dict(kind=f['kind'],text=f['text']) for f in p['focus']] if 'focus' in p else None
        st.session_state.relations_relationship_seed=p.get('relationship')
        st.session_state.relations_left=p['sides'][0]['document']['id'];st.session_state.relations_right=p['sides'][1]['document']['id']
        st.session_state.pop('relations_catalogs',None);st.session_state.pop('relations_preview',None)
    handoff=st.session_state.pop('relations_handoff',None)
    if handoff:
        for key in ('relations_edit_root','relations_expected','relations_catalogs','relations_preview','relations_document_query'):
            st.session_state.pop(key,None)
        st.session_state.relations_left=handoff;st.session_state.relations_filter_doc=handoff
    editing=st.session_state.get('relations_edit_root')
    with st.container():
        st.markdown('#### 更新已有联系' if editing else '#### 建立两份资料的联系')
        if editing:
            st.caption('更新会新增版本并保留旧证据。选择资料或类型变化时，请取消更新后新建。')
            if st.button('取消更新，改为新建',key='relations_cancel_edit'):
                for k in ('relations_edit_root','relations_expected','relations_catalogs','relations_preview'):st.session_state.pop(k,None)
                st.rerun()
        query=st.text_input('查找资料名称',key='relations_document_query')
        docs,total=OrganizationRepository(repo.db).list_documents(query=query,limit=500,course_id=st.session_state.get('active_space'))
        labels={d['id']:d['filename']+' · '+d['course_name'] for d in docs}
        if total>500:st.caption('显示前500份资料，请缩小文件名搜索。')
        if len(labels)<2:st.info('需要至少两份可选择资料；可调整文件名搜索。');return
        for key in ('relations_left','relations_right'):
            if st.session_state.get(key) not in labels:st.session_state.pop(key,None)
        left,right=st.columns(2)
        with left:l=st.selectbox('左侧资料',list(labels),key='relations_left',format_func=labels.get,disabled=bool(editing))
        with right:r=st.selectbox('右侧资料',list(labels),index=1,key='relations_right',format_func=labels.get,disabled=bool(editing))
        kind=st.selectbox('联系类型',list(KINDS),format_func=KINDS.get,key='relations_kind',disabled=bool(editing))
        if kind=='prerequisite':st.caption('方向含义：先学习左侧知识，有助于理解右侧资料；不是自动验证的前置结论。')
        a,b=st.columns(2)
        with a:ql=st.text_input('左侧段落关键词（可留空）',key='relations_search_left',max_chars=100)
        with b:qr=st.text_input('右侧段落关键词（可留空）',key='relations_search_right',max_chars=100)
        context=(l,r,ql,qr)
        if context!=st.session_state.get('relations_source_context'):
            st.session_state.relations_source_context=context;st.session_state.pop('relations_catalogs',None);st.session_state.pop('relations_preview',None)
        if st.button('读取双方原文',key='relations_read',disabled=l==r):
            st.session_state.relations_catalogs=[repo.catalog(l,ql),repo.catalog(r,qr)]
            st.session_state.relations_read_nonce=uuid4().hex;st.session_state.pop('relations_preview',None)
        catalogs=st.session_state.get('relations_catalogs')
        if not catalogs:return
        specs=[]
        for column,side,catalog in zip(st.columns(2),('left','right'),catalogs):
            with column:
                blocks={v['source_block_id']:v for v in catalog['blocks']}
                if not blocks:st.info('没有匹配段落，请调整关键词后重新读取。');return
                if catalog['truncated']:st.caption('只显示前200个匹配段落，请用段落关键词缩小范围。')
                bid=st.selectbox('左侧证据段落' if side=='left' else '右侧证据段落',list(blocks),format_func=lambda i,items=blocks:(items[i]['locator'] or items[i]['section'] or '文本')+' · '+items[i]['text_snapshot'][:55],key='relations_block_'+side+'_'+st.session_state.relations_read_nonce)
                block=blocks[bid];st.code(block['text_snapshot'][:8000],language=None,height=180)
                if len(block['text_snapshot'])>8000:st.caption('原文预览显示前8000字。')
                quote=st.text_area('左侧原文摘录' if side=='left' else '右侧原文摘录',value=block['text_snapshot'][:2000],key='relations_quote_'+side+'_'+bid+'_'+st.session_state.relations_read_nonce,max_chars=8000)
                specs.append({'document_id':catalog['document']['id'],'block_id':bid,'quote':quote})
        title=st.text_input('联系标题',key='relations_title',max_chars=160)
        description=st.text_area('为什么有关联（你的说明）',key='relations_description',max_chars=4000)
        basis=st.selectbox('判断依据',list(BASES),format_func=BASES.get,key='relations_basis')
        intent=digest(canonical([specs,kind,title,description,basis]))
        if intent!=st.session_state.get('relations_intent'):
            st.session_state.relations_intent=intent;st.session_state.pop('relations_preview',None)
        if st.button('预览联系',key='relations_preview_button',disabled=not title.strip()):
            st.session_state.relations_preview=repo.preview(*specs,kind=kind,title=title,description=description,basis=basis,focus=st.session_state.get('relations_focus_seed') if editing else None,relationship=st.session_state.get('relations_relationship_seed') if editing else None)
        preview=st.session_state.get('relations_preview')
        if not preview:return
        st.markdown('#### 待确认联系')
        st.write(preview['payload']['title']+' · '+KINDS[kind]+' · '+BASES[basis])
        st.caption('双方摘录可核验不代表关系结论已被证明。此联系由你建立，不标为AI自动发现。')
        for side in preview['payload']['sides']:
            st.write(side['document']['filename']);st.code(side['quote'],language=None)
        consent=st.checkbox('已核对双方原文，确认保存这条联系',key='relations_confirm_'+preview['preview_hash'])
        if st.button('确认保存联系',key='relations_save',disabled=not consent):
            attempt=st.session_state.get('relations_save_attempt')
            if not attempt or attempt['hash']!=preview['preview_hash']:
                attempt={'hash':preview['preview_hash'],'key':uuid4().hex};st.session_state.relations_save_attempt=attempt
            root=repo.save(preview,request_key=attempt['key'],confirmed=consent,expected_revision_id=st.session_state.get('relations_expected') if editing else None)
            st.session_state.relation_id=root
            for key in ('relations_edit_root','relations_expected','relations_preview'):st.session_state.pop(key,None)
            st.session_state.relations_flash='联系已保存，原资料未修改。';st.rerun()


def _library(repo):
    from luojia.pages.relation_focus import show_graph
    from luojia.pages.relation_audits import render as render_audits
    from luojia.pages.relation_exports import batch as export_batch

    message=st.session_state.pop('relations_flash',None)
    if message:st.success(message)
    target=st.session_state.pop('relations_target',None)
    if message:target=st.session_state.get('relation_id')
    cid=st.session_state.get('active_space')
    if target:
        current=repo.get(target)['payload']
        if cid and not _belongs(repo,current,cid):
            st.warning('这条联系不在当前空间。')
            target=None
        else:
            st.session_state.update(relations_query='',relations_scope='all',
                                    relations_status=current['status'],relations_filter_doc=None,
                                    relations_before=0,relations_view='阅读',relation_id=target)
    search,kind,state=st.columns([4,1.6,1.35],vertical_alignment='center')
    query=search.text_input('搜索标题、说明或资料名称',placeholder='搜索联系、概念或资料名',
                            key='relations_query',icon=':material/search:',label_visibility='collapsed',max_chars=100)
    scope=kind.selectbox('联系层级',['all','documents','focused'],format_func=lambda v:dict(
        all='全部联系',documents='文档联系',focused='概念联系')[v],key='relations_scope',label_visibility='collapsed')
    status=state.selectbox('联系状态',['active','archived'],format_func=lambda s:'使用中' if s=='active' else '已归档',
                           key='relations_status',label_visibility='collapsed')
    filter_doc=st.session_state.get('relations_filter_doc')
    if filter_doc:
        if st.button(f'仅看资料 #{filter_doc}  ·  清除',key='relations_clear_doc'):
            st.session_state.pop('relations_filter_doc',None);st.rerun()
    context=(query,status,filter_doc,scope,cid)
    if context!=st.session_state.get('relations_list_context'):
        st.session_state.relations_before=0
        st.session_state.relations_list_context=context
    before=st.session_state.get('relations_before',0)
    rows,more=repo.page(query=query,status=status,document_id=filter_doc,before=before,scope=scope,course_id=cid)
    branch=st.session_state.pop('relations_branch',None)
    if branch and any(row['relation_id']==branch for row in rows):
        st.session_state.update(relation_id=branch,relations_view='阅读')
    with st.container(key='link_views'):
        reading,graph,audit,export=st.tabs(['阅读','联系图','检查来源','批量导出'],
                                          key='relations_view',on_change='rerun')
    if graph.open:
        with graph:show_graph(repo,rows)
    with audit:render_audits(repo,rows)
    with export:export_batch(repo,rows)
    with reading:
        choices={row['relation_id']:row for row in rows}
        if target:st.session_state.relations_pin=(target,context,before)
        pin=st.session_state.get('relations_pin')
        if pin and pin[1:]==(context,before) and pin[0] not in choices:
            pinned=repo.get(pin[0])
            if not cid or _belongs(repo,pinned['payload'],cid):
                choices={pin[0]:pinned,**choices}
        else:st.session_state.pop('relations_pin',None)
        if choices:
            identifier=st.session_state.get('relation_id')
            if identifier not in choices:identifier=next(iter(choices))
            listing,detail=st.columns([1,2.1],gap='medium')
            with listing,st.container(key='link_listing',height=480 if len(choices)>6 else 'content',border=False):
                st.caption(f'本页 {len(choices)} 条联系')
                titles=[row['payload']['title'] for row in choices.values()]
                for key,row in choices.items():
                    p=row['payload']
                    label=p['title']
                    if titles.count(label)>1:
                        label+='  \n'+' · '.join(side['document']['filename'] for side in p['sides'])
                    st.button(label,key='relations_open_'+key,width='stretch',
                              type='primary' if key==identifier else 'secondary',
                              on_click=st.session_state.__setitem__,args=('relation_id',key))
            with detail,st.container(border=True,key='link_reader'):
                _detail(repo,identifier)
        elif query or filter_doc or scope!='all':st.info('没有匹配的联系，试试其他关键词或筛选条件。')
        elif status=='archived':st.info('还没有归档的联系。')
        else:
            st.info('确认后的联系会出现在这里。未确认的 AI 推测可以直接在知识图谱查看。')
            if cid and st.button('打开知识图谱',key='relations_view_map'):
                st.session_state.open_maps=True;st.rerun()
        if before or more:
            with st.container(horizontal=True):
                if st.button('返回最新联系',key='relations_latest',disabled=not before):
                    st.session_state.relations_before=0;st.rerun()
                if st.button('更早的联系',key='relations_older',disabled=not more):
                    st.session_state.relations_before=rows[-1]['seq'];st.rerun()


def _belongs(repo,payload,cid):
    return all(repo.db.scalar('SELECT course_id FROM documents WHERE id=?',
               (side['document']['id'],),None)==cid for side in payload['sides'])


def _detail(repo,identifier):
    from luojia.pair_analysis import RELATIONSHIPS
    from luojia.pages.relation_audits import summary
    from luojia.pages.relation_exports import single
    from luojia.pages.knowledge_discovery import source_location

    current=repo.get(identifier)
    history=repo.history(identifier)
    head,versions=st.columns([3.8,1.3],vertical_alignment='center')
    with versions.popover('更多',icon=':material/more_horiz:',width='stretch') as menu:
        revision=st.selectbox('联系历史（最近100版）',[v['revision_id'] for v in history],
            format_func=lambda rid:next('v'+str(v['revision'])+' · '+ResearchNotes.display_time(v['payload']['created_at'])
            for v in history if v['revision_id']==rid),key='relations_history_'+identifier+'_'+current['revision_id'])
    record=repo.get(identifier,revision)
    p=record['payload']
    head.caption(RELATIONSHIPS.get(p.get('relationship'),(KINDS[p['relation_type']],))[0]+' · '+BASES[p['basis']])
    st.subheader(p['title'],anchor=False)
    st.text(p['description'] or '未填写关系说明')
    for i,(col,side) in enumerate(zip(st.columns(2),p['sides'])):
        with col,st.container(border=True):
            if p.get('focus'):st.text(p['focus'][i]['text'])
            st.caption(side['document']['filename']+' · '+source_location(side))
            st.text(side['quote'])
            if st.button('打开原文',icon=':material/open_in_new:',key=f'relations_original_{identifier}_{record["revision"]}_{i}'):
                checks=repo.check(identifier,revision)
                if not checks[i]['valid']:raise ValueError(checks[i]['reason'])
                show_original(st.session_state,side['document']['id']);st.rerun()
    st.caption('以上为保存时的摘录 · '+repo.metadata_state(record))
    summary(repo,record)
    with st.container(horizontal=True):
        verify=st.button('核对原文',icon=':material/fact_check:',key='relations_check_'+identifier)
        if st.button('加入资料包',icon=':material/add:',key='relation_pack_'+revision):
            from luojia.pages.research_packs import queue
            queue(st.session_state,'relation',identifier,revision);st.rerun()
        single(repo,record)
        latest=revision==current['revision_id']
        if latest and st.button('编辑',icon=':material/edit:',key='relations_edit_'+identifier):
            st.session_state.relations_edit_seed=current
            st.session_state.page='discovery'
            st.rerun()
    if verify:
        for check in repo.check(identifier,revision):(st.success if check['valid'] else st.warning)(check['reason'])
    if not latest:st.info('正在查看历史版本，编辑或归档请切换到最新版本。')
    if 'candidate_origin' in p:
        from luojia.pages.relation_candidates import show_origin
        with menu:
            st.markdown('**形成过程**')
            show_origin(p['candidate_origin'])
    with menu:
        if latest:
            restore=p['status']=='archived'
            with st.container():
                consent=st.checkbox('确认恢复此联系' if restore else '确认归档此联系（保留历史）',key='relations_archive_confirm_'+revision)
                if st.button('恢复联系' if restore else '归档联系',key='relations_archive_'+revision,disabled=not consent):
                    key=st.session_state.setdefault('relations_archive_request_'+revision,uuid4().hex)
                    repo.archive(identifier,expected_revision_id=revision,request_key=key,confirmed=consent,restore=restore)
                    st.session_state.relations_target=identifier
                    st.rerun()
