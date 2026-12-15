"""我的知识库：用户自行创建知识库，按库上传，进入库内整理和阅读。

页面结构
--------
::

    知识库列表
      └── 点击某门课程 → 进入课程详情
             ├── 上传区（多文件、进度条）
             ├── 文件夹与文件列表
             └── 阅读；索引与删除收在“更多”中

状态展示原则
------------
* 「已索引」只在**真的写完向量**后出现，失败一定带中文原因。
* 处理中用 ``st.status`` 展开显示阶段与进度，不用"转圈假装成功"。
* 中间态（解析中/向量化中）如果来自上次异常退出，会在启动时被标记为失败，
  界面提示点击「重新索引」。
"""

from __future__ import annotations

import time
from pathlib import Path

import streamlit as st

from luojia.config import CHUNK_OVERLAP, CHUNK_SIZE, MAX_UPLOAD_MB, UPLOAD_EXTENSIONS, is_image
from luojia.db import get_db
from luojia.indexing import IndexingError, IndexingPipeline
from luojia.document_lifecycle import LifecycleError
from luojia.quality import ISSUE_LABELS as ISSUE_ADVICE
from luojia.repositories import (
    COURSE_COLORS,
    ChunkRepository,
    CourseRepository,
    DocumentRepository,
)
from luojia.ui.components import empty_state, human_size, page_header
from luojia.ui.course_icons import icon_markup, icon_picker

# 片段级问题标签（面板里展示单个片段时用短名）
ISSUE_ADVICE_LABEL = {code: item[1] for code, item in ISSUE_ADVICE.items()}
# 处理建议（``ISSUE_LABELS`` 的第三项）。原先这里直接把元组当字符串用，
# 面板一渲染就 "'tuple' object has no attribute 'replace'" 整页崩掉。
ISSUE_ADVICE_TEXT = {code: item[2] for code, item in ISSUE_ADVICE.items()}

_STATUS_BADGE = {
    "pending": ("已保存", "gray"),
    "parsing": ("解析中", "blue"),
    "embedding": ("向量化中", "blue"),
    "indexed": ("已索引", ""),
    "failed": ("索引未完成", "danger"),
}


def _flash(message: str, kind: str = "success") -> None:
    st.session_state.setdefault("_flash", []).append((kind, message))


def _render_flash() -> None:
    for kind, message in st.session_state.pop("_flash", []):
        getattr(st, kind)(message)


def _badge(status: str) -> str:
    label, kind = _STATUS_BADGE.get(status, (status, "gray"))
    cls = f"lj-badge {kind}".strip()
    return f'<span class="{cls}">{label}</span>'


def _fmt_time(value: str | None) -> str:
    if not value:
        return "—"
    return value[5:16] if len(value) >= 16 else value


def render(db=None) -> None:
    db = db if db is not None else get_db()
    course_repo = CourseRepository(db)

    selected = st.session_state.get("kb_course_id")
    if selected is not None:
        course = course_repo.get(int(selected))
        if course is None:
            st.session_state.pop("kb_course_id", None)
            st.rerun()
        _render_course_detail(db, course_repo, course)
        return

    _render_course_list(db,course_repo)


# ---------------------------------------------------------------- 列表页
def _render_course_list(db, course_repo: CourseRepository) -> None:
    doc_repo = DocumentRepository(db)
    page_header("我的知识库", "创建自己的知识库，上传、整理并阅读其中的资料。")
    _render_flash()
    with st.popover('更多工具'):
        if st.button('跨知识库查看文件夹',key='kb_all_files'):_show_course_files(None)

    courses = course_repo.list_all()
    total_docs, total_bytes = doc_repo.total_counts()

    top_l, top_r = st.columns([1, 2.6])
    with top_l:
        with st.popover("＋ 新建知识库", use_container_width=True):
            _create_form(course_repo)
    with top_r:
        st.caption(
            f"{len(courses)} 个知识库 · {total_docs} 份资料 · 占用 {human_size(total_bytes)}"
        )
        st.caption("支持 " + " / ".join(e.lstrip(".").upper() for e in UPLOAD_EXTENSIONS))

    if not courses:
        empty_state(
            "📚",
            "点击“新建知识库”创建一个知识库，再打开它上传资料。",
        )
        return

    for course in courses:
        st.markdown(
            f"""<div class="lj-course" style="align-items:center;">
                  <div class="ico">{icon_markup(course.icon, "md")}</div>
                  <div style="flex:1;min-width:0;">
                    <div class="nm">{_escape(course.name)}</div>
                    <div class="ds">{_escape(course.description or '暂无简介')}</div>
                  </div>
                  <div style="text-align:right;flex:0 0 auto;">
                    <div style="font-size:.74rem;color:var(--lj-muted);">
                      {course.document_count} 份资料
                    </div>
                  </div>
                </div>""",
            unsafe_allow_html=True,
        )

        act = st.columns([3,1],gap='small')
        with act[0]:
            if st.button("打开知识库", key=f"open_{course.id}", type="primary",
                         use_container_width=True):
                st.session_state.kb_course_id = course.id
                st.rerun()
        with act[1]:
            with st.popover('管理',use_container_width=True):
                with st.expander('编辑知识库'):_edit_form(course_repo,course)
                with st.expander('删除知识库'):_delete_form(course_repo,course)

        st.markdown("<div style='height:1.15rem'></div>", unsafe_allow_html=True)


