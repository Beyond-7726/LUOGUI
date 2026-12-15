"""Space-first shell; reuse courses and existing AI/review services."""
import streamlit as st
from luojia.repositories import CourseRepository
from luojia.space_folders import SpaceFolders
from luojia.ui.components import back_button, breadcrumb, page_header

#: 侧边栏一级入口。「资料库」不再是独立入口：它属于某个空间内部，
#: 入口在空间内页（见 render 的「空间内页」分支），page 键 organization 保留为二级可达。
NAV=[('kb','资料空间',':material/dashboard:'),('study','智能学习',':material/school:'),('chat','AI 对话',':material/chat:'),('discovery','知识发现',':material/hub:'),('space_notes','空间笔记',':material/edit_note:'),('saved_searches','成果库',':material/bookmarks:'),('task_center','任务中心',':material/pending_actions:')]

#: 空间内各页在面包屑里的名字；同时用来判断哪些页需要「返回空间首页」。
SUB_PAGES={'organization':'资料库管理','study':'智能学习','chat':'AI 对话','discovery':'知识发现','space_map':'知识图谱','space_notes':'空间笔记','space_index':'索引','saved_searches':'成果库'}
#: 二级/三级页：光有侧边栏不够，必须给一个就地返回入口。
#: organization 不在此列——它自带 breadcrumb + back_button(key='pkm_home')，
#: 由 pages/organization.py 自己渲染，避免同一个页面出现两个返回按钮。
BACK_NEEDED=('discovery','space_map','space_notes','space_index','study')
#: 空间内页上并列的功能入口（不含资料库管理，它是主入口单独渲染）。
SPACE_ENTRIES=tuple(x for x in NAV if x[0] in ('study','chat','discovery','space_map','space_notes'))


def _reset_space_state(cid):
    """切换工作空间时清掉与「上一个空间」绑定的界面状态。

    只清指针和草稿，不动任何库里的数据：对话、笔记、联系、原文件都保留。
    """
    for k in list(st.session_state):
        if k.startswith(('kd_','research_','pkm_','scope_mode_','scope_ids_','pack_','relations_','relation_','clue_','audit_','study_')) or k in ('chat_session_id','discovery_seed','related_origin'):
            st.session_state.pop(k,None)
    st.session_state.active_space=cid
    # 文件夹范围是空间私有状态（文件夹 id 只在本空间有意义），切空间后必须回到
    # 「全部资料」。这里留一个标记，让资料库页在**用户看得见的地方**说明这件事，
    # 而不是让用户对着「这里还没有资料」猜自己的资料是不是丢了。
    st.session_state['space_scope_reset']=True
    for key in ('import_target_seed','space_import_course','space_import_destination','space_import_folder','space_created'):
        st.session_state.pop(key,None)


def new_discovery():
    for key in list(st.session_state):
        if key.startswith('kd_') or key in ('discovery_seed','relations_tab','relations_target','relations_edit_seed','relations_suggestion_handoff','relations_handoff'):
            st.session_state.pop(key,None)


def enter(cid,page='kb'):
    if page=='discovery':new_discovery()
    if st.session_state.get('active_space')!=cid:_reset_space_state(cid)
    st.session_state.pkm_course=cid;st.session_state.kb_course_id=cid
    st.session_state.page=page


def switch_space(cid):
    """全局切换：只换上下文，不换页面。

    ``cid=None`` 表示「全部空间」——此时 AI 仍默认当前空间语义，
    跨空间检索要用户在页面里明确选择，不会自动放大范围。
    """
    if st.session_state.get('active_space')==cid:return
    _reset_space_state(cid)
    if cid is None and st.session_state.get('page') in ('space_map','space_notes','space_index','space_import','study'):
        # 这些页面必须有具体空间；切到「全部空间」时退回空间列表，而不是停在半空状态。
        st.session_state.page='kb'


