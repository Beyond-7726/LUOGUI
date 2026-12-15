"""Local knowledge notes: one answer, an editable body, and preserved sources."""
import json,sqlite3
from uuid import uuid4
import streamlit as st
from luojia.research_notes import ResearchNotes, study_text
from luojia.organization import OrganizationRepository
from luojia.workspace_navigation import show_original


def _open(identifier):
    st.session_state.pop('research_version_'+identifier,None)
    st.session_state.research_note_id=identifier
    st.session_state.saved_assets_view='研究笔记'
    st.session_state.page='saved_searches'


def _locations(db,key,*,course=None,folder=None,tags=()):
    org=OrganizationRepository(db)
    courses={r['id']:r['name'] for r in db.query('SELECT id,name FROM courses ORDER BY name,id')}
    folders={r['id']:r['path'] for r in org.folder_tree()}
    labels={r['id']:r['name'] for r in org.tags()}
    if cid:=st.session_state.get('active_space'):
        from luojia.space_folders import SpaceFolders
        courses={i:n for i,n in courses.items() if i==cid}
        folders={r['id']:r['path'] for r in SpaceFolders(db).folders(cid)}
        course=cid
    c=st.selectbox('保存到知识库',[None,*courses],index=([None,*courses].index(course) if course in courses else 0),format_func=lambda i:courses.get(i,'不归入知识库'),key=key+'_course')
    f=st.selectbox('文件夹',[None,*folders],index=([None,*folders].index(folder) if folder in folders else 0),format_func=lambda i:folders.get(i,'未分类'),key=key+'_folder')
    t=st.multiselect('标签',list(labels),default=[t for t in tags if t in labels],format_func=lambda i:labels[i],key=key+'_tags',placeholder='选择标签')
    return dict(course_id=c,folder_id=f,tag_ids=t)


def _new_categories(db,key):
    with st.popover('分类',icon=':material/create_new_folder:',width='stretch',help='新建文件夹或标签'):
        kind=st.radio('新建什么',['文件夹','标签'],horizontal=True,key=key+'_kind')
        name=st.text_input('名称',key=key+'_name',max_chars=100)
        if st.button('创建',key=key+'_create',disabled=not name.strip()):
            try:
                org=OrganizationRepository(db)
                (__import__('luojia.space_folders',fromlist=['SpaceFolders']).SpaceFolders(db).create(st.session_state.active_space,name) if kind=='文件夹' and st.session_state.get('active_space') else (org.create_folder if kind=='文件夹' else org.create_tag)(name))
                st.rerun()
            except (ValueError,sqlite3.Error) as exc:st.error(str(exc))


def render_save(db,message_id,*,slot='answer'):
    if type(message_id) is not int or message_id<=0:return
    repo=ResearchNotes(db);key=f'research_save_{slot}_{message_id}'
    try:
        existing=repo.saved_for_message(message_id)
        if existing:
            st.caption('已保存'+('（在回收站中）' if existing['payload'].get('deleted') else ''))
            if st.button('打开已有笔记',key=key+'_open'):_open(existing['note_id']);st.rerun()
        if st.button('另存为副本' if existing else '保存为笔记',key=key):
            st.session_state[key+'_preview']=repo.preview_message(message_id)
            st.session_state.pop(key+'_request',None)
        preview=st.session_state.get(key+'_preview')
        if not preview:return
        s=preview['snapshot']
        with st.expander('保存笔记',expanded=True):
            st.caption('正文可以修改；原始问题、回答和引用会单独保留。仅保存到本机。')
            with st.expander('原始问题与来源'):
                st.write(s['question'])
                for cite in s['citations']:
                    st.write(str(cite.get('filename') or '未知资料')+' · '+str(cite.get('locator') or '未记录位置'))
                    st.text(cite['excerpt'])
                if not s['citations']:st.info('这条回答没有原文引用。')
            default=None
            if s.get('session'):
                ids=json.loads(s['session'].get('course_ids_json') or '[]')
                if len(ids)==1:default=ids[0]
            _new_categories(db,key+'_new')
            with st.form(key+'_form'):
                title=st.text_input('笔记标题',value=s['question'][:120] or '知识笔记',key=key+'_title',max_chars=160)
                body=st.text_area('笔记正文',value=s['answer'],key=key+'_body',height=240,max_chars=100000)
                with st.expander('保存位置和标签'):
                    location=_locations(db,key,course=default)
                submitted=st.form_submit_button('确认保存副本' if existing else '确认保存')
            if submitted:
                repo.enable(confirmed=True)
                identifier=repo.save_message(request_key=st.session_state.setdefault(key+'_request',uuid4().hex),message_id=message_id,
                    expected_snapshot_hash=preview['snapshot_hash'],title=title,body=body,as_copy=bool(existing),**location)
                _open(identifier);st.session_state.pop(key+'_preview',None);st.rerun()
            if st.button('取消',key=key+'_cancel'):
                st.session_state.pop(key+'_preview',None);st.session_state.pop(key+'_request',None);st.rerun()
    except (ValueError,sqlite3.Error,OSError) as exc:st.error('未保存，输入内容仍保留：'+str(exc))