# ---------------------------------------------------------------- 详情页
def _render_course_detail(db, course_repo: CourseRepository, course) -> None:
    doc_repo = DocumentRepository(db)
    chunk_repo = ChunkRepository(db)
    pipeline = _LazyPipeline(db)

    head_l, head_r = st.columns([3, 1])
    with head_l:
        st.markdown(
            f"""<div style="display:flex;align-items:center;gap:.7rem;margin-bottom:.2rem;">
                  <div class="ico">{icon_markup(course.icon, "lg")}</div>
                  <div>
                    <div style="font-size:1.32rem;font-weight:750;color:var(--lj-ink);">{_escape(course.name)}</div>
                    <div style="font-size:.78rem;color:var(--lj-muted);">
                      {_escape(course.description or '暂无简介')}
                    </div>
                  </div>
                </div>""",
            unsafe_allow_html=True,
        )
    with head_r:
        if st.session_state.get("page")!="space_index" and st.button("← 返回资料空间", use_container_width=True):
            st.session_state.pop("kb_course_id", None)
            st.rerun()

    if st.button('发现空间内的知识联系',key='kb_discovery_'+str(course.id)):
        from luojia.pages.knowledge_discovery import open_discovery
        open_discovery(st.session_state,course.id);st.rerun()
    _render_flash()
    st.markdown("<div style='height:.5rem'></div>", unsafe_allow_html=True)

    documents = doc_repo.list_by_course(course.id)
    indexed = [d for d in documents if d.status == "indexed"]
    total_size = sum(d.file_size for d in documents)
    st.caption(
        f"{len(documents)} 份资料 · 占用 {human_size(total_size)}"
    )
    if indexed:
        with st.expander('问答资料检查（可选）'):_render_quality_summary(indexed)

    folders,files=st.columns([1,3.4],gap='large')
    with folders:
        visible=_course_folder_documents(db,course.id,documents)
        if st.button('AI整理资料',key='kb_organize_course',disabled=not visible):_organize_course_documents(visible)
    with files:
        for job in st.session_state.get('background_jobs',{}).values():
            if job['kind']=='index' and job['cid']==course.id and job['future'].done() and job['future'].exception():
                if any(d.id==job['key'] and d.status!='indexed' for d in visible):
                    st.warning('上次索引未完成，原文件仍保留。可重新选择资料或到任务中心查看。')
                    break
        if st.session_state.get('page')=='space_index':
            batch_position=st.container()
            with st.container(horizontal=True):
                if st.button('导入资料',icon=':material/upload:',key='index_import'):
                    from luojia.pages.spaces import open_import
                    folder=st.session_state.get('kb_folder_'+str(course.id),-1)
                    open_import(course.id,folder if folder and folder>0 else None);st.rerun()
                if st.button('查看任务进度',icon=':material/pending_actions:',key='index_tasks'):
                    st.session_state.page='task_center';st.rerun()
        else:
            batch_position=None
            _render_uploader(db,course,pipeline)
        st.markdown('### 资料列表')
        st.caption('当前显示 '+str(len(visible))+' 份资料')
        st.caption('原文件与本机正文阅读独立保存；索引状态不代表原文件是否保存成功。')
        if visible:_render_document_table(pipeline,chunk_repo,course,visible)
        elif documents:st.info('这个文件夹暂时没有资料。')
        else:empty_state('📄','还没有上传资料。支持 PDF / PPTX / DOCX / TXT / Markdown。')
        if visible and (len(visible)>1 or batch_position is not None):
            with (batch_position or st).container(border=True):
                selected=st.multiselect('选择需要建立或重建索引的资料',[d.id for d in visible],placeholder='按文件名查找，可多选',default=[visible[0].id] if len(visible)==1 else [],format_func=lambda i:next(d.filename for d in visible if d.id==i),max_selections=50,key='kb_index_selection_'+str(course.id))
                ready,hint=_embedding_ready(db)
                if not ready:st.caption('需要时再到模型管理配置检索模型；不影响保存、阅读和整理。')
                if st.button('为所选资料建立索引',key='kb_batch_index_'+str(course.id),disabled=not selected or not ready):
                    from luojia.embedding_workflow import remote_config
                    if remote_config(db) is not None:st.session_state['emb_rebuild_'+str(course.id)]=list(selected)
                    else:_index_selected(pipeline,[d for d in visible if d.id in selected])
        rebuild=st.session_state.get('emb_rebuild_'+str(course.id))
        if rebuild:
            from luojia.pages.embedding_consent import render_index_request
            render_index_request(db,rebuild if isinstance(rebuild,list) else [rebuild],kind='rebuild',slot='kb_rebuild_'+str(course.id))
        from luojia.pages.embedding_consent import render_history
        render_history(db,key='kb_emb_history_'+str(course.id),course_id=course.id)
        if visible:
            from luojia.pages.related_assets import render as render_related
            render_related(db,[d.id for d in visible],context='course_'+str(course.id))

    if st.session_state.get('page')=='space_index':return
    with st.expander('知识库中的笔记'):
        from luojia.pages.research_notes import render_library
        selected=st.session_state.get('kb_folder_'+str(course.id),-1)
        render_library(db,course_id=course.id,folder_id=selected if selected>0 else None,unfiled=selected==0,include_descendants=True)


