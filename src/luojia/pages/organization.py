"""Personal library workspace: navigation, selection, organization and original."""
from __future__ import annotations

from html import escape
from pathlib import Path

import streamlit as st

from luojia.db import get_db
from luojia.document_open import OpenDocumentError, open_document, resolve_document
from luojia.organization import OrganizationError, OrganizationRepository
from luojia.original_preview import PreviewError, read_original
from luojia.ui.components import back_button, breadcrumb, page_header


_KINDS = {'create_folder': '新建文件夹', 'rename_folder': '重命名文件夹',
          'delete_folder': '删除文件夹并保留资料', 'create_tag': '新建标签',
          'rename_tag': '重命名标签', 'delete_tag': '删除标签', 'edit_documents': '调整资料归属或标签'}


def _action(fn, message):
    try:
        fn()
    except (OrganizationError, PreviewError, OpenDocumentError) as exc:
        st.error(str(exc))
        return
    st.session_state['pkm_flash'] = message
    st.session_state['pkm_reset_selection'] = True
    st.rerun()


def _clear_filters():
    _back_to_list()
    for key, value in {'pkm_query': '', 'pkm_scope': -1, 'pkm_filter_tags': [],
                       'pkm_type': '', 'pkm_course': 0, 'pkm_descendants': True,
                       'pkm_page': 1}.items():
        st.session_state[key] = value


def _back_to_list():
    st.session_state.pop('pkm_view',None);st.session_state.pop('pkm_preview',None)
    st.session_state.pkm_page=1


def _leave_library(state):
    """「← 返回资料空间」之前的清理。

    不动 ``active_space``：资料库管理的入口在空间内，返回必须落回**该空间的空间内页**
    而不是空间列表，否则用户要重新点一次才能继续（任务书 P1-C「返回后保留选定空间」）。
    ``kb_course_id`` 是旧知识库页遗留的课程指针，按原逻辑同步一次，保持向后兼容。
    """
    state.pop('pkm_view',None);state.pop('pkm_preview',None)
    state.pop('kb_course_browser',None)
    course=state.get('pkm_course') or None
    if course:state['kb_course_id']=course
    else:state.pop('kb_course_id',None)


def _import_index_result(db, cid):
    """把「刚导入的这批资料索引结果」说清楚。

    ``spaces.index_imported`` 会把成败写进 ``space_import_index``。这里不渲染，
    用户就只看到「导入成功」，不知道索引有没有完成、失败的那几份为什么失败——
    图片资料在本机没有 OCR 引擎时，正是这样被误认为「已经能搜了」。
    """
    result = st.session_state.pop('space_import_index', None)
    if not result:
        return
    if result.get('queued'):
        st.info(f"已安排 {result['queued']} 份资料在后台建立索引，可在任务中心查看。")
        if st.button('查看索引任务',key='import_tasks'):
            st.session_state.page='task_center';st.rerun()
    done = list(result.get('done') or [])
    failed = list(result.get('failed') or [])
    if done:
        st.caption(f'已为 {len(done)} 份资料建立索引。')
    for item in failed:
        reason = str(item.get('reason') or '').strip() or '原因未知，可在资料行里点「重试索引」查看。'
        st.warning('有资料没能建立索引：' + reason)


def _empty_state(db,*,scope,query,has_type_filter,has_tag_filter,space_docs):
    """六类空状态：列表为空时必须说清「为什么空」，不能一句话打发。

    前四种是「列表为空」分支；「索引未建立 / 索引失败 / 原文丢失」是单行状态，
    在 ``_document_list`` 的行内渲染，不要混进来。
    """
    from luojia.ui.components import empty_state
    if scope>0:
        name=db.scalar('SELECT name FROM pkm_folders WHERE id=?',(scope,),None)
        empty_state(':material/folder_open:',f'文件夹「{name or "当前文件夹"}」还没有资料。')
        if st.button('导入到这个文件夹',key='empty_import_folder',type='primary'):
            from luojia.pages.spaces import open_import
            open_import(st.session_state.get('active_space'),scope);st.rerun()
        return
    if query:
        empty_state(':material/search_off:',f'没有文件名包含「{query}」的资料。')
        if st.button('清除搜索',key='empty_clear_query'):
            st.session_state.pkm_query='';st.session_state.pkm_page=1;st.rerun()
        return
    if has_type_filter or has_tag_filter:
        empty_state(':material/filter_alt_off:','当前筛选条件下没有资料。')
        st.button('清除筛选',key='empty_clear_filters',on_click=_clear_filters)
        return
    if not space_docs:
        empty_state(':material/library_books:','这个资料空间还没有资料。')
        if st.button('导入资料',key='empty_import_space',type='primary'):
            from luojia.pages.spaces import open_import
            open_import(st.session_state.get('active_space'));st.rerun()
        return
    empty_state(':material/folder_open:','这里还没有资料。可清除筛选，或从「导入资料」添加文件。')