@st.dialog('新建笔记',width='large')
def _compose(repo,course_id):
    with st.form('research_manual_form'):
        title=st.text_input('标题',key='research_manual_title',max_chars=160)
        body=st.text_area('正文',height=220,key='research_manual_body',max_chars=100000)
        location=_locations(repo.db,'research_manual',course=course_id)
        create=st.form_submit_button('创建笔记',type='primary')
    if create:
        try:
            nid=repo.create(request_key=st.session_state.setdefault('research_manual_request',uuid4().hex),
                            title=title,body=body,**location)
        except (ValueError,sqlite3.Error,OSError) as exc:
            st.error(str(exc))
            return
        st.session_state.pop('research_manual_request',None)
        st.session_state.research_note_id=nid
        st.session_state.research_keep_new=True
        st.session_state.research_clear_filters=True
        st.rerun()


def _note_filters(db,course_id,folder_id):
    from luojia.space_folders import SpaceFolders
    org=OrganizationRepository(db)
    folders={r['id']:r['path'] for r in (SpaceFolders(db).folders(course_id) if course_id else org.folder_tree())}
    tags={r['id']:r['name'] for r in org.tags()}
    if st.session_state.pop('research_clear_filters',False):
        for name,value in [('query',''),('filter_folder',None),('filter_tags',[]),('trash',False),('sort','updated')]:
            st.session_state['research_'+name]=value
    search,filters,organize,create=st.columns([4,1.4,1.55,1.9],vertical_alignment='center')
    query=search.text_input('搜索笔记',placeholder='搜索标题、正文、来源或标签',icon=':material/search:',
                            label_visibility='collapsed',key='research_query',max_chars=100)
    with filters.popover('筛选',icon=':material/tune:',width='stretch'):
        chosen_folder=st.selectbox('所在文件夹',[None,*folders],format_func=lambda i:folders.get(i,'全部文件夹'),
                                   key='research_filter_folder',disabled=folder_id is not None)
        chosen_tags=st.multiselect('包含标签',list(tags),format_func=lambda i:tags[i],key='research_filter_tags',placeholder='选择标签')
        sort=st.selectbox('时间排序',['updated','created'],format_func=lambda v:'最近更新' if v=='updated' else '最近创建',key='research_sort')
        trash=st.checkbox('查看回收站',key='research_trash')
    with organize:
        _new_categories(db,'research_new_category')
    if create.button('新建笔记',key='research_new',icon=':material/add:',type='primary',width='stretch'):
        _compose(ResearchNotes(db),course_id)
    applied=([folders[chosen_folder]] if chosen_folder in folders and folder_id is None else [])
    applied.extend(tags[i] for i in chosen_tags if i in tags)
    if trash:applied.append('回收站')
    if sort=='created':applied.append('最近创建')
    if applied:
        with st.container(horizontal=True,vertical_alignment='center'):
            st.caption(' · '.join(applied))
            if st.button('清除筛选',key='research_reset'):
                st.session_state.research_clear_filters=True
                st.rerun()
    return query,chosen_folder,chosen_tags,sort,trash