def _course_folder_documents(db,course_id,documents):
    from luojia.organization import OrganizationRepository
    org=OrganizationRepository(db);tree=org.folder_tree();parents={f['id']:f['parent_id'] for f in tree}
    assigned={r['document_id']:r['folder_id'] for r in db.query('SELECT o.document_id,o.folder_id FROM pkm_document_organization o JOIN documents d ON d.id=o.document_id WHERE d.course_id=?',(course_id,))}
    visible=set();counts={}
    for document in documents:
        folder=assigned.get(document.id)
        while folder is not None:
            visible.add(folder);counts[folder]=counts.get(folder,0)+1;folder=parents.get(folder)
    note_counts={}
    from luojia.research_notes import ResearchNotes
    if ResearchNotes(db).ready():
        for row in db.query("""SELECT c.folder_id,COUNT(*) amount FROM research_note_catalog c JOIN research_note_versions n ON n.note_id=c.note_id
            WHERE c.course_id=? AND n.revision=(SELECT MAX(x.revision) FROM research_note_versions x WHERE x.note_id=n.note_id)
            AND COALESCE(json_extract(n.payload_json,'$.deleted'),0)=0 GROUP BY c.folder_id""",(course_id,)):
            folder=row['folder_id']
            while folder is not None:
                visible.add(folder);note_counts[folder]=note_counts.get(folder,0)+row['amount'];folder=parents.get(folder)
    labels={f['id']:f['path']+' · '+str(counts.get(f['id'],0))+'份'+(' · '+str(note_counts[f['id']])+'条笔记' if note_counts.get(f['id']) else '') for f in tree if f['id'] in visible}
    key='kb_folder_'+str(course_id);options=[-1,0,*labels]
    saved=dict(st.session_state.get('kb_selected_folders',{}))
    chosen=st.session_state.get(key,saved.get(course_id,-1))
    st.session_state[key]=chosen if chosen in options else -1
    def remember():
        saved=dict(st.session_state.get('kb_selected_folders',{}))
        saved[course_id]=st.session_state[key];st.session_state.kb_selected_folders=saved
    st.radio('文件夹',options,key=key,on_change=remember,format_func=lambda i:'全部资料' if i==-1 else '未放入文件夹' if i==0 else labels[i])
    remember()
    selected=st.session_state[key]
    if selected==-1:return documents
    if selected==0:return [d for d in documents if assigned.get(d.id) is None]
    def includes(folder):
        while folder is not None:
            if folder==selected:return True
            folder=parents.get(folder)
        return False
    return [d for d in documents if includes(assigned.get(d.id))]


def _organize_course_documents(documents):
    ids=[d.id for d in documents]
    if len(ids)>200:st.info('当前资料较多，请先选择较小的文件夹，每次最多200份。');return
    if len(ids)==1:
        from luojia.workspace_navigation import show_ai_organization
        show_ai_organization(st.session_state,ids)
    else:st.session_state.batch_filing_handoff=ids;st.session_state.page='batch_filing'
    st.rerun()


def _render_quality_summary(indexed: list) -> None:
    """课程级质量控制提示条。

    只有存在有问题的资料时才出现。说清楚"这些资料会被用来回答，但可能
    拖低检索质量"——这比静默过滤更诚实：过滤掉之后用户会以为资料里没有
    这部分内容，其实是资料本身解析坏了。

    另有一种情况必须单独提示：**从未体检过**的资料。它们在质量诊断功能
    上线前入库，三列都是默认值，看起来"100 分可用"，其实一次都没检查。
    不说明的话，用户会把"没检查"当成"检查过且没问题"。
    """
    if not indexed:
        return

    unchecked = [d for d in indexed if not d.quality_checked]
    if unchecked:
        st.markdown(
            f"""<div class="lj-note" style="margin-top:.7rem;font-size:.8rem;
                        line-height:1.7;">
                  <b>{len(unchecked)} 份资料尚未做质量体检</b>：它们在质量诊断
                  功能上线前就入库了。资料可以正常检索，但如果里面是扫描页或
                  公式较多的 PDF，解析结果可能已经损坏而你并不会被告知。
                  点对应文件的「重索引」可以补做体检（会重新解析并向量化）。
                </div>""",
            unsafe_allow_html=True,
        )

    flawed = [d for d in indexed if d.quality_checked and d.quality_level != "good"]
    if not flawed:
        return

    poor = [d for d in flawed if d.quality_level == "poor"]
    names = "、".join(d.filename for d in flawed[:3])
    if len(flawed) > 3:
        names += f" 等 {len(flawed)} 份"

    tone = "danger" if poor else "warn"
    head = (
        f"{len(poor)} 份资料质量较差"
        if poor
        else f"{len(flawed)} 份资料存在解析瑕疵"
    )
    st.markdown(
        f"""<div class="lj-note {tone}" style="margin-top:.7rem;font-size:.8rem;
                    line-height:1.7;">
              <b>{head}</b>：{_escape(names)}。
              这些资料仍会参与检索，但其中的公式、表格可能已被解析成碎片，
              相关问题的回答质量会受影响。展开下方对应文件的「资料质量提示」
              可查看具体问题与建议。
            </div>""",
        unsafe_allow_html=True,
    )