def space_switcher(db):
    """侧边栏的全局工作空间切换：当前空间 / 其他空间 / 全部空间。

    以 ``active_space`` 为唯一真相：控件在创建**之前**对齐到它，
    用户改动走 ``on_change`` 回调。这样「从卡片进入空间」和「在侧边栏切换」
    不会互相覆盖，也不会来回跳。
    """
    courses=CourseRepository(db).list_all()
    # 用 0 代表「全部空间」而不是 None：Streamlit 的 selectbox 会把 None 当成
    # 「未选择」并显示 Choose an option，等于把默认值藏起来。空间 ID 从 1 起，0 安全。
    options=[0,*[c.id for c in courses]]
    labels={0:'全部空间'};labels.update({c.id:c.name for c in courses})
    current=st.session_state.get('active_space')
    if current not in options:current=0
    # 必须在 selectbox 创建之前写入，否则 Streamlit 会拒绝修改控件状态。
    # 因此这里不传 index：值统一由 session_state 决定，避免「默认值 + 状态值」双重来源。
    if st.session_state.get('global_space','__unset__')!=current:
        st.session_state['global_space']=current
    st.selectbox('工作空间',options,format_func=labels.get,
        key='global_space',on_change=lambda:switch_space(st.session_state.get('global_space') or None),
        help='这里决定资料列表、AI 对话、知识发现、图谱和笔记看到哪个空间。选「全部空间」用于跨空间查看；AI 跨空间检索仍需在页面里单独选择。')


def create_form(db,key,target='kb'):
    with st.form(key):
        name=st.text_input('空间名称',max_chars=100)
        description=st.text_area('空间描述',max_chars=2000)
        if st.form_submit_button('创建空间'):
            if not name.strip():
                st.warning('请填写空间名称后再创建。')
                return
            try:
                cid=CourseRepository(db).create(name,description)
                enter(cid,target);st.session_state.space_created=cid;st.rerun()
            except ValueError as exc:st.error(str(exc))


def stats(db,cid):
    count=db.scalar('SELECT count(*) FROM documents WHERE course_id=?',(cid,))
    notes=0;relations=0
    if db.scalar("SELECT count(*) FROM sqlite_master WHERE name='research_note_catalog'"):
        notes=db.scalar("SELECT count(*) FROM research_note_catalog c JOIN research_note_versions v ON v.note_id=c.note_id WHERE c.course_id=? AND v.revision=(SELECT MAX(x.revision) FROM research_note_versions x WHERE x.note_id=c.note_id) AND COALESCE(json_extract(v.payload_json,'$.deleted'),0)=0",(cid,))
    if db.scalar("SELECT count(*) FROM sqlite_master WHERE name='knowledge_relation_versions'"):
        relations=db.scalar("SELECT count(*) FROM knowledge_relation_versions v WHERE revision=(SELECT MAX(x.revision) FROM knowledge_relation_versions x WHERE x.relation_id=v.relation_id) AND json_extract(payload_json,'$.status')='active' AND json_extract(payload_json,'$.sides[0].document.course_id')=? AND json_extract(payload_json,'$.sides[1].document.course_id')=?",(cid,cid))
    return count,notes,relations


def index_ready(db):
    """本机是否具备建立索引的条件（只判断配置，不发起任何请求）。"""
    from luojia.model_configs import EmbeddingConfigRepository
    config=EmbeddingConfigRepository(db).get_active()
    if config is None:return False,'还没有配置检索模型，导入后需要先到设置里配置。'
    if config.engine in ('openai','remote') and not config.base_url:return False,'远程检索模型缺少地址。'
    return True,''


def import_index_plan(*,auto_index,new_count,ready,remote):
    """导入后该走哪条索引路径：``local`` / ``remote_consent`` / ``none``。

    单独抽出来是为了能测：**远程模型永远不能因为「导入时勾了自动索引」就直接发**。
    """
    if not auto_index or not new_count or not ready:return 'none'
    return 'remote_consent' if remote else 'local'