def render_library(db,*,course_id=None,folder_id=None,unfiled=False,include_descendants=False):
    repo=ResearchNotes(db)
    if not repo.ready():
        st.info('启用知识笔记后，可以独立编辑正文，并用现有文件夹和标签管理。升级前会备份数据库，不修改原始资料。')
        if st.button('启用知识笔记',key='research_enable'):
            try:repo.enable(confirmed=True);st.rerun()
            except (ValueError,sqlite3.Error,OSError) as exc:st.error(str(exc))
        return
    try:
        query,chosen_folder,chosen_tags,sort,trash=_note_filters(db,course_id,folder_id)
        context=(query,chosen_folder,tuple(chosen_tags),sort,trash,course_id,folder_id,unfiled,include_descendants)
        if st.session_state.get('research_query_context')!=context:
            if 'research_query_context' in st.session_state and not st.session_state.pop('research_keep_new',False):
                st.session_state.pop('research_note_id',None)
            st.session_state.research_offset=0;st.session_state.research_query_context=context
        offset=st.session_state.get('research_offset',0)
        rows,more=repo.page(query=query,offset=offset,course_id=course_id,folder_id=folder_id if folder_id is not None else chosen_folder,tag_ids=chosen_tags,sort=sort,deleted=trash,unfiled=unfiled,include_descendants=include_descendants)
        st.session_state.pop('research_keep_new',None)
        nid=st.session_state.get('research_note_id')
        if not rows and not nid:
            st.info('没有符合条件的笔记。' if query or trash or chosen_tags or chosen_folder else '还没有笔记。可以新建笔记，也可以从 AI 回答中保存。')
            return
        if nid and course_id and repo.organization(nid)['course_id']!=course_id:
            nid=None
        if not nid and rows:
            nid=rows[0]['note_id']
        listing,reader=st.columns([1,2.35],gap='medium')
        with listing,st.container(key='research_listing'):
            st.caption('回收站' if trash else '最近更新' if sort=='updated' else '最近创建')
            for row in rows:
                name=row['note_id']
                cat=repo.organization(name)
                label=row['payload']['title']+' · '+repo.display_time(cat['updated_at'] if sort=='updated' else cat['created_at'])[:10]
                st.button(label,key='research_open_'+name,width='stretch',type='primary' if name==nid else 'secondary',
                          on_click=st.session_state.__setitem__,args=('research_note_id',name))
            if not rows:st.caption('没有匹配的笔记。')
            if offset or more:
                a,b=st.columns(2)
                if a.button('上一页',key='research_latest',disabled=offset==0):st.session_state.research_offset=max(0,offset-25);st.session_state.pop('research_note_id',None);st.rerun()
                if b.button('下一页',key='research_older',disabled=not more):st.session_state.research_offset=offset+25;st.session_state.pop('research_note_id',None);st.rerun()
        if nid:
            cat=repo.organization(nid)
            if course_id is None or cat['course_id']==course_id:
                with reader,st.container(border=True,key='research_reader'):
                    _detail(repo,nid)
    except (ValueError,sqlite3.Error,OSError) as exc:st.error('笔记操作未完成：'+str(exc))