def _render_uploader(db, course, pipeline: IndexingPipeline) -> None:
    st.markdown("### 上传资料")

    embed_ready, embed_hint = _embedding_ready(db)
    if not embed_ready:
        st.info('尚未配置检索模型，仍可上传、阅读和整理；需要知识库问答时再建立索引。')

    # 每次处理完成后自增，用新的 key 让 file_uploader 回到空状态。
    # 直接在处理函数里 pop 掉 widget key 会抛 StreamlitAPIException。
    round_key = f"upload_round_{course.id}"
    round_no = int(st.session_state.get(round_key, 0))

    uploaded = st.file_uploader(
        "拖拽或点击选择文件（可多选）",
        type=[ext.lstrip(".") for ext in UPLOAD_EXTENSIONS],
        accept_multiple_files=True,
        key=f"uploader_{course.id}_{round_no}",
        help=(
            f"单文件上限 {MAX_UPLOAD_MB} MB。"
            "扫描版 PDF 会自动对没有文字层的页面做图片识别（需本机装有 OCR 引擎），"
            "识别失败或本机没有引擎时会明确提示，不会静默跳过。"
        ),
    )

    st.caption(
        f"单个文件最多 {MAX_UPLOAD_MB} MB。文件保存在当前空间，可单独建立问答索引。"
    )

    pending=st.session_state.get('emb_upload_'+str(course.id))
    if pending:
        from luojia.pages.embedding_consent import render_index_request
        st.caption('这些文件已保存在本机。取消云端索引不会删除已保存文件。')
        render_index_request(db,pending,kind='upload',slot='kb_upload_'+str(course.id))

    if not uploaded:
        return

    build_index=st.checkbox('保存资料并建立索引',key='upload_index_'+str(course.id),disabled=not embed_ready)
    st.caption('不勾选：仅保存资料，供阅读和管理。勾选：保存后建立索引；远程模型仍须单独授权。')
    from luojia.embedding_workflow import remote_config
    if build_index and remote_config(db) is not None:
        st.caption('将先保存到本机，再预览本次云端发送范围和费用；明确授权并开始后才发送。')
    if st.button(f"开始处理 {len(uploaded)} 个文件", type="primary", key=f"go_{course.id}"):
        from luojia.embedding_workflow import remote_config
        remote=build_index and remote_config(db) is not None
        identifiers=_process_uploads(course,pipeline,uploaded,build_index=build_index and not remote)
        if remote and identifiers:st.session_state['emb_upload_'+str(course.id)]=identifiers
        st.session_state[round_key] = round_no + 1
        st.rerun()