def _toolbar(db,cid,folders_ready):
    """顶部操作条：导入 / 新建文件夹 / 批量操作。导入入口全页只此一处。"""
    from luojia.pages.spaces import open_import
    create,upload,more=st.columns(3)
    with upload:
        if st.button('导入资料',key='library_import',type='primary',use_container_width=True):
            if cid:
                scope=st.session_state.get('pkm_scope',-1)
                open_import(cid,scope if scope>0 else None);st.rerun()
            from luojia.workspace_navigation import _remember_library
            _remember_library(st.session_state)
            st.session_state.pkm_import_open=True;st.rerun()
    with create:
        if st.button('新建文件夹',key='library_new_folder',use_container_width=True):
            # 未启用时不再静默失败（旧行为会让「建文件夹并导入」降级成根目录导入，
            # 用户看不出区别），改成打开一份可阅读的审批说明。
            if not cid:st.session_state['pkm_notice']='请先进入一个资料空间，再新建文件夹。'
            elif folders_ready:st.session_state.library_folder_open=not st.session_state.get('library_folder_open',False)
            else:st.session_state.space_folder_approval_open=True
    with more:
        with st.popover('批量操作',use_container_width=True):
            _batch_operations(db,cid)
    if cid and not folders_ready and st.session_state.get('space_folder_approval_open'):
        from luojia.ui.space_folder_ui import approval_card
        if approval_card(db,prefix='lib_'):st.session_state['library_folder_open']=True
    if cid and folders_ready and st.session_state.get('library_folder_open'):
        from luojia.space_folders import SpaceFolders
        with st.form('library_quick_folder'):
            name=st.text_input('文件夹名称',max_chars=100)
            if st.form_submit_button('创建文件夹'):
                try:
                    folder=SpaceFolders(db).create(cid,name)
                    st.session_state.pkm_scope=folder
                    st.session_state.library_folder_open=False
                    st.session_state.pkm_flash='文件夹已创建，可直接导入资料。'
                    st.rerun()
                except ValueError as exc:st.error(str(exc))