def _detail(repo,identifier):
    latest=repo.get(identifier);versions=repo.versions(identifier)
    # A new head needs a new frontend widget identity; clearing only server state
    # lets an older browser selection overwrite the reset on the next interaction.
    key='research_version_'+identifier+'_'+latest['revision_id']
    requested=st.session_state.pop('research_version_'+identifier,None)
    if requested in [r['revision_id'] for r in versions]:st.session_state[key]=requested
    head,history=st.columns([3,1],vertical_alignment='center')
    with history.popover('版本',icon=':material/history:',width='stretch'):
        chosen=st.selectbox('查看版本',[r['revision_id'] for r in versions],format_func=lambda v:next('v'+str(r['revision'])+' · '+repo.display_time(r['payload']['created_at']) for r in versions if r['revision_id']==v),key=key)
    record=repo.get(identifier,chosen);p=record['payload'];s=p['snapshot'];cat=repo.organization(identifier);rid=record['revision_id']
    historical=rid!=latest['revision_id']
    if historical:st.info('正在查看历史版本，编辑请切换到最新版本。')
    head.subheader(p['title'],anchor=False)
    report=study_text(record)
    st.caption(('智能学习成果' if report is not None else '手动笔记' if s is None else 'AI回答笔记 · 正文已编辑' if record['content_kind']=='user_edited_note' else 'AI回答笔记')+' · 创建：'+repo.display_time(cat['created_at'])+' · 更新：'+repo.display_time(cat['updated_at']))
    views=['阅读']
    if not historical and not p.get('deleted'):views.append('编辑')
    if s is not None:views.append('来源')
    if report is not None:views.append('导图与原文')
    views.append('更多')
    panels=dict(zip(views,st.tabs(views,key='note_views_'+rid)))
    with panels['阅读']:
        if report is not None:
            main, _, sources = report.rpartition('\n原文摘录\n')
            if not main:
                st.text(report)
            else:
                for block in main.split('\n\n'):
                    heading, _, content = block.partition('\n')
                    if heading in ('学习目标','内容概述','复习提纲','核心概念','知识联系','复习重点','待补充或核实','个人笔记'):
                        st.markdown('#### '+heading)
                        st.text(content)
                    else:
                        st.text(block)
                with panels['导图与原文']:
                    st.markdown('#### 原文摘录')
                    st.text(sources)
            tree=json.loads(record['body']).get('result')
            if isinstance(tree,dict) and tree.get('mindmap'):
                from luojia.pages.study import _mindmap_svg
                with panels['导图与原文']:
                    st.markdown('#### 思维导图')
                    try:st.markdown(_mindmap_svg(tree['mindmap']['root']),unsafe_allow_html=True)
                    except (ValueError,TypeError,KeyError,AttributeError,RecursionError):st.info('导图不完整，请查看上方提纲。')
        else:
            st.markdown(record['body'])
    if not p.get('deleted') and cat.get('course_id'):
        with panels['更多'],st.popover('从笔记发现相关知识',icon=':material/hub:'):
            concept=st.text_input('选取笔记中的概念或短句',value=p['title'][:200],max_chars=200,key='note_discovery_text_'+rid)
            if st.button('在所属知识库发现联系',key='note_discovery_'+rid,disabled=not concept.strip()):
                if concept not in record['body'] and concept not in p['title']:raise ValueError('请选择笔记正文或标题中的原文。')
                from luojia.pages.knowledge_discovery import open_discovery
                open_discovery(st.session_state,cat['course_id'],concept);st.rerun()
    if p.get('deleted') and not historical:
        st.info('笔记在回收站中。正文和来源仍保留；恢复后可重新选择保存位置和标签。')
        if st.button('恢复笔记',key='research_restore_'+identifier):
            repo.set_deleted(identifier,expected_revision_id=rid,request_key=uuid4().hex,deleted=False);st.session_state.pop('research_version_'+identifier,None);st.rerun()
    elif not historical:
        with panels['编辑']:
            with st.form('research_edit_'+rid):
                title=st.text_input('标题',value=p['title'],max_chars=160,key='research_edit_title_'+rid)
                note=p['note']
                if report is not None:
                    body=None
                    note=st.text_area('个人笔记（保留原学习成果）',value=note,max_chars=4000,key='research_annotation_'+rid)
                else:
                    body=st.text_area('正文',value=record['body'],height=300,max_chars=100000,key='research_edit_body_'+rid)
                location=_locations(repo.db,'research_edit_'+rid,course=cat['course_id'],folder=cat['folder_id'],tags=repo.tag_ids(identifier))
                save=st.form_submit_button('保存修改')
            if save:
                repo.revise(identifier,expected_revision_id=rid,request_key=uuid4().hex,title=title,body=body,note=note,organization=dict(expected=cat['organization_revision'],**location));st.session_state.pop('research_version_'+identifier,None);st.rerun()
    if s is not None:
        with panels['来源']:_answer_sources(repo,identifier,rid,s)

    panels['更多'].download_button('导出笔记 Markdown',data=repo.export_markdown(identifier,rid),file_name='note-'+identifier+'.md',mime='text/markdown',key='research_export_'+identifier)
    with panels['更多']:
        st.caption('可全选下方正文并复制。')
        st.code(report if report is not None else record['body'],language=None)
        if st.button('另存当前笔记副本',key='research_copy_'+rid,disabled=historical):
            # A copy keeps the immutable source and edited body, even after the original chat is gone.
            nid=repo.copy_note(identifier,request_key=uuid4().hex,expected_revision_id=rid)
            st.session_state.research_note_id=nid;st.rerun()
        if st.button('加入资料包',key='research_pack_'+rid):
            from luojia.pages.research_packs import queue
            queue(st.session_state,'note',identifier,rid);st.rerun()
        if not p.get('deleted') and not historical:
            confirm=st.checkbox('将笔记移入回收站（不会删除原始资料）',key='research_delete_confirm_'+rid)
            if st.button('删除笔记',disabled=not confirm,key='research_delete_'+rid):
                repo.set_deleted(identifier,expected_revision_id=rid,request_key=uuid4().hex);st.session_state.pop('research_note_id',None);st.session_state.pop('research_version_'+identifier,None);st.rerun()


def _answer_sources(repo,identifier,rid,s):
    with st.container():
        if s is None:st.info('手动笔记没有 AI 回答或原文引用。')
        else:
            st.write('原始问题');st.write(s['question'])
            st.write('原始回答（编辑正文不会改变它）');st.markdown(s['answer'])
            from luojia.pages.related_assets import source_notice
            source_notice(repo.db,'note',identifier,rid)
            for i,cite in enumerate(s['citations']):
                st.write(str(cite.get('filename') or '未知资料')+' · '+str(cite.get('locator') or '未记录位置'))
                st.text(cite['excerpt'])
                if st.button('打开来源资料',key=f'research_original_{rid}_{i}'):
                    checks=repo.check(identifier,rid)
                    if not checks[i]['valid']:st.warning(checks[i]['reason'])
                    else:show_original(st.session_state,cite['document_id']);st.rerun()
            if not s['citations']:st.info('这条回答没有原文引用。')
            if st.button('返回原始问答',key='research_chat_'+rid):
                if not repo.db.query_one('SELECT id FROM sessions WHERE id=?',(s['session_id'],)):st.warning('原始会话已不存在，回答快照仍保留。')
                else:st.session_state.chat_session_id=s['session_id'];st.session_state.page='chat';st.rerun()
            if st.button('仅用引用资料继续提问',key='research_continue_'+identifier,disabled=not s['citations']):
                from luojia.pages.related_assets import continue_note
                continue_note(st.session_state,repo.db,identifier,rid);st.rerun()
            st.caption('继续提问仍需按现有流程确认远程发送，不会自动发送笔记正文。')