def _process_uploads(course, pipeline: IndexingPipeline, uploaded,*,build_index=True) -> list[int]:
    """Save originals, prepare LocalText, then perform only explicitly chosen indexing.

    Phase 5.2 G1.3：建索引这一步可以交给后台任务（``luojia.ingest_dispatch``）。
    判定在该模块里做，这里只负责「交给它」和「拿回结果改文案」。
    保存文件、准备正文仍在本次请求内完成——那两步是用户点完就要看到的结果，
    而且很快；把保存也丢后台会让「上传成功了吗」变成不确定。
    """
    from luojia import ingest_dispatch

    progress = st.progress(0.0, text="准备中…")
    status_box = st.status("正在处理资料", expanded=True)

    total = len(uploaded)
    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []
    duplicated: list[str] = []
    quality_notes: list[tuple[str, object]] = []
    saved_without_index=[]
    reading_pending=[]
    new_document_ids=[]
    deferred: list[str]=[]
    fallback_notes: list[str]=[]
    worker_down=False
    embedding_ready=build_index and _embedding_ready(pipeline.db)[0]
    decision=ingest_dispatch.should_defer(pipeline.db) if embedding_ready else None

    # 图片资料只能靠 OCR 取字。没有引擎时**在保存之前**就说清楚：
    # 存进去再失败会留下一份永远搜不到的资料，用户还得自己删。
    image_engine = None
    try:
        from luojia.domains.km import ocr as ocr_module

        image_engine = ocr_module.availability()
    except Exception:  # noqa: BLE001 - 探测失败按「不可用」处理
        image_engine = None

    for i, file in enumerate(uploaded, start=1):
        name = file.name
        document_id=None
        status_box.write(f"**({i}/{total}) {name}**")

        if is_image(name) and not (image_engine and image_engine.available):
            reason = (
                "图片里的文字只能靠 OCR 取字，本机没有可用的识别引擎"
                f"（{getattr(image_engine, 'reason', '') or '未检测到 tesseract'}）。"
                "装好引擎后重新上传即可；也可以先把图片转成可搜索的 PDF。"
            )
            failed.append((name, reason))
            status_box.write("　↳ ❌ 未保存：本机没有可用的图片识别引擎")
            progress.progress(i / total, text=f"{name} · 需要 OCR")
            continue

        try:
            data = file.getvalue()
            document_id, is_dup = pipeline.save_upload(
                course_id=course.id, filename=name, data=data
            )
            if is_dup:
                duplicated.append(name)
                status_box.write("　↳ 相同文件已存在，跳过（避免重复索引）")
                progress.progress(i / total, text=f"{name} · 已存在")
                continue

            new_document_ids.append(document_id)

            # The saved original survives any independent reading/index error.
            from luojia.local_text import LocalText
            try:
                reader=LocalText(pipeline.db);reader.prepare(document_id)
                if reader.status(document_id)['state']!='ready':reading_pending.append(name)
            except Exception:reading_pending.append(name)
            if name in reading_pending:status_box.write('　↳ 原文件已保存，正文暂未准备好；可下载原文件或稍后重试正文处理。')

            if not embedding_ready:
                saved_without_index.append(name)
                status_box.write('　↳ 已保存，可阅读和整理；配置检索模型后可建立索引。')
                progress.progress(i/total,text=name+' · 已保存')
                continue

            if decision is not None and decision.defer:
                if worker_down:
                    # 本批前面已经确认后台进程起不来，后面的文件直接同步，
                    # 不再一个个白等就绪探测（每个最多 8s）。
                    status_box.write('　↳ 后台执行进程不可用，本次改为同步索引。')
                else:
                    outcome = ingest_dispatch.submit_ingest(
                        [document_id], course_id=course.id, course_name=getattr(course, "name", "")
                    )
                    if not outcome.failed:
                        deferred.append(name)
                        status_box.write('　↳ 已交给后台索引，可离开本页；进度见「任务中心」。')
                        progress.progress(i/total,text=name+' · 已排队')
                        continue
                    if outcome.worker_unavailable:
                        worker_down = True
                    # 提交失败不装死：本文件退回同步索引，并把原因留在结果里
                    reason = outcome.failed[0][1]
                    fallback_notes.append(f"{name}：{reason}")
                    status_box.write(f'　↳ 后台提交未成功（{reason}），改为本次同步索引。')

            def on_progress(stage: str, current: int, count: int, message: str) -> None:
                frac = (i - 1 + (current / max(count, 1))) / total
                progress.progress(
                    min(0.999, frac), text=f"{name} · {message}"
                )
                status_box.write(f"　↳ {message}")

            result = pipeline.index_document(document_id, on_progress=on_progress)
            _verify_document_index(pipeline, document_id)
            succeeded.append(f"{name}（{result.chunk_count} 块）")
            status_box.write(f"　↳ ✅ 完成：{result.chunk_count} 个片段")
            if result.ocr is not None and result.ocr.attempted:
                status_box.write(f"　↳ {result.ocr.summary()}")
                if result.ocr.failed_pages:
                    status_box.write(
                        "　↳ ⚠️ 有页面识别失败，这些页搜不到；详见资料质量体检"
                    )
            for warning in result.warnings:
                status_box.write(f"　↳ ⚠️ {warning}")
            # 质量问题在批次结束时汇总提示，避免刷屏
            if result.quality is not None and result.quality.level != "good":
                quality_notes.append((name, result.quality))
        except IndexingError as exc:
            reason=('原文件已保存，索引未完成：' if document_id in new_document_ids else '原文件未能保存：')+str(exc)
            failed.append((name, reason))
            status_box.write(f"　↳ ❌ {exc}")
        except Exception as exc:  # noqa: BLE001 - 兜底，避免整批中断
            failed.append((name, f"未预期错误：{exc}"))
            status_box.write(f"　↳ ❌ 未预期错误：{exc}")

    progress.progress(1.0, text="处理结束")

    if deferred:
        status_box.update(label=f"已提交 {len(deferred)} 个后台索引任务", state="complete")
        _flash(
            f"已把 {len(deferred)} 个文件交给后台建立索引："
            + "、".join(deferred)
            + "。可以离开本页，进度与失败原因见左侧「任务中心」。",
            "info",
        )
    if fallback_notes:
        _flash(
            "后台任务提交未成功，这些文件已改为本次同步索引：" + "；".join(fallback_notes),
            "warning",
        )
    if saved_without_index:
        status_box.update(label='已保存 '+str(len(saved_without_index))+' 个文件',state='complete')
        _flash('资料已保存，可直接阅读和整理；本次未建立索引。')
    if reading_pending:_flash('以下原文件已保存，但正文暂未准备好；可下载原文件或打开后重试：'+'、'.join(reading_pending),'warning')
    if succeeded:
        status_box.update(
            label=f"完成：{len(succeeded)} 个文件已索引", state="complete"
        )
        _flash(f"已索引 {len(succeeded)} 个文件：" + "、".join(succeeded))
    if duplicated:
        if not succeeded and not saved_without_index and not failed and not deferred:
            status_box.update(label='文件已存在，未重复保存',state='complete')
        _flash(f"跳过 {len(duplicated)} 个重复文件：" + "、".join(duplicated), "info")
    if quality_notes:
        detail = "；".join(
            f"「{name}」{quality.level_label}"
            f"（{quality.bad_chunks}/{quality.total_chunks} 个片段有问题）"
            for name, quality in quality_notes
        )
        _flash(
            f"{len(quality_notes)} 个文件已索引，但解析质量存在瑕疵：{detail}。"
            "在资料列表里可查看具体问题与处理建议。",
            "warning",
        )
    if failed:
        status_box.update(label=f"部分失败：{len(failed)} 个文件", state="error")
        _flash('以下资料未完成处理：'+'；'.join(name+'：'+reason for name,reason in failed),'warning')
        for name, reason in failed:
            st.error(f"**{name}** 处理失败：{reason}")
    return new_document_ids


