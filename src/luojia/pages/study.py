"""智能学习工作台（Stage 5）：从资料出发，经过综合分析，形成知识结构与可复用成果。

页面用「步骤状态机」而不是七个独立路由：``app.py`` 的路由链已经足够长，
再为每个阶段加一个 page_key，只会制造更多死分支（见 RC7_FIX4 §八 统计）。
"""
from __future__ import annotations

import sqlite3
import json
from html import escape
from uuid import uuid4

import streamlit as st

from luojia.domains.learning.study_practice import _practice_questions, StudyPractice, choices
from luojia.domains.learning.sources import LearningError
from luojia.db import get_db
from luojia.library_search import LibrarySearch
from luojia.repositories import CourseRepository
from luojia.research_notes import ResearchNotes
from luojia.study_analysis import MAX_DOCUMENTS, StudyAnalysis
from luojia.ui.components import page_header

RELATIONS = {'prerequisite':'前置知识','complement':'相互补充','contrast':'对比',
             'causal':'因果','related':'相关'}
STATES = {'authorized': '已授权，等待发送', 'dispatched': '已派发，等待结果',
          'completed': '已完成', 'failed': '发送前失败', 'unknown': '结果待确认', 'cancelled': '已取消'}
ARTIFACT_TYPES = {'report': '综合学习报告', 'outline': '知识体系大纲',
                  'mindmap': '思维导图', 'notes': '核心知识笔记', 'excerpt': '原文复习提纲'}


def render(db=None) -> None:
    db = db if db is not None else get_db()
    from luojia.pages import study_home as home
    from luojia.pages.spaces import require_current
    cid = require_current(db,chrome=False)
    if cid is None:
        page_header('智能学习', '先选择一个资料空间，再开始学习分析。')
        return
    course = CourseRepository(db).get(cid)
    service = StudyAnalysis(db)
    if not service.available():
        page_header('智能学习', '整理知识点、按主题出卷和复习错题。')
        _enable_card(service)
        return
    notice = st.session_state.pop('study_notice', None)
    if notice:
        st.info(notice)
    step = int(st.session_state.get('study_step', 1))
    from luojia.pages.exam import workspace
    if workspace(service, cid, _space_documents):
        return
    if st.session_state.get('study_ticket'):
        from luojia.pages.study_jobs import follow
        home.back('study_ticket_back')
        follow(service,cid,st.session_state.study_ticket)
        return
    if st.session_state.get('study_history_space') == cid:
        home.back('study_history_close')
        _saved_browser(service,cid)
        return
    project = _current_project(service, cid)
    view = st.session_state.get('study_home_view','home')
    if step == 1 and view=='home':
        home.dashboard(service,cid,course.name)
        return
    home.back()
    if step == 1:
        if view=='new':
            _step_topic(service,cid)
        elif view=='projects':
            home.projects(service,cid)
        elif view=='tutor':
            from luojia.pages.tutor import render as tutor_page
            tutor_page(service,cid,_space_documents)
        elif view=='review':
            home.review(service,cid)
        else:
            home.reset()
            st.rerun()
        return
    if project:
        home.project_nav(step,project,_completed_id(service,project['project_id']))
    if step == 2 and project:
        _step_documents(service, cid, project)
    elif step == 3 and project:
        _step_preview(service, project)
    elif step == 4 and project:
        _step_run(service, project)
    elif step == 5 and project:
        _step_outline(service, project)
    elif step == 6 and project:
        _step_mindmap(service, project)
    elif step == 7 and project:
        _step_artifact(service, project)
    else:
        st.session_state['study_step'] = 1
        st.rerun()


def _enable_card(service: StudyAnalysis) -> None:
    st.info('首次启用会先备份数据库，然后创建学习分析所需的记录表。不改动任何资料、文件夹或索引。')
    with st.container(border=True):
        st.markdown('**会新增什么**')
        st.caption('两张新表：学习项目、学习分析记录。原有资料、文件夹、笔记、索引、AI 账本都不受影响。')
        st.markdown('**为什么需要单独确认**')
        st.caption('这是新增功能，不是启动必需。未确认前不会建表，也不会修改数据库结构。')
        consent = st.checkbox('我已了解，确认启用智能学习分析', key='study_enable_consent')
        if st.button('启用智能学习分析', key='study_enable', type='primary', disabled=not consent):
            try:
                path = service.enable(confirmed=True)
            except Exception as exc:  # noqa: BLE001 - 失败原因要原样透出
                st.error('启用未完成，原有数据没有改动。' + str(exc))
            else:
                st.success('已启用。' + (f'启用前备份：{path}' if path else ''))
                st.rerun()