def _batch_operations(db,cid):
    """批量操作集中在一处，不再散落在列表上下。

    选择来源是 ``pkm_select_saved_ids``（列表页的勾选状态），这里只读不写，
    因此顺序渲染不会和列表页互相覆盖。
    """
    repo=OrganizationRepository(db)
    selected=list(st.session_state.get('pkm_select_saved_ids',[]))
    st.caption(f'已选择 {len(selected)} 份资料' if selected else '还没有选择资料。请在下方列表打开「选择多份资料」后勾选。')
    folders,tags=repo.folder_tree(),repo.tags()
    labels={f['id']:f['path'] for f in folders};names={t['id']:t['name'] for t in tags}
    move,tags_view,tools,history=st.tabs(['移动','标签','工具','撤销'])
    with move:
        folder_id=st.selectbox('移动到',[0,*labels],format_func=lambda i:labels.get(i,'未归档'),key='pkm_move_target')
        if st.button('移动所选资料',key='pkm_move_apply',disabled=not selected or len(selected)>500):
            _action(lambda:repo.edit_documents(selected,folder_id=folder_id or None,move=True),
                    f'已移动 {len(selected)} 份资料；可在操作记录撤销。')
    with tags_view:
        add=st.multiselect('添加标签',list(names),format_func=names.get,key='pkm_add_tags',placeholder='选择标签')
        remove=st.multiselect('移除标签',list(names),format_func=names.get,key='pkm_remove_tags',placeholder='选择标签')
        if st.button('应用标签修改',key='pkm_tag_apply',disabled=not selected or len(selected)>500 or not (add or remove)):
            _action(lambda:repo.edit_documents(selected,move=False,add_tags=add,remove_tags=remove),
                    f'已更新 {len(selected)} 份资料的标签；可在操作记录撤销。')
        st.divider()
        _tag_controls(repo,names)
    with tools:
        if st.button('用 AI 整理所选资料',key='pkm_ai_organize_selected',disabled=not 0<len(selected)<=50,use_container_width=True):
            from luojia.workspace_navigation import show_ai_organization
            show_ai_organization(st.session_state,selected);st.rerun()
        if st.button('阅读或提问所选资料',key='pkm_read_selected',disabled=not selected or len(selected)>2000,use_container_width=True):
            from luojia.workspace_navigation import show_reading
            show_reading(st.session_state,document_ids=selected);st.rerun()
        if st.button('AI 帮我分文件夹',key='pkm_batch_filing',use_container_width=True):
            scope=st.session_state.get('pkm_scope',-1)
            chosen,total=repo.list_documents(query=st.session_state.get('pkm_query',''),folder_id=scope if scope>0 else None,unfiled=scope==0,
                tag_ids=st.session_state.get('pkm_filter_tags',[]),file_type=st.session_state.get('pkm_type',''),course_id=st.session_state.get('pkm_course') or None,
                include_descendants=st.session_state.get('pkm_descendants',True),limit=500)
            if 2<=total<=200:
                st.session_state.batch_filing_handoff=[r['id'] for r in chosen];st.session_state.page='batch_filing';st.rerun()
            elif total==1:
                from luojia.workspace_navigation import show_ai_organization
                show_ai_organization(st.session_state,[chosen[0]['id']]);st.rerun()
            elif total==0:st.info('这里没有待整理资料，请先上传文件。')
            else:st.info('当前资料较多，请先缩小文件夹或文件名范围，每次最多整理200份。')
        st.divider()
        if cid and st.button('索引状态与重建',key='space_index_entry',use_container_width=True):
            st.session_state.page='space_index';st.rerun()
        if st.button('检索正文（更多方式）',key='pkm_content_search',use_container_width=True):
            from luojia.workspace_navigation import show_content_search
            show_content_search(st.session_state);st.rerun()
        if st.button('资料查重',key='pkm_duplicates_entry',use_container_width=True):
            st.session_state.page='duplicates';st.rerun()
        if st.button('查看 AI 整理记录',key='pkm_suggestions_entry',use_container_width=True):
            st.session_state.page='suggestions';st.rerun()
    with history:
        _history(repo, cid)