def _document_index_state(pipeline, doc):
    """Read-only readiness; ordinary saved files never initialize vectors."""
    if doc.status in ('parsing', 'embedding'):
        return '索引进行中'
    if doc.status == 'failed':
        return '索引失败'
    if doc.status != 'indexed':
        return '等待建立索引'
    from luojia.model_configs import EmbeddingConfigRepository
    config = EmbeddingConfigRepository(pipeline.db).get_active()
    if config is None or config.model_id != doc.embedding_model:
        return '索引需检查'
    expected = {r['chunk_uid'] for r in pipeline.db.query('SELECT chunk_uid FROM chunks WHERE document_id=?', (doc.id,))}
    if not expected or len(expected) != doc.chunk_count:
        return '索引未完成'
    try:
        actual = set(pipeline.store.document_chunk_ids(doc.course_id, doc.id))
    except Exception:
        return '索引暂不可用'
    return '可以用于问答' if expected == actual else '索引未完成'


def _verify_document_index(pipeline, identifier):
    doc = DocumentRepository(pipeline.db).get(identifier)
    if doc is None or _document_index_state(pipeline, doc) != '可以用于问答':
        raise IndexingError('索引记录核对未通过，原文件已保留，尚不能用于问答。')


def _render_document_table(pipeline, chunk_repo, course, documents) -> None:
    from luojia.domains.km.status import describe_many

    columns=[4,1.1,1,1.4]
    header=st.columns(columns,gap='small')
    for col,label in zip(header,['文件名','状态','大小','操作']):
        with col:st.caption(label)
    # 状态统一由 domains.km.status 汇总：解析 / OCR / 索引 / 后台任务 / 质量。
    # 各写一处必然会漂移，出现「任务中心说完成、资料却搜不到」。
    statuses = {
        s.document_id: s
        for s in describe_many(
            pipeline.db, documents, index_state_of=lambda d: _document_index_state(pipeline, d)
        )
    }
    for doc in documents:
        state = statuses.get(doc.id)
        row=st.columns(columns,gap='small')
        with row[0]:st.markdown('<div class="lj-file-name">'+_escape(doc.filename)+'</div>',unsafe_allow_html=True)
        with row[1]:
            st.caption('已保存 · '+(state.summary if state else _document_index_state(pipeline, doc)))
            if state is not None and not state.retrievable and (state.blocking_reason or '') not in state.summary:
                # 说清「卡在哪一步」，避免用户以为只是慢
                st.markdown(
                    f'<div style="font-size:.7rem;color:var(--lj-error);line-height:1.5;">'
                    f"{_escape(state.blocking_reason or '暂不可问答')}</div>",
                    unsafe_allow_html=True,
                )
            elif state is not None and state.ocr_running:
                st.caption('正在识别图片文字')
            from luojia.local_text import LocalText
            if LocalText(pipeline.db).status(doc.id)['state'] == 'ready':
                st.caption('可阅读')
        with row[2]:st.caption(human_size(doc.file_size))
        with row[3]:
            if st.button('阅读原文',key='kb_read_'+str(doc.id),use_container_width=True):_show_course_files(course.id,document_id=doc.id)
            with st.popover('更多',use_container_width=True):
                st.caption('页数/张数：'+str(doc.page_count or '—')+' · 索引片段：'+str(doc.chunk_count or 0))
                st.markdown(_quality_badge(doc),unsafe_allow_html=True)
                if st.button('重建索引',key='re_'+str(doc.id)):_reindex(pipeline,doc)
                if st.button('删除文件',key='rm_'+str(doc.id)):_delete_document(pipeline,doc)

        if doc.status == "failed" and doc.error_message:
            st.markdown(
                f'<div class="lj-note warn" style="margin:-.2rem 0 .7rem;font-size:.78rem;">'
                f"失败原因：{_escape(doc.error_message)}</div>",
                unsafe_allow_html=True,
            )
        elif doc.status == "indexed":
            if doc.quality_checked and doc.quality_level != "good":
                _render_quality_panel(doc)
            with st.expander("查看片段预览", expanded=False):
                _render_chunk_preview(chunk_repo, doc)

        st.markdown(
            "<hr style='margin:.15rem 0 .55rem;border-color:var(--lj-line);'>",
            unsafe_allow_html=True,
        )


def _quality_badge(doc) -> str:
    """质量档徽章。好资料不打扰用户，只标有问题的。

    「未检查」必须与「检查了、没问题」区分开：4.2.3 之前入库的资料，
    质量三列都是默认值（100 / good），直接显示"可用"等于谎报。
    """
    if doc.status != "indexed":
        return '<span style="font-size:.72rem;color:var(--lj-muted);">—</span>'
    if not doc.quality_checked:
        return (
            '<span class="lj-badge gray" title="这份资料在质量诊断功能上线前入库，'
            '尚未体检">未检查</span>'
        )
    kind = {"good": "ok", "fair": "warn", "poor": "danger"}.get(doc.quality_level, "gray")
    label = doc.quality_label
    return f'<span class="lj-badge {kind}" title="质量分 {doc.quality_score}">{label}</span>'