def index_imported(db,identifiers,bar=None):
    """导入后立即建立索引。

    只跑本机这一条路；远程 Embedding 一律交给原有的授权页（``embedding_consent``），
    这里绝不因为「导入时勾了自动索引」就把资料发到云端。
    """
    from luojia.indexing import IndexingPipeline
    pipeline=IndexingPipeline(db);done=[];failed=[];total=max(len(identifiers),1)
    for i,did in enumerate(identifiers,start=1):
        try:
            result=pipeline.index_document(did)
            done.append(dict(document_id=did,chunks=int(result.chunk_count)))
        except Exception as exc:  # noqa: BLE001 - 单份失败不中断整批
            failed.append(dict(document_id=did,reason=str(exc)))
        if bar is not None:bar.progress(i/total,text=f'已处理 {i}/{total} 份')
    return done,failed


def open_import(cid,folder_id=None,*,new_folder=False):
    origin=st.session_state.get('page')
    enter(cid,'space_import')
    # 记住从哪儿进来的，返回时回到原页而不是永远回空间首页。
    st.session_state.space_import_origin=origin if origin not in (None,'space_import') else 'kb'
    st.session_state.pop('space_created',None)
    st.session_state.import_target_seed=dict(course_id=cid,folder_id=folder_id,mode='new' if new_folder else 'folder' if folder_id else 'root')


def welcome(db,cid):
    if not cid or st.session_state.get('space_created')!=cid:return False
    st.success('资料空间已创建，接下来可以：')
    if st.button('创建文件夹并导入资料',key='welcome_folder'):
        open_import(cid,new_folder=True);st.rerun()
    if st.button('直接导入到资料空间根目录',key='welcome_root'):
        open_import(cid);st.rerun()
    if st.button('暂时不导入，直接进入空间',key='welcome_skip'):
        st.session_state.pop('space_created',None);st.session_state.page='kb';st.rerun()
    return True


def _leave_space():
    """从空间内页回到资料空间首页：清掉当前空间指针。

    与侧边栏 `_goto('kb')` 保持同一套清理，避免两条路径状态不一致。
    """
    st.session_state.pop('active_space',None)
    st.session_state.pop('kb_course_id',None)
    st.session_state.page='kb'


def render_space(db,repo,course):
    """空间内页：进入某个空间之后看到的页面。

    资料库管理的主入口在这里，不在资料空间首页——资料库是空间的下属资源，
    入口跟着资源走。
    """
    breadcrumb('资料空间',course.name)
    if st.button('← 返回资料空间',key='space_back_home'):
        _leave_space();st.rerun()
    page_header(course.name,'在这个空间里管理资料、对话、联系和笔记。')
    if welcome(db,course.id):return
    st.write(course.description or '为这个空间添加描述，记录学习或研究目标。')
    numbers=stats(db,course.id)
    for col,label,value in zip(st.columns(3),['资料','笔记','已确认联系'],numbers):col.metric(label,value)
    with st.container(horizontal=True):
        if st.button('导入资料',key='space_open_import',icon=':material/upload:',type='primary'):
            open_import(course.id);st.rerun()
        if st.button('资料库管理',key='space_open_organization',icon=':material/folder_open:'):
            enter(course.id,'organization');st.rerun()
        if st.button('问答索引',key='space_open_index',icon=':material/manage_search:'):
            enter(course.id,'space_index');st.rerun()
    st.markdown('#### 继续学习')
    for col,(key,label,icon) in zip(st.columns(len(SPACE_ENTRIES)),SPACE_ENTRIES):
        if col.button(label,key='space_open_'+key,icon=icon,width='stretch'):enter(course.id,key);st.rerun()
    settings=st.container(horizontal=True)
    with settings.popover('编辑空间',icon=':material/edit:'):
        with st.form('space_edit'):
            name=st.text_input('名称',value=course.name)
            description=st.text_area('描述',value=course.description)
            if st.form_submit_button('保存修改'):repo.update(course.id,name=name,description=description);st.rerun()
    with settings.popover('删除这个资料空间',icon=':material/delete_outline:'):
        # 删除入口放在空间内页：「资料空间」首页只有「选择空间」，用户找不到删除，
        # 会以为这个功能没做。确认方式与资料库管理里的删除一致（输入名称）。
        count=stats(db,course.id)[0]
        st.warning(f'会删除「{course.name}」及其 {count} 份资料、全部片段与向量索引，且不能撤销。')
        confirm=st.text_input('输入空间名称以确认',key='space_del_confirm_'+str(course.id),placeholder=course.name)
        if st.button('永久删除这个空间',key='space_del_'+str(course.id),disabled=confirm.strip()!=course.name):
            from luojia.document_lifecycle import LifecycleError
            from luojia.indexing import IndexingPipeline
            try:IndexingPipeline(db).delete_course(course.id)
            except LifecycleError as exc:st.info(str(exc))
            else:
                st.session_state['space_deleted']=course.name
                _leave_space();st.rerun()