def render(db=None):
    db=db if db is not None else get_db();repo=OrganizationRepository(db)
    cid=st.session_state.get('active_space')
    space_name=db.scalar('SELECT name FROM courses WHERE id=?',(cid,),None) if cid else None
    if space_name:breadcrumb('资料空间',space_name,'资料库管理')
    else:breadcrumb('全部资料空间','资料库管理')
    if back_button('← 返回资料空间','kb',key='pkm_home',before=_leave_library):return
    page_header('资料库管理','在这里导入、整理和阅读资料。点击文件名即可查看原文。')
    from luojia.ui.data_location_ui import render_legacy_notice
    render_legacy_notice(db)
    if st.session_state.pop('space_scope_reset',False):
        # 切空间后文件夹范围已无意义（文件夹 id 属于上一个空间），统一回到「全部资料」。
        # 明确说出来，避免用户把「空列表」理解成资料丢失。类型/标签/关键词筛选不重置。
        st.session_state['pkm_scope']=-1
        st.info('已切换资料空间，资料范围已恢复为「全部资料」。类型、标签和关键词筛选仍然保留。')
    if message:=st.session_state.pop('pkm_flash',None):st.success(message)
    if notice:=st.session_state.pop('pkm_notice',None):st.info(notice)
    from luojia.space_folders import SpaceFolders
    folders_ready=SpaceFolders(db).available() if cid else False
    _toolbar(db,cid,folders_ready)
    if st.session_state.get('pkm_import_open'):
        if st.button('返回资料列表',key='pkm_import_close'):
            from luojia.workspace_navigation import return_to_library
            return_to_library(st.session_state);st.session_state.page='kb';st.rerun()
        from luojia.pages.quick_import import render as render_import
        render_import(db)
        return
    try:
        folders,tags=repo.folder_tree(),repo.tags()
        if cid:
            folders=SpaceFolders(db).folders(cid)
            st.session_state.pkm_course=cid
            receipt=st.session_state.pop('space_import_receipt',None)
            if receipt:
                st.success(f"导入到当前空间：成功{receipt['added']}份，跳过{receipt['skipped']}份，失败{receipt['failed']}份。")
                for item in receipt['errors']:st.warning(str(item['path'])+'：'+item['reason'])
                _import_index_result(db,cid)
            pending_index=st.session_state.get('emb_import_'+str(cid))
            if pending_index:
                from luojia.pages.embedding_consent import render_index_request
                st.caption('这些文件已保存在本机。取消云端索引不会删除已保存文件。')
                render_index_request(db,pending_index,kind='upload',slot='space_import_'+str(cid))
        labels={f['id']:f['path'] for f in folders};names={t['id']:t['name'] for t in tags}
        left,main=st.columns([1,3.6],gap='large')
        with left:
            st.markdown('#### 文件夹')
            st.caption('文件夹用于在空间内进一步分组。未放入文件夹的资料仍保留在所属空间。')
            scopes=[-1,0,*labels]
            if st.session_state.get('pkm_scope',-1) not in scopes:
                # 兜底：不经过 switch_space 直接进到资料库（例如从旧书签、从导入回跳）时，
                # 残留的文件夹 id 也必须落到「全部资料」，否则会显示成空列表。
                st.session_state.pkm_scope=-1
                st.caption('原来的文件夹筛选在当前空间不存在，已恢复为「全部资料」。')
            st.radio('浏览位置',scopes,key='pkm_scope',on_change=_back_to_list,
                format_func=lambda i:'全部资料' if i==-1 else '未放入文件夹' if i==0 else labels[i],label_visibility='collapsed')
            _folder_controls(repo,folders,labels)
        with main:
            st.text_input('按文件名搜索',key='pkm_query',placeholder='输入文件名的一部分',on_change=_back_to_list)
            # 筛选常驻一行：类型、标签、所属空间、子文件夹集中在资料列表上方（P1-D.4）。
            kinds=['',*[r[0] for r in db.query('SELECT DISTINCT file_type FROM documents ORDER BY file_type')]]
            courses={r['id']:r['name'] for r in db.query('SELECT id,name FROM courses ORDER BY name')}
            if cid:courses={k:v for k,v in courses.items() if k==cid}
            if st.session_state.get('pkm_type','') not in kinds:st.session_state.pkm_type=''
            if st.session_state.get('pkm_course') not in courses:st.session_state.pkm_course=0
            st.session_state.pkm_filter_tags=[i for i in st.session_state.get('pkm_filter_tags',[]) if i in names]
            st.session_state.setdefault('pkm_descendants',True)
            type_col,tag_col,course_col,sub_col=st.columns([1,1.2,1,1])
            with type_col:
                st.selectbox('资料类型',kinds,format_func=lambda t:t.upper().lstrip('.') if t else '全部类型',key='pkm_type',on_change=_back_to_list)
            with tag_col:
                st.multiselect('标签',list(names),format_func=names.get,key='pkm_filter_tags',placeholder='选择标签',on_change=_back_to_list)
            with course_col:
                st.selectbox('所属空间',list(courses) if cid else [0,*courses],format_func=lambda i:courses.get(i,'全部空间'),key='pkm_course',on_change=_back_to_list)
            with sub_col:
                st.checkbox('包含子文件夹',key='pkm_descendants',on_change=_back_to_list)
                st.button('清除筛选',on_click=_clear_filters,key='pkm_clear')
            scope=st.session_state.pkm_scope
            filters=dict(query=st.session_state.get('pkm_query',''),folder_id=scope if scope>0 else None,unfiled=scope==0,
                tag_ids=st.session_state.get('pkm_filter_tags',[]),file_type=st.session_state.get('pkm_type',''),
                course_id=st.session_state.get('pkm_course') or None,include_descendants=st.session_state.get('pkm_descendants',True))
            fingerprint=repr(filters)
            if st.session_state.get('pkm_filter_fingerprint')!=fingerprint:
                st.session_state.pkm_page=1;st.session_state.pkm_filter_fingerprint=fingerprint
            if st.session_state.get('pkm_view'):
                if st.button('返回文件列表',key='pkm_back'):_back_to_list();st.rerun()
                _detail(db,repo,labels,names)
            else:
                _,total=repo.list_documents(**filters,limit=1);pages=max(1,(total+49)//50)
                st.session_state.pkm_page=min(max(1,st.session_state.get('pkm_page',1)),pages)
                page=st.number_input('页码',min_value=1,max_value=pages,step=1,key='pkm_page') if pages>1 else 1
                rows,_=repo.list_documents(**filters,limit=50,offset=(page-1)*50)
                st.caption((labels.get(scope,'未放入文件夹' if scope==0 else '全部资料'))+' · '+str(total)+'份')
                if not rows:
                    space_docs=db.scalar('SELECT count(*) FROM documents WHERE course_id=?',(cid,),0) if cid else db.scalar('SELECT count(*) FROM documents',(),0)
                    _empty_state(db,scope=scope,query=st.session_state.get('pkm_query',''),
                        has_type_filter=bool(st.session_state.get('pkm_type')),has_tag_filter=bool(st.session_state.get('pkm_filter_tags')),
                        space_docs=space_docs)
                else:
                    if total and st.button('阅读或搜索这些资料',key='pkm_reading'):
                        from luojia.workspace_navigation import show_reading
                        show_reading(st.session_state,filters=filters);st.rerun()
                    _document_list(repo,rows,labels,names,filters=filters,total=total)
    except OrganizationError as exc:st.error(str(exc))


def _folder_controls(repo, folders, labels):
    if not folders and st.session_state.get('active_space'):return
    with st.popover('管理文件夹',icon=':material/folder_open:'):
        if not st.session_state.get('active_space'):
            with st.form('pkm_create_folder'):
                name = st.text_input('新文件夹名称')
                parent = st.selectbox('上级文件夹', [0, *labels], format_func=lambda i: labels.get(i, '顶层'))
                if st.form_submit_button('创建文件夹'):
                    _action(lambda: __import__('luojia.space_folders',fromlist=['SpaceFolders']).SpaceFolders(repo.db).create(st.session_state.active_space,name,parent or None) if st.session_state.get('active_space') else repo.create_folder(name,parent or None), '已创建文件夹。')
        if folders:
            selected = st.selectbox('要修改的文件夹', list(labels), format_func=labels.get)
            with st.form(f'pkm_edit_folder_{selected}'):
                name = st.text_input('文件夹新名称')
                if st.form_submit_button('重命名文件夹'):
                    _action(lambda: repo.rename_folder(selected, name), '文件夹已重命名。')
                confirmed = st.checkbox('确认删除：直属资料、笔记和子文件夹将移到上一级，内容保留')
                if st.form_submit_button('删除文件夹'):
                    if confirmed:
                        _action(lambda: repo.delete_folder(selected), '文件夹已删除，资料和子文件夹已保留；可在操作记录撤销。')
                    else:
                        st.warning('请先确认删除方式。')


def _tag_controls(repo, names):
    with st.container():
        st.markdown('**管理标签**')
        with st.form('pkm_create_tag'):
            name = st.text_input('新标签名称')
            if st.form_submit_button('创建标签'):
                _action(lambda: repo.create_tag(name), '已创建标签。')
        if names:
            selected = st.selectbox('要修改的标签', list(names), format_func=names.get)
            with st.form(f'pkm_edit_tag_{selected}'):
                name = st.text_input('标签新名称')
                if st.form_submit_button('重命名标签'):
                    _action(lambda: repo.rename_tag(selected, name), '标签已重命名。')
                confirmed = st.checkbox('确认删除标签及其关联，资料和笔记保留')
                if st.form_submit_button('删除标签'):
                    if confirmed:
                        _action(lambda: repo.delete_tag(selected), '标签已删除，资料保留；可在操作记录撤销。')
                    else:
                        st.warning('请先确认删除标签。')


def _document_list(repo, rows, labels, names, *, filters=None, total=None):
    from luojia.document_selection import matching_ids,set_page,sync_page
    context = st.session_state.pkm_filter_fingerprint
    if st.session_state.pop('pkm_reset_selection', False) or st.session_state.get('pkm_selection_context') != context:
        for key in list(st.session_state):
            if key.startswith(('pkm_choose_', 'pkm_select_all_')):
                del st.session_state[key]
        st.session_state.pkm_selection_context = context
        st.session_state.pkm_select_saved_ids=[]
    if not rows:
        # 空列表由 render() 按六类空状态分支处理，这里只做防御性返回。
        return
    st.session_state.setdefault('pkm_select_mode',st.session_state.get('pkm_select_saved_mode',False))
    choosing=st.toggle('选择多份资料',key='pkm_select_mode')
    st.session_state.pkm_select_saved_mode=choosing
    ids=[r['id'] for r in rows]
    selection_key='pkm_select_all_'+str(st.session_state.pkm_page)
    chosen=set(st.session_state.pkm_select_saved_ids)
    if choosing:
        st.session_state[selection_key]=bool(ids) and set(ids)<=chosen
        def toggle_page():set_page(st.session_state,ids,st.session_state[selection_key])
        st.checkbox('选择本页全部资料',key=selection_key,on_change=toggle_page)
        if filters is not None and st.button('选择全部结果',key='pkm_select_results'):
            all_ids=matching_ids(repo,filters)
            st.session_state.pkm_select_saved_ids=all_ids
            for i in ids:st.session_state['pkm_choose_'+str(i)]=i in all_ids
            st.rerun()
        if st.button('清空选择',key='pkm_clear_selection'):
            st.session_state.pkm_select_saved_ids=[]
            for i in ids:st.session_state['pkm_choose_'+str(i)]=False
            st.rerun()
    from luojia.domains.km.status import describe_many
    # 列表页不传向量侧证据（那要加载向量库），所以状态只会说「已建立索引」，
    # 不替用户断言能不能问答；但 OCR 识别了几页、后台任务是否失败、片段是不是
    # 真的存在这些必须露出来，否则「任务完成了却搜不到内容」没人能看出原因。
    # 片段数按 chunks 表实数核对，不信 documents.chunk_count 的历史值。
    page_ids=[int(r['id']) for r in rows]
    chunk_counts={int(r['document_id']):int(r['n']) for r in repo.db.query(
        'SELECT document_id,COUNT(*) n FROM chunks WHERE document_id IN ('
        +','.join('?' for _ in page_ids)+') GROUP BY document_id',tuple(page_ids))} if page_ids else {}
    states={s.document_id:s for s in describe_many(repo.db,[
        {**r,'chunk_count':chunk_counts.get(int(r['id']),0)} for r in rows])}
    for row in rows:
        identifier=row['id']
        if choosing:
            select,title=st.columns([.35,5])
            with select:
                st.session_state.setdefault('pkm_choose_'+str(identifier),identifier in st.session_state.get('pkm_select_saved_ids',[]))
                st.checkbox('选择 '+row['filename'],key='pkm_choose_'+str(identifier),label_visibility='collapsed',on_change=sync_page,args=(st.session_state,ids))
        else:title=st.container()
        with title:
            if st.button(row['filename'],key='pkm_view_'+str(identifier),use_container_width=True):
                st.session_state.pkm_view=identifier;st.session_state.pkm_preview=identifier;st.rerun()
            folder_label=labels.get(row['folder_id'])
            if folder_label is None and row['folder_id'] is not None:folder_label='历史共享目录 / '+repo.db.scalar('SELECT name FROM pkm_folders WHERE id=?',(row['folder_id'],),'目录已失效')
            st.caption('所属空间：'+row['course_name']+' · 文件夹：'+(folder_label or '未放入文件夹'))
            state=states.get(identifier)
            if row['status']=='failed':
                # 失败行沿用原有文案：用户靠这句确认「原文还在」，行内还有重试按钮。
                st.caption('原文已保存 · 索引：未完成，原文保留')
                # 原因必须写出来：不写的话用户只知道失败，不知道该装引擎还是换文件。
                reason=str(row.get('error_message') or '').strip()
                if reason:
                    st.caption('失败原因：'+reason)
            elif state is not None:
                st.caption('原文已保存 · '+state.summary)
                if state.ocr_running:
                    st.caption('正在识别图片文字')
            if row['status']=='failed':
                # 索引失败不藏在设置里：行内直接给重试（P1-D.2）。
                if st.button('重试索引',key='pkm_retry_index_'+str(identifier)):
                    from luojia.pages.spaces import index_imported
                    from luojia.pages.background import queue_indexes
                    from luojia.embedding_workflow import remote_config
                    cid=repo.db.scalar('SELECT course_id FROM documents WHERE id=?',(identifier,))
                    if remote_config(repo.db) is not None:
                        from luojia.pages.spaces import enter
                        enter(cid,'space_index')
                        st.session_state['emb_rebuild_'+str(cid)]=identifier
                        st.rerun()
                    if queue_indexes(repo.db,cid,[identifier]):
                        st.session_state.space_import_index=dict(queued=1)
                        st.rerun()
                    bar=st.progress(0.0,text='正在重试…')
                    done,failed=index_imported(repo.db,[identifier],bar)
                    if failed:st.error('重试未完成：'+str(failed[0]['reason']))
                    else:st.session_state['pkm_flash']='已重新建立索引。'
                    st.rerun()
    selected=list(st.session_state.pkm_select_saved_ids)
    if not choosing:return
    st.caption(f'已选择 {len(selected)} / {total if total is not None else len(rows)} 份资料；翻页保留选择，更改筛选会清空选择。')
    if len(selected)>500:st.info('已选中全部结果。手动移动每次最多500份，AI整理每次最多50份，请减少选择后操作。')
    st.caption('批量移动、批量标签、AI 整理与阅读入口都在上方的「批量操作」里。')


def _detail(db,repo,labels,names):
    identifier=st.session_state.get('pkm_view')
    row=db.query_one('SELECT * FROM documents WHERE id=?',(identifier,))
    if row is None:st.warning('这份资料的记录已不存在。');return
    current_course=st.session_state.get('active_space') or st.session_state.get('pkm_course')
    if current_course and row['course_id']!=current_course:
        st.warning('这份资料不在当前资料空间，请返回列表重新选择。');return
    state=repo.document_state(identifier)
    st.subheader(row['filename'])
    course_name=db.scalar('SELECT name FROM courses WHERE id=?',(row['course_id'],),'未找到知识库')
    st.caption('所属空间：'+course_name)
    st.caption('所在文件夹：'+labels.get(state['folder_id'],'未放入文件夹'))
    # 统一状态：解析 / 正文来源 / 检索 / 后台任务 / 质量体检。见 domains.km.status。
    from luojia.domains.km.status import describe as describe_status
    doc_status = describe_status(db, row)
    st.caption(' · '.join(f'{label} {text}' for label, text, _tone in doc_status.lines))
    if not doc_status.retrievable and doc_status.blocking_reason:
        st.markdown(
            f'<div class="lj-note warn" style="font-size:.78rem;">'
            f'这份资料现在还不能用于问答：{doc_status.blocking_reason}。</div>',
            unsafe_allow_html=True,
        )
    if st.button('阅读与提问',key='pkm_read_one',type='primary'):
        from luojia.workspace_navigation import show_reading
        show_reading(st.session_state,document_ids=[identifier]);st.rerun()
    with st.popover('更多资料操作'):
        _detail_more(db,repo,labels,names,row,state)
    quality_key='pkm_quality_'+str(identifier)
    if st.button('资料质量体检',key=quality_key):
        st.session_state[quality_key+'_open']=not st.session_state.get(quality_key+'_open',False)
    if st.session_state.get(quality_key+'_open'):
        if not current_course:
            st.info('请先在「所属空间」选择这份资料所在的空间，再查看质量体检。')
        else:
            from luojia.ui.document_quality_ui import render as render_quality
            render_quality(db,identifier,course_ids=[current_course])
    from luojia.pages.related_assets import render as render_related
    render_related(db,[identifier],context='original_'+str(identifier))
    target=resolve_document(identifier,db=db)
    if not target.ok:st.warning(target.message);return
    if st.button('用默认程序打开原文件',key='pkm_open_'+str(identifier)):
        _action(lambda:open_document(resolve_document(identifier,db=db)),'已请求打开原文件。')
    try:
        preview = read_original(db, identifier)
        st.download_button('下载原文件', preview.data, file_name=preview.filename, key=f'pkm_download_{identifier}')
        if preview.warning:
            st.warning(preview.warning)
        if preview.parsed and preview.parsed.sections:
            st.caption('原文内容 · 原始排版请打开或下载文件。')
            sections = preview.parsed.sections
            def source_label(i):
                section = sections[i]
                # A TXT parser fallback can be the stored hash-prefixed stem,
                # which is not a real chapter/location to show to a user.
                stem = Path(preview.parsed.filename).stem
                return next((v for v in (section.locator, section.section) if v and v != stem),
                            '正文' if len(sections) == 1 else f'文本段 {i+1}')
            part = st.selectbox('来源位置', range(len(sections)),
                format_func=source_label, key=f'pkm_part_{identifier}')
            section = sections[part]
            st.caption(source_label(part) + ' · 原文解析文本')
            st.markdown('<div class="lj-source-excerpt" role="region" aria-label="原文解析文本" '
                'style="max-height:350px;overflow:auto;padding:1rem;background:var(--lj-surface);'
                'border:1px solid var(--lj-line);border-radius:.5rem;">' + escape(section.text) + '</div>', unsafe_allow_html=True)
    except PreviewError as exc:
        st.warning(str(exc))



def _detail_more(db,repo,labels,names,row,state):
    identifier=row['id']
    st.caption('标签：'+('、'.join(names[t] for t in state['tag_ids'] if t in names) or '暂无标签'))
    st.caption('导入时间：'+row['created_at'])
    if st.button('重新载入原文',key='pkm_preview_'+str(identifier)):st.session_state.pkm_preview=identifier
    if st.button('查看本资料的 AI 建议', key=f'pkm_ai_{identifier}'):
        from luojia.workspace_navigation import show_suggestions
        show_suggestions(st.session_state, identifier)
        st.rerun()
    if st.button('查看或建立知识联系',key=f'pkm_relations_{identifier}'):
        st.session_state.relations_handoff=identifier;st.session_state.page='discovery';st.rerun()
    if st.button('资料状态与检查', key=f'pkm_health_{identifier}'):
        from luojia.workspace_navigation import show_status
        show_status(st.session_state, identifier)
        st.rerun()
    with st.container():
        st.markdown('**整理这份资料**')
        with st.form(f'pkm_single_{identifier}'):
            folder_ids = [0, *labels]
            destination = st.selectbox('所属文件夹', folder_ids, index=folder_ids.index(state['folder_id'] or 0),
                                       format_func=lambda i: labels.get(i, '未归档'))
            selected_tags = st.multiselect('文档标签', list(names), default=state['tag_ids'], format_func=names.get,placeholder='选择标签')
            if st.form_submit_button('保存资料整理'):
                _action(lambda: repo.edit_documents([identifier], folder_id=destination or None, move=True,
                    add_tags=set(selected_tags)-set(state['tag_ids']), remove_tags=set(state['tag_ids'])-set(selected_tags)), '资料整理已保存。')
    if st.button('进入所属知识库问答', key=f'pkm_ask_{identifier}', use_container_width=True):
        from luojia.workspace_navigation import show_course_chat
        try:
            show_course_chat(st.session_state,db,identifier)
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    st.caption('问答沿用该资料所属知识库的检索范围。')

def _history(repo, course_id=None):
    title = '操作记录与撤销（本空间）' if course_id else '操作记录与撤销'
    with st.container():
        st.caption(title)
        operations = repo.operations(course_id=course_id)
        if not operations:
            st.caption('尚无整理操作。')
        else:
            st.caption('撤销只影响这一条操作涉及的资料与文件夹；改动过之后会被拒绝覆盖。')
        for operation in operations:
            text, button = st.columns([5, 1])
            with text:
                st.caption(f"{operation['created_at'][:19]} · {_KINDS.get(operation['kind'], operation['kind'])}" +
                           (' · 已撤销' if operation['undone_at'] else ''))
            with button:
                if st.button('撤销', key='pkm_undo_' + operation['operation_id'], disabled=bool(operation['undone_at'])):
                    _action(lambda op=operation: repo.undo(op['operation_id']), '已恢复操作前的组织信息。')
        st.caption('只恢复组织信息。相关对象有后续修改时会拒绝覆盖，请先撤销后续操作。')