def _quality_unchecked_count(indexed: list) -> int:
    return sum(1 for d in indexed if not d.quality_checked)


def _render_quality_panel(doc) -> None:
    """质量问题面板：说清哪里有问题、该怎么修。

    只有质量不是 good 的文档才展示——好文档不该被一行提示打扰。
    """
    quality = doc.quality()
    if quality is None:
        return

    colors = {"warn": "var(--lj-warning)", "error": "var(--lj-error)", "info": "var(--lj-muted)"}
    rows: list[str] = []
    for code in quality.issues:
        sev = quality.severity_of(code)
        color = colors.get(sev, "var(--lj-muted)")
        rows.append(
            f'<div style="display:flex;gap:.5rem;align-items:flex-start;margin-bottom:.35rem;">'
            f'<span style="color:{color};font-size:.8rem;flex:0 0 auto;">●</span>'
            f'<div style="font-size:.8rem;color:var(--lj-muted);line-height:1.6;">'
            f'<b style="color:{color};">{_escape(quality.label_of(code))}</b>'
            f" — {_escape(ISSUE_ADVICE_TEXT.get(code, ''))}</div></div>"
        )

    st.markdown(
        f"""<div class="lj-note warn" style="margin:-.1rem 0 .6rem;">
              <div style="font-size:.78rem;color:var(--lj-ink);margin-bottom:.45rem;">
                <b>资料质量提示</b> · 质量分 {doc.quality_score}/100
                · {_escape(quality.level_label)}
              </div>
              {''.join(rows)}
              <div style="font-size:.74rem;color:var(--lj-muted);margin-top:.4rem;
                          line-height:1.6;">{_escape(' '.join(quality.notes))}</div>
            </div>""",
        unsafe_allow_html=True,
    )

    bad = [c for c in quality.chunk_reports if c.flags and "too_short" not in c.flags]
    if bad:
        with st.expander(f"查看有问题的 {len(bad)} 个片段", expanded=False):
            for report in bad[:5]:
                tags = "、".join(
                    ISSUE_ADVICE_LABEL.get(f, f) for f in report.flags if f != "too_short"
                )
                st.markdown(
                    f"""<div class="lj-card" style="padding:.6rem .8rem;margin-bottom:.45rem;">
                          <div style="font-size:.7rem;color:var(--lj-warning);margin-bottom:.3rem;">
                            #{report.chunk_index + 1} · {_escape(report.locator or '—')}
                            · {_escape(tags)}
                          </div>
                          <div style="font-size:.78rem;color:var(--lj-muted);line-height:1.6;
                                      white-space:pre-wrap;">{_escape(report.excerpt)}</div>
                        </div>""",
                    unsafe_allow_html=True,
                )
            if len(bad) > 5:
                st.caption(f"仅展示前 5 个，共 {len(bad)} 个")


def _render_chunk_preview(chunk_repo: ChunkRepository, doc) -> None:
    chunks = chunk_repo.list_by_document(doc.id)
    if not chunks:
        st.caption("没有片段记录")
        return
    st.caption(f"共 {len(chunks)} 个片段，展示前 3 个")
    for chunk in chunks[:3]:
        st.markdown(
            f"""<div class="lj-card" style="padding:.7rem .85rem;margin-bottom:.5rem;">
                  <div style="font-size:.7rem;color:var(--lj-ink);margin-bottom:.3rem;">
                    #{chunk.chunk_index + 1} · {chunk.locator or doc.filename}
                    {('· ' + chunk.section) if chunk.section else ''}
                  </div>
                  <div style="font-size:.8rem;color:var(--lj-muted);line-height:1.65;
                              white-space:pre-wrap;">{_escape(chunk.content[:400])}</div>
                </div>""",
            unsafe_allow_html=True,
        )


def _escape(text: str) -> str:
    import html

    return html.escape(text)


def _reindex(pipeline: IndexingPipeline, doc) -> None:
    from luojia.embedding_workflow import remote_config
    if remote_config(pipeline.db) is not None:
        st.session_state['emb_rebuild_'+str(doc.course_id)]=doc.id
        return
    from luojia.pages.background import queue_indexes
    if queue_indexes(pipeline.db,doc.course_id,[doc.id]):
        _flash('已安排后台索引，可在任务中心查看进度。');st.rerun()
    progress = st.progress(0.0, text=f"重新索引 {doc.filename}…")

    def on_progress(stage: str, current: int, total: int, message: str) -> None:
        progress.progress(min(0.999, current / max(total, 1)), text=message)

    try:
        result = pipeline.index_document(doc.id, on_progress=on_progress)
        _verify_document_index(pipeline, doc.id)
    except IndexingError as exc:
        progress.empty()
        st.error(f"重新索引失败：{exc}")
        return
    progress.progress(1.0, text="完成")
    _flash(f"「{doc.filename}」重新索引完成：{result.chunk_count} 个片段")
    time.sleep(0.2)
    st.rerun()