def _current_project(service: StudyAnalysis, cid: int):
    project_id = st.session_state.get('study_project_id')
    if not project_id:
        return None
    try:
        project = service.project(project_id)
    except ValueError:
        st.session_state.pop('study_project_id', None)
        return None
    if project['course_id'] != cid:
        # 换了空间还留着上一个空间的项目，是最容易出跨空间误读的地方，直接清掉。
        st.session_state.pop('study_project_id', None)
        st.session_state.pop('study_plan', None)
        st.session_state.pop('study_run_id', None)
        # 用 session_state 传话：render 末尾会 rerun 回第 1 步，直接 st.info 会被冲掉。
        st.session_state['study_notice'] = '已切换资料空间，原来的学习项目属于另一个空间，已收起。'
        return None
    return project


# ---------------------------------------------------------------- 步骤 1
def _step_topic(service: StudyAnalysis, cid: int) -> None:
    st.subheader('整理知识点')
    st.caption('先写下想学什么，下一步选择课件。分析后可以查看大纲、思维导图和随堂练习。')
    title = st.text_input('学习主题', key='study_new_title', max_chars=160,
                          placeholder='例如：计算机网络的完整知识体系')
    goal = st.text_area('学习目标', key='study_new_goal', max_chars=2000, height=120,
                        placeholder='例如：综合理解五章内容，建立从体系结构到传输层的知识框架，并说明各层之间的依赖关系。')
    if st.button('创建并选择资料', key='study_project_create', type='primary',
                 disabled=not (title.strip() and goal.strip())):
        try:
            project_id = service.create_project(course_id=cid, title=title, goal=goal, document_ids=[])
        except ValueError as exc:
            st.error(str(exc))
        else:
            # 项目先以「空资料」建立，第 2 步立刻让用户选。不塞占位 id：
            # 塞了就得假设那个 id 在本空间存在，任何别的空间新建项目都会直接报错。
            _open_project(project_id,2)


def _open_project(project_id,step):
    st.session_state.pop('study_pinned',None)
    st.session_state.pop('study_home_view',None)
    st.session_state.pop('study_practice_run',None)
    for key in ('study_plan','study_run_id','study_docs_pending','study_saved_note','study_artifact_title'):
        st.session_state.pop(key,None)
    st.session_state.update(study_project_id=project_id,study_step=step)
    st.rerun()