def render(db):
    """资料空间：一个 page 两种状态，靠 active_space 区分。"""
    repo=CourseRepository(db);cid=st.session_state.get('active_space');course=repo.get(cid) if cid else None
    if course:
        render_space(db,repo,course);return
    page_header('资料空间','创建资料空间，导入资料，在同一处积累对话、笔记和成果。')
    if deleted:=st.session_state.pop('space_deleted',None):st.success(f'已删除资料空间「{deleted}」。')
    courses=repo.list_all()
    if courses:
        with st.popover('新建资料空间',icon=':material/add:'):create_form(db,'space_create')
    else:
        st.subheader('新建资料空间')
        create_form(db,'space_create')
    if not courses:
        st.info('还没有资料空间。先创建一个，再把资料导入进去；同一个空间里的资料、对话、联系和笔记会放在一起。')
        return
    st.subheader('我的资料空间')
    width=min(len(courses),3)
    for index,course in enumerate(courses):
        if index%width==0:columns=st.columns(width)
        with columns[index%width].container(key='space_card_'+str(course.id)):
            st.subheader(course.name,anchor=False)
            if course.description:st.text(course.description[:100])
            count,notes,relations=stats(db,course.id);st.caption(f'{count} 份资料 · {notes} 篇笔记 · {relations} 条已确认联系')
            # 每张卡片只有一个主动作：先选空间，进去之后再看功能入口。
            if st.button('选择空间',key=f'space_select_{course.id}',icon=':material/arrow_forward:',width='stretch'):
                enter(course.id,'kb');st.rerun()


def require_current(db,*,allow_all=False,chrome=True):
    """空间守卫：取当前空间，必要时渲染面包屑与返回入口。

    ``chrome=False`` 让调用方自己渲染导航（例如资料库管理页自带 breadcrumb + 返回），
    避免同一页出现两份。
    """
    cid=st.session_state.get('active_space');course=CourseRepository(db).get(cid) if cid else None
    if course:
        page=st.session_state.get('page')
        if chrome:
            breadcrumb('资料空间',course.name,SUB_PAGES.get(page,''))
            if page in BACK_NEEDED:
                # 二级/三级页必须能就地回到空间首页，不能只靠侧边栏。
                if back_button('← 返回资料空间','kb',key='space_back_'+str(page)):return None
        return cid
    if allow_all:
        # 「全部空间」是合法上下文：资料库/对话/发现都能跨空间工作，
        # 只是不再有单一 course 过滤，跨空间检索由页面内的选择器显式决定。
        if chrome:breadcrumb('全部资料空间',SUB_PAGES.get(st.session_state.get('page'),''))
        return None
    st.info('这个页面需要先选定一个资料空间。')
    if st.button('选择资料空间',key='space_choose'):st.session_state.page='kb';st.rerun()
    return None