def _delete_document(pipeline: IndexingPipeline, doc) -> None:
    try: pipeline.delete_document(doc.id)
    except LifecycleError as exc:
        st.warning(str(exc));return
    _flash(f"已删除「{doc.filename}」及其向量索引", "warning")
    st.rerun()


def _embedding_ready(db) -> tuple[bool, str]:
    from luojia.model_configs import EmbeddingConfigRepository

    config = EmbeddingConfigRepository(db).get_active()
    if config is None:
        return False, "尚未配置 Embedding 模型。"
    if config.engine in ("openai", "remote") and not config.base_url:
        return False, "远程 Embedding 配置缺少 Base URL。"
    return True, ""


# ---------------------------------------------------------------- 表单
def _create_form(repo: CourseRepository) -> None:
    st.markdown("##### 新建知识库")
    with st.form("create_course", clear_on_submit=True):
        name = st.text_input("课程名称 *", placeholder="例如：数据结构、Python 程序设计")
        desc = st.text_area("课程简介", placeholder="一句话说明这门课的内容（可选）", height=72)
        icon = icon_picker("create")
        color = st.selectbox("主色", COURSE_COLORS, index=0)
        if st.form_submit_button("创建", type="primary", use_container_width=True):
            try:
                repo.create(name, desc, icon, color)
            except ValueError as exc:
                st.error(str(exc))
            else:
                _flash(f"知识库「{name.strip()}」创建成功")
                st.rerun()


def _edit_form(repo: CourseRepository, course) -> None:
    st.markdown("##### 编辑知识库")
    with st.form(f"edit_course_{course.id}"):
        name = st.text_input("课程名称", value=course.name)
        desc = st.text_area("课程简介", value=course.description, height=72)
        icon = icon_picker(f"edit_{course.id}", course.icon)
        color_options = list(COURSE_COLORS)
        if course.color not in color_options:
            color_options.append(course.color)
        color = st.selectbox("主色", color_options, index=color_options.index(course.color))
        if st.form_submit_button("保存修改", type="primary", use_container_width=True):
            try:
                repo.update(course.id, name=name, description=desc, icon=icon, color=color)
            except ValueError as exc:
                st.error(str(exc))
            else:
                _flash("已保存")
                st.rerun()


def _delete_form(repo: CourseRepository, course) -> None:
    st.markdown("##### 删除知识库")
    st.markdown(
        f'<div class="lj-note warn">将删除「<b>{_escape(course.name)}</b>」及其 '
        f"{course.document_count} 份资料、{course.chunk_count} 条片段与对应向量索引，"
        f"该操作不可撤销。</div>",
        unsafe_allow_html=True,
    )
    confirm = st.text_input(
        "输入课程名称以确认", key=f"del_confirm_{course.id}", placeholder=course.name
    )
    disabled = confirm.strip() != course.name
    if st.button(
        "永久删除",
        key=f"del_{course.id}",
        type="primary",
        disabled=disabled,
        use_container_width=True,
    ):
        try: IndexingPipeline(repo.db).delete_course(course.id)
        except LifecycleError as exc:
            st.warning(str(exc));return
        _flash(f"已删除知识库「{course.name}」", "warning")
        st.rerun()


class _LazyPipeline:
    def __init__(self,db):self.db=db;self._value=None
    def save_upload(self,*,course_id,filename,data,on_progress=None):
        from luojia.local_import import LocalImport
        try:result=LocalImport(self.db).save(filename,data,course_id=course_id,max_bytes=MAX_UPLOAD_MB*1024*1024)
        except (ValueError,OSError) as exc:raise IndexingError(str(exc)) from exc
        if on_progress:on_progress('saved',1,1,'已保存 '+filename)
        return result
    def __getattr__(self,name):
        if self._value is None:self._value=IndexingPipeline(self.db)
        return getattr(self._value,name)


def _index_selected(pipeline,documents):
    from luojia.pages.background import queue_indexes
    if documents and queue_indexes(pipeline.db,documents[0].course_id,[d.id for d in documents]):
        _flash('已安排后台索引，可在任务中心查看进度。');st.rerun()
    bar=st.progress(0.0,text='准备建立所选资料的索引…');failed=[]
    for n,doc in enumerate(documents,1):
        try:
            pipeline.index_document(doc.id)
            _verify_document_index(pipeline, doc.id)
        except IndexingError:failed.append(doc.filename)
        bar.progress(n/len(documents),text='已处理 '+str(n)+' / '+str(len(documents))+' 份')
    if failed:_flash('以下资料索引未完成，原文件仍保留：'+'、'.join(failed),'warning')
    else:_flash('所选资料索引已完成。')
    st.rerun()  # Refresh the document badges together with the completion message.


def _show_course_files(course_id,*,document_id=None):
    from luojia.workspace_navigation import _remember_library
    values=dict(pkm_query='',pkm_scope=-1,pkm_filter_tags=[],pkm_type='',pkm_course=course_id or 0,pkm_descendants=True,pkm_page=1)
    for key,value in values.items():st.session_state[key]=value
    for key in ('pkm_view','pkm_preview','pkm_import_open'):st.session_state.pop(key,None)
    _remember_library(st.session_state)
    if document_id is not None:
        from luojia.workspace_navigation import show_original
        show_original(st.session_state,document_id)
    else:st.session_state.page='organization'
    st.rerun()