# ---------------------------------------------------------------- 步骤 2
def _space_documents(db, cid: int) -> list[dict]:
    """当前空间的资料清单，带文件夹、正文与索引状态。

    正文状态用 ``reading_chunks`` 判断（阅读用分块），索引状态用 ``documents.status``
    ——两者是两套体系，混在一起说会让用户以为「有索引就一定能分析」。
    """
    rows = LibrarySearch(db).documents({'course_id': cid})
    folders = {f['id']: f['name'] for f in _folder_tree(db, cid)}
    # `reading_chunks` 是「阅读页」按需建的：一次都没打开过阅读页的库根本没有这张表。
    # 直接查会抛 `sqlite3.OperationalError: no such table`，把整个工作台打成 500
    # ——2026-12-09 桌面验收第 23 步就是这么炸的（导入资料后第一次进工作台）。
    has_reading = bool(db.scalar(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reading_chunks'", (), None))
    out = []
    for row in rows:
        did = row['id']
        reading = db.scalar('SELECT COUNT(*) FROM reading_chunks WHERE document_id=?', (did,)) \
            if has_reading else 0
        # chunks 表没有 status 列（索引状态记在 documents.status 上），
        # 这里同时看状态和实际分块数，避免「状态写着已索引但一条分块都没有」被当成可用。
        indexed = db.scalar('SELECT COUNT(*) FROM chunks WHERE document_id=?', (did,)) \
            if str(row.get('status') or '') == 'indexed' else 0
        folder_id = row.get('folder_id')
        out.append(dict(id=did, filename=row['filename'], folder=folders.get(folder_id, '未放入文件夹'),
                        reading=reading, indexed=indexed))
    return out


def _folder_tree(db, cid: int) -> list[dict]:
    from luojia.space_folders import SpaceFolders
    try:
        return SpaceFolders(db).folders(cid)
    except Exception:  # noqa: BLE001 - 空间目录未启用时不该让整页崩掉
        return []


def _step_documents(service: StudyAnalysis, cid: int, project) -> None:
    st.session_state.pop('study_pinned',None)
    st.markdown('### 选择参与本次分析的资料')
    docs = _space_documents(service.db, cid)
    if not docs:
        st.info('当前空间还没有资料。请先到「资料库」导入。')
        if st.button('去资料库', key='study_goto_library'):
            st.session_state['page'] = 'organization'
            st.rerun()
        return
    st.caption(f"当前空间共 {len(docs)} 份资料。最多可同时选择 {MAX_DOCUMENTS} 份；"
               "正文未准备好的资料需要先在阅读页打开一次。")
    labels = {d['id']: f"{d['filename']}（{d['folder']}）" for d in docs}
    ready_ids = [d['id'] for d in docs if d['reading']]
    # 三层兜底：项目里已选的 → 正文已就绪的前 5 份 → 本空间前 5 份。
    # 最后一层是必要的：刚导入、还没人打开过阅读页时 `reading` 全是 0，
    # 只按 ready 取会让选择区空着，「保存并预览」永远点不动（用户以为功能坏了）。
    default = ([i for i in project['document_ids'] if i in labels]
               or ready_ids[:min(5, len(ready_ids))]
               or [d['id'] for d in docs][:5])
    # 多选框的值必须在**创建它之前**写进 session_state。两个按钮的回调里直接改
    # `study_docs_pick` 会抛 StreamlitAPIException（2026-12-09 桌面第 24 步实测：
    # 点「清空选择」页面直接红字、下面全空）。所以回调只放一个 pending，
    # 下一轮在 multiselect 之前消费掉。
    pending = st.session_state.pop('study_docs_pending', None)
    if pending is not None:
        st.session_state['study_docs_pick'] = [i for i in pending if i in labels]
    picked = st.multiselect('参与分析的资料', list(labels), default=default,
                            format_func=labels.get, key='study_docs_pick',placeholder='请选择，可多选')
    c1, c2 = st.columns(2)
    if c1.button('选择全部可分析资料', key='study_docs_all'):
        # 正文都还没准备时 ready_ids 是空的，只按 ready 取会让这个按钮「点了没反应」。
        st.session_state['study_docs_pending'] = (ready_ids or [d['id'] for d in docs])[:MAX_DOCUMENTS]
        st.rerun()
    if c2.button('清空选择', key='study_docs_clear'):
        st.session_state['study_docs_pending'] = []
        st.rerun()

    if picked:
        table = [dict(资料=labels[i], 文件夹=next(d['folder'] for d in docs if d['id'] == i),
                      正文=('可用' if next(d['reading'] for d in docs if d['id'] == i) else '未准备'),
                      索引=('已建立' if next(d['indexed'] for d in docs if d['id'] == i) else '未建立'))
                 for i in picked]
        st.dataframe(table, use_container_width=True, hide_index=True)
        missing = [labels[i] for i in picked if not next(d['reading'] for d in docs if d['id'] == i)]
        if missing:
            st.warning('以下资料正文尚未准备好，预览时会提示：' + '、'.join(missing))

    if st.button('保存并预览', key='study_docs_next', type='primary', disabled=not picked):
        try:
            service.update_project(project['project_id'], document_ids=picked)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state['study_step'] = 3
            st.session_state.pop('study_plan', None)
            st.rerun()


# ---------------------------------------------------------------- 步骤 3
def _step_preview(service: StudyAnalysis, project) -> None:
    if st.button('调整资料', key='study_preview_back'):
        st.session_state['study_step'] = 2
        st.rerun()
    st.markdown('### 分析预览')
    st.caption('准备阶段不会发送任何内容。确认后才发送，供应商可能收费。')
    if st.button('重新读取资料', key='study_prepare') or not st.session_state.get('study_plan'):
        try:
            st.session_state['study_plan'] = service.prepare(project['project_id'])
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state.pop('study_run_id', None)
    plan = st.session_state.get('study_plan')
    if not plan:
        st.info('点击上面的按钮生成预览。')
        return
    if plan['project_id'] != project['project_id']:
        st.session_state.pop('study_plan', None)
        st.info('学习项目已变化，请重新生成预览。')
        return

    config = plan['config']
    chars = sum(len(e['text']) for d in plan['documents'] for e in d['excerpts'])
    c1, c2, c3 = st.columns(3)
    c1.metric('资料', f"{len(plan['documents'])} 份")
    c2.metric('摘录', f"{sum(len(d['excerpts']) for d in plan['documents'])} 段")
    c3.metric('输入规模', f"{chars} 字符")
    st.caption(f"模型：{config['provider']} / {config['model']} · {config['endpoint']}")
    st.markdown('**分析范围**')
    st.dataframe([dict(资料=d['filename'], 摘录段数=len(d['excerpts']),
                       位置='、'.join(e['locator'] for e in d['excerpts'])[:120])
                  for d in plan['documents']], use_container_width=True, hide_index=True)
    st.markdown('**学习目标**')
    st.write(plan['goal'])
    with st.expander('完整查看本次将要发送的内容'):
        st.json(plan['payload'])
    st.caption('上面的内容就是本次会外发的全部数据；除此之外不会发送你的其他资料。')

    _step_run(service,project)


# ---------------------------------------------------------------- 步骤 4
def _error_text(code: str) -> str:
    from luojia.provider_status import _MESSAGES
    return {'provider_protocol_failed':'模型返回的内容不完整或格式不符，请重新预览后再试。',
            'provider_quote_not_in_sent_excerpt':'模型引用与本次摘录不一致，结果未保存。'}.get(code) or _MESSAGES.get(code) or '本次分析未完成，请检查资料和模型设置。'


def _step_run(service: StudyAnalysis, project) -> None:
    st.markdown('### 综合分析')
    plan = st.session_state.get('study_plan')
    if not plan or plan['project_id'] != project['project_id']:
        st.warning('请先在上一步生成预览。')
        if st.button('回到预览', key='study_run_back_preview'):
            st.session_state['study_step'] = 3
            st.rerun()
        return
    st.caption(f"模型：{plan['config']['provider']} / {plan['config']['model']} · 一次授权只发送一次，不会自动重试。")
    from luojia.cloud_consent import auto_authorize, set_auto_authorize
    auto = auto_authorize(service.db)
    # 自动授权只省掉「逐次勾选」这一步：发送范围仍在上一步的预览里逐字列出。
    consent = st.checkbox('同意将预览中的资料摘录发送给该模型分析', value=auto,
                          key=f"study_consent_{plan['plan_hash']}")
    remember = st.checkbox('下次预先勾选同意，仍需点击开始', value=auto,
                           key=f"study_remember_{plan['plan_hash']}")
    if remember != auto:
        set_auto_authorize(service.db, remember)
        st.rerun()
    run_id = st.session_state.get('study_run_id')
    run = service.get(run_id) if run_id else None
    if run and run['plan_hash']!=plan['plan_hash']:
        st.session_state.pop('study_run_id',None)
        run=None
    if not run and st.button('授权并开始分析', key='study_authorize', type='primary', disabled=not consent):
        key = st.session_state.setdefault('study_auth_' + plan['plan_hash'], uuid4().hex)
        try:
            run_id = service.authorize(plan, request_key=key, confirmed=consent)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state['study_run_id'] = run_id
            from luojia.pages.study_jobs import start
            start(service,run_id)

    if not run:
        return
    if run['state'] in ('failed','cancelled','unknown'):
        if st.button('重新预览并核对',key='study_retry_preview'):
            st.session_state.pop('study_auth_'+plan['plan_hash'],None)
            st.session_state.pop('study_run_id',None)
            st.session_state.pop('study_plan',None)
            st.session_state.study_step=3
            st.rerun()
    st.write('状态：' + STATES.get(run['state'], run['state']))
    if run['state'] == 'authorized':
        a, b = st.columns(2)
        if a.button('开始分析（只发送一次）', key='study_execute', type='primary'):
            from luojia.pages.study_jobs import start
            start(service,run_id)
        if b.button('取消尚未发送的分析', key='study_cancel'):
            service.cancel(run_id)
            st.rerun()
    elif run['state'] in ('dispatched', 'unknown'):
        st.warning('这次分析已经派发或结果待确认，不会自动重试。重新分析需要重新预览和授权。')
    if run['error_code']:
        st.warning('没有形成可用的分析结果：' + _error_text(run['error_code']))
    if run['usage']:
        usage = run['usage']
        st.caption(f"输入 Token {usage.get('prompt_tokens')} · 输出 Token {usage.get('completion_tokens')} · "
                   f"合计 {usage.get('total_tokens')}")
        if usage.get('model_returned'):
            st.caption(f"请求模型 <code>{escape(plan['config']['model'])}</code> · "
                       f"服务端返回 <code>{escape(str(usage['model_returned']))}</code>", unsafe_allow_html=True)
    elif run['state'] in ('dispatched', 'unknown', 'completed'):
        st.caption('用量暂不可获取：供应商没有返回用量。')
    if run['state'] == 'completed':
        if run['result'].get('insufficient'):
            st.warning('现有资料不足以支持完整结论：' + run['result']['reason'])
            st.info('仍可用本次摘录生成复习提纲和导图，无需再次调用模型。')
        if st.button('查看知识结构', key='study_goto_outline', type='primary'):
            st.session_state['study_step'] = 5
            st.rerun()


# ---------------------------------------------------------------- 公共
def _completed_id(service,project_id):
    pinned=st.session_state.get('study_pinned')
    from luojia.domains.learning.exams import ExamService
    return service.db.scalar(f'''SELECT r.run_id FROM study_runs r
        JOIN study_projects p ON p.project_id=r.project_id AND p.archived=0
        WHERE r.project_id=? AND r.state='completed' AND json_extract(r.plan_json,'$.course_id')=p.course_id
          AND (? IS NULL OR r.run_id=?) AND {ExamService(service.db)._visible()}
        ORDER BY r.seq DESC LIMIT 1''',(project_id,pinned,pinned),None)


def _latest_completed(service, project):
    run_id=_completed_id(service,project['project_id'])
    return service.get(run_id) if run_id else None


def _practice(service, run_id, key):
    try:
        quiz = StudyPractice(service, st.session_state.get('active_space'), run_id)
        if quiz.is_paper:
            from luojia.pages.exam import paper_view
            paper_view(quiz, key)
        else:
            _quiz_view(quiz, key)
    except (ValueError, LearningError, KeyError, sqlite3.Error) as exc:
        st.warning(str(exc) if isinstance(exc, (ValueError, LearningError)) else
                   '暂时无法读写练习记录，请检查学习记录和资料库后重试。')


def _recall(quiz, key, questions):
    citations = quiz.result['citations']
    if not citations:
        st.info('没有原文引用，请先检查资料内容。')
        return
    count = len(questions) or len(citations)
    pos = st.selectbox('选择自测题', range(count), format_func=lambda i: f'第 {i+1} 题',
                       key=key+'_recall')
    if questions:
        item, refs = questions[pos]
        prompt = f'用自己的话解释「{item.concept}」，再举一个例子。'
        quotes = [c for c in citations if c['ref'] in refs]
    else:
        quotes = [citations[pos]]
        doc = next(d for d in quiz.plan['documents'] if d['id']==quotes[0]['document_id'])
        prompt = f"回忆《{doc['filename']}》中的这段话，写下你记得的要点。"
        st.text(quotes[0]['quote'])
    st.text(prompt)
    st.text_area('你的回答', key=f'{key}_recall_text_{pos}', placeholder='在这里试着复述…')
    st.caption('简答请对照资料自行核对，不自动打分，不保存草稿。')
    if st.button('对照原文',key=f'{key}_reveal_{pos}'):
        if questions:
            st.text(item.explanation)
        for c in quotes:
            st.text(c['quote'])


def _quiz_view(quiz, key):
    total = len(quiz.questions)
    if not total:
        st.info('资料中的概念不够明确，可以先按原文自测，不计分。')
        _recall(quiz, key, [])
        return
    wrong = len(quiz.select('错题'))
    due = len(quiz.select('到期复习'))
    st.progress(len(quiz.progress)/total, text=f'已练 {len(quiz.progress)} / {total} 题 · 错题 {wrong} · 到期复习 {due}')
    receipt = st.session_state.get(key+'_receipt')
    if receipt and receipt['version']==quiz.version:
        verdicts = receipt['items']
        count = sum(v['correct'] for v in verdicts.values())
        st.subheader(f'答对 {count} / {len(verdicts)} 题')
        if receipt['skipped']:
            st.caption(f"跳过 {receipt['skipped']} 题，未计分。")
        with st.container(horizontal=True):
            if wrong and st.button('重练错题', key=key+'_fix', type='primary'):
                st.session_state[key+'_mode']='错题'
                st.session_state.pop(key+'_receipt')
                st.rerun()
            if st.button('继续练习', key=key+'_more'):
                st.session_state[key+'_mode']='未做' if len(quiz.progress)<total else '全部'
                st.session_state.pop(key+'_receipt')
                st.rerun()
        for n, v in verdicts.items():
            item, refs = quiz.questions[n-1]
            with st.container(border=True):
                st.text(f"{n}. {item.stem}")
                st.write('答对了' if v['correct'] else '再复习一下')
                st.text('你的答案 · '+v['given']+'　参考答案 · '+item.answer)
                st.text(item.explanation)
                progress = quiz.progress[n]
                when = progress['due'].astimezone().strftime('%m月%d日 %H:%M')
                st.caption(f'建议复习时间 {when}')
                for citation in quiz.result['citations']:
                    if citation['ref'] in refs:
                        name = next((d['filename'] for d in quiz.plan['documents']
                                     if d['id']==citation['document_id']), '原文')
                        st.text(name + ' · ' + citation['quote'])
        return
    mode = st.segmented_control('练习范围', ['全部','未做','错题','到期复习','简答自测','学习进度'],
        key=key+'_mode',default='全部',label_visibility='collapsed') or '全部'
    if mode=='简答自测':
        _recall(quiz, key, quiz.questions)
        return
    if mode=='学习进度':
        if not quiz.progress:
            st.info('提交第一道题后，这里会显示掌握情况和下次复习时间。')
            return
        st.caption('掌握度根据历次答案估算，最近的表现权重更高。')
        rows = sorted(quiz.progress.items(), key=lambda pair: pair[1]['due'])
        for n, entry in rows:
            term = quiz.questions[n-1][0].concept
            when = entry['due'].astimezone().strftime('%Y-%m-%d %H:%M')
            history = entry['history']
            label = '上次答对' if history[-1] else '待订正'
            with st.container(border=True):
                st.text(term)
                st.progress(entry['score'], text=f"掌握度 {entry['score']:.0%} · {label}")
                st.caption(f'答对 {sum(history)} / {len(history)} 次 · 建议复习 {when}')
        return
    questions = quiz.select(mode)
    if not questions:
        st.info({'错题':'目前没有需要订正的题。','未做':'已经练完这一组了。','到期复习':'目前没有到期的题，可到学习进度查看复习时间。'}[mode])
        return
    prefix = f'{key}_{quiz.version}_{mode}'
    page = 0
    if len(questions)>5:
        page = st.selectbox('选择题组', range((len(questions)+4)//5),
            format_func=lambda n: f'第 {n*5+1} 至 {min(n*5+5,len(questions))} 题', key=prefix+'_page')
    group = questions[page*5:page*5+5]
    pick = False
    if all(choices(quiz.questions,item) for item,_ in group):
        pick = st.radio('答题方式',['填空','单选'],horizontal=True,key=prefix+'_kind')=='单选'
    st.caption('按原词判分，留空跳过。提交后在本机保存作答和复习进度。')
    with st.form(f'{prefix}_{page}_{pick}'):
        answers = {}
        for item, _ in group:
            label = f'{item.ordinal}. {item.stem}'
            widget = f'{prefix}_{pick}_q{item.ordinal}'
            if pick:
                answers[item.ordinal] = st.radio(label, choices(quiz.questions,item), index=None, key=widget)
            else:
                answers[item.ordinal] = st.text_input(label, key=widget, max_chars=2000)
        check = st.form_submit_button('提交练习', type='primary')
    if check:
        verdicts = quiz.submit(answers)
        for n, v in verdicts.items():
            v['given'] = answers[n]
        st.session_state[key+'_receipt'] = dict(version=quiz.saved_version, items=verdicts,
                                               skipped=len(group)-len(verdicts))
        st.rerun()


def _step_outline(service: StudyAnalysis, project) -> None:

    run = _latest_completed(service, project)
    if not run:
        st.info('还没有完成的分析。请回到「综合分析」执行一次。')
        return
    result = run['result']
    if result.get('insufficient'):
        st.warning('资料有限，以下按原文整理。待补充内容为 ' + result['reason'])
        try:
            result = service.excerpt_guide(run)
        except ValueError as exc:
            st.info(str(exc))
            return
    else:
        st.caption('内容由 AI 整理，可在下方核对原文。')
    if st.session_state.get('study_practice_run')==run['run_id']:
        _practice(service, run['run_id'], 'study_quiz_'+run['run_id'])
        return
    st.markdown('#### 主题概述')
    st.write(result['overview'])
    st.markdown('#### 层级大纲')
    _render_outline(result['outline'])
    if result['concepts']:
        st.markdown('#### 核心概念')
        st.dataframe([dict(概念=c['term'], 定义=c['definition'], 引用='、'.join(c['refs']))
                      for c in result['concepts']], use_container_width=True, hide_index=True)
    if result['relations']:
        st.markdown('#### 知识之间的关系')
        st.dataframe([dict(从=r['from'], 到=r['to'], 类型=RELATIONS.get(r['kind'],'相关'), 依据=r['basis'], 引用='、'.join(r['refs']))
                      for r in result['relations']], use_container_width=True, hide_index=True)
    if result['must_master']:
        st.markdown('#### 需要重点掌握')
        for item in result['must_master']:
            st.markdown('- ' + item)
    if result['unresolved']:
        st.markdown('#### 资料中尚未解决或有分歧的问题')
        for item in result['unresolved']:
            st.markdown('- ' + item)
    _render_citations(result)



def _render_outline(nodes, depth: int = 0) -> None:
    for node in nodes:
        st.text('　' * depth + '• ' + node['title'])
        if node['children']:
            _render_outline(node['children'], depth + 1)


def _render_citations(result, *, inline=False, documents=()) -> None:
    citations = result.get('citations') or []
    if not citations:
        if inline:st.caption('这份成果没有原文引用。')
        return
    names = {d['id']:d['filename'] for d in documents}
    with st.container() if inline else st.popover(f'来源引用（{len(citations)} 条）', icon=':material/format_quote:'):
        for i,item in enumerate(citations):
            doc_id = item['document_id']
            with st.container(border=True):
                st.caption(item['ref']+' · '+names.get(doc_id,f'资料 #{doc_id}'))
                st.text(item['quote'])
                if st.button('打开原文',icon=':material/open_in_new:',key=f'study_open_source_{i}_{doc_id}'):
                    from luojia.workspace_navigation import show_original
                    show_original(st.session_state, int(doc_id))
                    st.rerun()


# ---------------------------------------------------------------- 步骤 6
ROW, COL, NODE_H = 40, 210, 28


def _mindmap_layout(root):
    """横向树布局：叶子按顺序分行，父节点落在子节点中线上。

    不用现成的图形库：思维导图只是「带层次的树」，引一个 JS 依赖会让打包体积
    和离线可用性都变差，而这里的节点上限是 120 个，纯 SVG 足够。
    """
    cursor = [0]
    nodes, edges = [], []

    def walk(node, depth):
        children = node.get('children') or []
        if children:
            ys = [walk(child, depth + 1) for child in children]
            y = sum(ys) / len(ys)
            for child in children:
                edges.append((node['id'], child['id']))
        else:
            y = float(cursor[0])
            cursor[0] += 1
        nodes.append(dict(id=node['id'], label=node['label'], depth=depth, y=y))
        return y

    walk(root, 0)
    by_id = {n['id']: n for n in nodes}
    width = max(n['depth'] for n in nodes) * COL + 260
    height = max(1, cursor[0]) * ROW + ROW
    for item in nodes:
        item['x'] = 20 + item['depth'] * COL
        item['py'] = ROW / 2 + item['y'] * ROW
        item['w'] = min(190, 24 + len(item['label']) * 12)
    return nodes, edges, by_id, width, height


def _mindmap_svg(root) -> str:
    nodes, edges, by_id, width, height = _mindmap_layout(root)
    parts = [f'<svg viewBox="0 0 {int(width)} {int(height)}" width="100%" '
             f'style="max-width:{int(width)}px;height:auto" role="img" aria-label="知识结构思维导图">']
    for parent_id, child_id in edges:
        a, b = by_id[parent_id], by_id[child_id]
        x1, y1 = a['x'] + a['w'], a['py']
        x2, y2 = b['x'], b['py']
        mid = (x1 + x2) / 2
        parts.append(f'<path d="M{x1:.1f},{y1:.1f} C{mid:.1f},{y1:.1f} {mid:.1f},{y2:.1f} {x2:.1f},{y2:.1f}" '
                     f'fill="none" stroke="currentColor" stroke-opacity=".35" stroke-width="1.4"/>')
    for item in nodes:
        label = item['label'] if len(item['label']) <= 15 else item['label'][:15] + '…'
        weight = '600' if item['depth'] == 0 else '400'
        parts.append(
            f'<g><rect x="{item["x"]:.1f}" y="{item["py"] - NODE_H / 2:.1f}" width="{item["w"]:.1f}" '
            f'height="{NODE_H}" rx="8" fill="currentColor" fill-opacity=".07" '
            f'stroke="currentColor" stroke-opacity=".35"/>'
            f'<text x="{item["x"] + 10:.1f}" y="{item["py"] + 4:.1f}" font-size="12" font-weight="{weight}" '
            f'fill="currentColor">{escape(label)}</text></g>')
    parts.append('</svg>')
    return ''.join(parts)


def _flatten(root, depth=1):
    out = [dict(id=root['id'], label=root['label'], depth=depth)]
    for child in root.get('children') or []:
        out.extend(_flatten(child, depth + 1))
    return out


def _step_mindmap(service: StudyAnalysis, project) -> None:
    run = _latest_completed(service, project)
    if not run:
        st.info('还没有完成的分析。请回到「综合分析」执行一次。')
        return
    result = run['result']
    if result.get('insufficient'):
        st.warning('资料有限，以下按原文整理。待补充内容为 ' + result['reason'])
        try:
            result = service.excerpt_guide(run)
        except ValueError as exc:
            st.info(str(exc))
            return
    tree = result['mindmap']
    st.caption('节点与关联都由本次资料摘录支撑；没有原文依据的关系不会出现在图上。')
    st.markdown(_mindmap_svg(tree['root']), unsafe_allow_html=True)

    flat = {item['id']: item for item in _flatten(tree['root'])}
    picked = st.selectbox('查看节点详情', list(flat),
                          format_func=lambda i: f"{'　' * (flat[i]['depth'] - 1)}{flat[i]['label']}",
                          key='study_node_pick')
    node = flat[picked]
    st.text(f"{node['label']} · 第 {node['depth']} 层")
    related = [r for r in result['relations'] if r['from'] == node['label'] or r['to'] == node['label']]
    if related:
        for rel in related:
            st.caption(f"{rel['from']} → {rel['to']}（{RELATIONS.get(rel['kind'],'相关')}）：{rel['basis']}")
            if rel['refs']:
                st.caption('依据引用：' + '、'.join(rel['refs']))
    else:
        st.caption('这个节点没有额外的关联说明。')
    edges = [e for e in tree['edges'] if e['from'] == picked or e['to'] == picked]
    if edges:
        st.caption('关联节点：' + '、'.join(
            flat[e['to']]['label'] if e['from'] == picked else flat[e['from']]['label'] for e in edges))
    _render_citations(result)



# ---------------------------------------------------------------- 步骤 7
def _artifacts(db, course_id: int) -> list[dict]:
    if not db.scalar("SELECT 1 FROM sqlite_master WHERE name='research_note_catalog'", (), None):
        return []
    rows = db.query('''SELECT c.note_id,c.updated_at,v.payload_json FROM research_note_catalog c
        JOIN research_note_versions v ON v.note_id=c.note_id
        WHERE c.course_id=? AND v.revision=(
            SELECT MAX(revision) FROM research_note_versions x WHERE x.note_id=c.note_id)
        AND COALESCE(json_extract(v.payload_json,'$.deleted'),0)=0
        AND CASE WHEN json_valid(json_extract(v.payload_json,'$.body'))
                 THEN json_extract(json_extract(v.payload_json,'$.body'),'$.kind') END='study_artifact'
        ORDER BY c.updated_at DESC,v.rowid DESC''', (course_id,))
    out = []
    for row in rows:
        try:
            payload = json.loads(row['payload_json'])
        except ValueError:
            continue
        raw = payload.get('body')
        if not isinstance(raw, str) or payload.get('deleted'):
            continue
        try:
            body = json.loads(raw)
        except ValueError:
            continue
        if (type(body) is not dict or body.get('kind') != 'study_artifact'
                or body.get('course_id')!=course_id or not isinstance(body.get('result'),dict)
                or 'artifact_type' not in body or 'created_at' not in body or 'documents' not in body):
            continue
        out.append(dict(note_id=row['note_id'], title=payload.get('title'),
                        body=body, updated_at=row['updated_at']))
    return out


def _step_artifact(service: StudyAnalysis, project) -> None:
    st.markdown('### 学习成果')
    run = _latest_completed(service, project)
    if run and run['result'].get('insufficient'):
        st.warning('仅保存原文复习提纲。待补充内容为 ' + run['result']['reason'])
    if run:
        st.markdown('#### 保存本次成果')
        kinds = ['excerpt'] if run['result'].get('insufficient') else [k for k in ARTIFACT_TYPES if k != 'excerpt']
        kind = st.selectbox('成果类型', kinds, format_func=ARTIFACT_TYPES.get,
                            key='study_artifact_kind')
        title = st.text_input('成果标题', value=project['title'], max_chars=160, key='study_artifact_title')
        st.caption('保存后可在智能学习首页查看，也可以到「空间笔记」修改标题。')
        if st.button('保存为学习成果', key='study_artifact_save', type='primary',
                     disabled=not title.strip()):
            key = st.session_state.setdefault('study_artifact_key_' + run['run_id'] + '_' + kind + '_' + title.strip(), uuid4().hex)
            try:
                note_id = service.save_artifact(run['run_id'], request_key=key, title=title,
                                                artifact_type=kind)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.success('已保存为学习成果。')
                st.session_state['study_saved_note'] = note_id
    else:
        st.info('当前没有可保存的分析结果。可以先打开下面已有的成果，或回到「综合分析」执行一次。')

    # 历史成果独立于「本次是否有结果」：用户打开这一页最常见的诉求就是找回旧成果。
    _saved_browser(service,project['course_id'])

    st.divider()
    st.markdown('#### 继续深化')
    st.caption('回到「学习资料」追加资料或修改学习目标，再分析一次。已有成果保留，不会被这次分析覆盖。')
    if st.button('基于当前项目继续深化', key='study_deepen'):
        st.session_state['study_step'] = 2
        st.session_state.pop('study_plan', None)
        st.session_state.pop('study_run_id', None)
        st.rerun()


def _saved_browser(service,cid):
    st.markdown('#### 本空间已保存的学习成果')
    items = _artifacts(service.db,cid)
    if not items:
        st.caption('这个空间还没有保存过学习成果。')
        return
    labels={item['note_id']:f"{item['title']} · {ARTIFACT_TYPES.get(item['body']['artifact_type'],'学习成果')} · {ResearchNotes.display_time(item['updated_at'])}"
            for item in items}
    saved=st.session_state.pop('study_saved_note',None)
    if saved in labels:
        st.session_state.study_artifact_pick=saved
    elif st.session_state.get('study_artifact_pick') not in labels:
        st.session_state.pop('study_artifact_pick',None)
    target=st.selectbox('打开成果',list(labels),format_func=labels.get,key='study_artifact_pick')
    if target in labels:
        try:_show_artifact(service,target)
        except (KeyError,TypeError,ValueError,AttributeError,IndexError):
            st.warning('这份学习成果的格式不完整，请到空间笔记查看历史版本。')


def _show_artifact(service: StudyAnalysis, note_id: str) -> None:
    try:
        artifact = service.artifact_of(note_id)
    except ValueError as exc:
        st.error(str(exc))
        return
    if not artifact:
        st.info('这份笔记不是学习成果。')
        return
    body = artifact['body']
    st.markdown(f"**{artifact['title']}** · {ARTIFACT_TYPES.get(body['artifact_type'], body['artifact_type'])}")
    st.caption(f"生成时间 {ResearchNotes.display_time(body['created_at'])} · 资料 "
               + '、'.join(d['filename'] for d in body['documents']))
    content, practice, mindmap, sources, info = st.tabs(['学习内容','随堂练习','思维导图','原文引用','分析信息'])
    with info:
        model = body.get('model') or {}
        if model.get('requested'):
            st.caption(f"模型 {model.get('provider')} / {model.get('requested')}"
                       + (f"（服务端返回 {model['returned']}）" if model.get('returned') else ''))
        usage = body.get('usage') or {}
        if usage.get('total_tokens'):
            st.caption(f"Token 合计 {usage['total_tokens']}（输入 {usage.get('prompt_tokens')} · 输出 {usage.get('completion_tokens')}）")
        else:
            st.caption('用量暂不可获取：供应商没有返回用量。')
    result = body['result']
    with practice:
        _practice(service, body['run_id'], 'study_saved_quiz_'+str(note_id))
    with content:
        st.write(result['overview'])
        if result.get('unresolved'):
            st.text('待补充或核实\n' + '\n'.join(result['unresolved']))
        _render_outline(result['outline'])
    with mindmap:
        st.markdown(_mindmap_svg(result['mindmap']['root']), unsafe_allow_html=True)
    with sources:_render_citations(result,inline=True,documents=body['documents'])