def render_import(db):
    from luojia.space_import import SpaceImport
    from luojia.local_import import LocalImport
    from luojia.saved_searches import canonical,digest
    page_header('导入资料','核对目标位置，选择文件，确认后立即保存在资料库。')
    seed=st.session_state.pop('import_target_seed',None)
    if seed:
        st.session_state.space_import_course=seed['course_id']
        st.session_state.space_import_destination=seed['mode']
        st.session_state.space_import_folder=seed['folder_id']
    origin=st.session_state.get('space_import_origin','kb')
    repo=CourseRepository(db);courses={c.id:c.name for c in repo.list_all()}
    breadcrumb('资料空间',courses.get(st.session_state.get('space_import_course') or st.session_state.get('active_space'),'（未选择）'),'导入资料')
    mode=st.radio('选择资料方式',['文件','文件夹'],horizontal=True,key='space_upload_kind')
    round_no=st.session_state.get('space_upload_round',0)
    limit=LocalImport.MAX_BYTES//(1024*1024)
    batch=LocalImport.MAX_BATCH_BYTES//(1024*1024)
    files=st.file_uploader('选择或拖入文件' if mode=='文件' else '选择或拖入整个文件夹',
        accept_multiple_files=True if mode=='文件' else 'directory',max_upload_size=limit,
        key='space_upload_'+mode+'_'+str(round_no))
    st.caption(f'单个文件最多 {limit} MB，每批合计最多 {batch} MB，最多 500 个文件。')
    if files:
        # 未保存修改保护：已选文件还没入库，返回等于放弃。
        if st.session_state.get('space_import_leave'):
            st.warning(f'已经选择了 {len(files)} 个文件，返回会放弃这些选择（资料尚未保存）。')
            leave,stay=st.columns(2)
            if leave.button('放弃选择并返回',key='space_import_leave_yes'):
                st.session_state.pop('space_import_leave',None)
                st.session_state.space_upload_round=round_no+1
                st.session_state.page=origin;st.rerun()
            if stay.button('继续导入',key='space_import_leave_no'):
                st.session_state.pop('space_import_leave',None);st.rerun()
        elif st.button('← 返回',key='space_import_back'):
            st.session_state.space_import_leave=True;st.rerun()
    elif st.button('← 返回',key='space_import_back'):
        st.session_state.pop('space_import_leave',None)
        st.session_state.page=origin;st.rerun()
    with st.popover('新建资料空间',icon=':material/add:'):create_form(db,'import_create_space','space_import')
    if not courses:st.info('先在上方创建空间，已选文件会保留。');return
    if welcome(db,st.session_state.get('active_space')):return
    default=st.session_state.get('active_space')
    if st.session_state.get('space_import_course') not in courses:
        st.session_state.space_import_course=default if default in courses else next(iter(courses))
    def change_space():
        st.session_state.space_import_folder=None
        st.session_state.space_import_destination='root'
    cid=st.selectbox('目标资料空间',list(courses),format_func=courses.get,key='space_import_course',on_change=change_space)
    folders=SpaceFolders(db);choices={'root':'直接放入空间根目录'}
    if folders.available():choices.update(folder='放入已有文件夹',new='新建文件夹并放入资料',hierarchy='保留原始文件夹层级')
    else:
        st.info('尚未启用文件夹功能。你可以直接导入到当前空间。')
        if st.session_state.get('space_import_destination') in ('new','folder','hierarchy'):
            st.warning('请先完成目录功能激活，或明确选择根目录导入。')
            if st.button('改为导入空间根目录',key='import_use_root'):
                st.session_state.space_import_destination='root';st.rerun()
            return
    if st.session_state.get('space_import_destination') not in choices:st.session_state.space_import_destination='root'
    organization=st.radio('放在哪里',list(choices),format_func=choices.get,key='space_import_destination')
    options={f['id']:f['path'] for f in folders.folders(cid)}
    fid=None
    if message:=st.session_state.pop('import_folder_notice',None):st.success(message)
    if organization=='new':
        with st.form('import_quick_folder'):
            name=st.text_input('文件夹名称',max_chars=100)
            if st.form_submit_button('创建并设为导入目标'):
                try:
                    fid=folders.create(cid,name)
                    st.session_state.import_folder_notice='文件夹已创建；本次资料将导入这里。'
                    st.session_state.import_target_seed=dict(course_id=cid,folder_id=fid,mode='folder')
                    st.rerun()
                except ValueError as exc:st.error(str(exc))
        st.caption('先创建目标文件夹，再确认导入；不需要等待索引。')
        return
    if organization=='folder':
        if not options:st.info('还没有文件夹，请选择“新建文件夹并放入资料”。');return
        if st.session_state.get('space_import_folder') not in options:st.session_state.space_import_folder=None
        fid=st.selectbox('目标文件夹',[None,*options],format_func=lambda i:options.get(i,'请选择文件夹'),key='space_import_folder')
        if fid is None:return
    target=options.get(fid,'空间根目录') if organization!='hierarchy' else '按原始文件夹层级'
    st.info('本次导入到：'+courses[cid]+' / '+target)
    if not files:return
    try:
        pairs=[(f.name,f.getvalue()) for f in files];service=SpaceImport(db)
        plan=service.preview(cid,pairs,mode=organization,folder_id=fid)
        st.write(f"选择{plan['selected']}份 / 可导入{plan['expected']}份 · {plan['bytes']/1048576:.2f} MB")
        for item in plan['errors']:st.warning(str(item['path'])+'：'+item['reason'])
        consent=st.checkbox('确认以上位置并导入原文',key='import_confirm_'+digest(canonical(plan)))
        ready,reason=index_ready(db)
        auto_index=st.checkbox('导入后立即建立索引',value=True,key='import_auto_index_'+str(round_no),
            disabled=not ready,help='取消勾选＝仅导入原文，稍后可在资料库里单独建立索引。')
        st.caption(('导入后会在本机建立索引，期间可以继续看原文。' if ready and auto_index else
                    '仅导入原文，不建立索引。' if ready else reason)
                   +' 远程检索模型仍需单独授权，不会因为这里勾选就发送资料。')
        if st.button('确认导入',disabled=not consent or not plan['expected'],type='primary',key='space_confirm_import'):
            receipt=service.execute(plan,pairs,confirmed=True)
            new_ids=[item['document_id'] for item in receipt['items'] if not item['reused']]
            from luojia.embedding_workflow import remote_config
            plan_kind=import_index_plan(auto_index=bool(auto_index),new_count=len(new_ids),
                ready=ready,remote=remote_config(db) is not None)
            if plan_kind=='local':
                from luojia.pages.background import queue_indexes
                if queue_indexes(db,cid,new_ids):
                    st.session_state.space_import_index=dict(queued=len(new_ids))
                else:
                    bar=st.progress(0.0,text='正在建立索引…')
                    done,failed=index_imported(db,new_ids,bar)
                    st.session_state.space_import_index=dict(done=done,failed=failed)
            elif plan_kind=='remote_consent':
                # 远程 Embedding 必须走原有授权页，这里只登记待授权范围。
                st.session_state['emb_import_'+str(cid)]=new_ids
            elif not ready and new_ids:
                # §5.3：没有配置索引服务也要把话说清楚，且资料照常可读可管理，
                # 不能因为「没有索引进度」就把刚导入的资料藏起来。
                st.session_state.space_import_index_note=('资料已导入，尚未配置索引服务。'
                    '你可以先正常管理资料，配置后再建立索引。')
            enter(cid,'organization')
            st.session_state.space_import_receipt=receipt
            st.session_state.pkm_scope=fid if fid is not None else 0 if organization=='root' else -1
            st.session_state.pkm_query='';st.session_state.pkm_filter_tags=[];st.session_state.pkm_type=''
            st.session_state.space_upload_round=round_no+1
            st.rerun()
    except (ValueError,OSError) as exc:st.error('导入未完成：'+str(exc))
