"""Space-scoped learning home. Only read existing records until an action is chosen."""
from base64 import b64encode
from html import escape

import streamlit as st

from luojia.domains.learning.exams import ExamService
from luojia.research_notes import ResearchNotes


def reset():
    for name in ('study_home_view','study_exam','study_history_space','study_review_target','study_practice_run','study_ticket','study_pinned','study_tutor_preview','study_tutor_run'):
        st.session_state.pop(name,None)
    st.session_state.study_step=1


def back(key='study_back_home'):
    if st.button('学习首页',icon=':material/arrow_back:',key=key,type='tertiary'):
        reset()
        st.rerun()


def _go(view):
    reset()
    st.session_state.study_home_view=view
    st.rerun()


def project_nav(step,project,completed):
    st.subheader(project['title'],anchor=False)
    if step in (2,3,4):
        st.progress({2:1/3,3:2/3,4:1.0}[step],
                    text={2:'选择资料',3:'确认分析范围',4:'查看分析结果'}[step])
    if step>=5 or (step==2 and completed):
        current='practice' if step==5 and completed and st.session_state.get('study_practice_run')==completed else step
        with st.container(horizontal=True):
            for target,label in ((5,'知识梳理'),(6,'思维导图'),('practice','随堂练习'),(7,'保存成果'),(2,'调整资料')):
                if st.button(label,key=f'study_nav_{target}',type='primary' if current==target else 'secondary',
                             disabled=target!=2 and not completed):
                    st.session_state.study_step=5 if target=='practice' else target
                    st.session_state.study_practice_run=completed if target=='practice' else None
                    st.rerun()


# Small local illustrations used as button backgrounds. No remote fonts or images.
_BOOK = """<g transform="translate(1 2) rotate(-8 62 52)">
<path fill="#268675" d="M12 27q23-7 48 7 22-14 47-8v54Q80 76 60 90 36 77 12 80Z"/>
<path fill="#a7e5ce" d="M14 22q25-3 46 8 19-13 45-9v54q-22-4-45 10-22-13-46-10Z"/>
<path fill="#fffef8" d="M18 15q18-3 42 12 19-12 41-12v55q-17-1-41 12-24-14-42-12Z"/>
<path fill="#cef3e4" d="M58 28v50l-7-4V24Z" stroke="none"/>
<path d="M60 28v53M27 32q11 0 23 7M27 42q10 1 23 7M27 53l13 4M70 50l21-8M70 61l15-6" fill="none"/>
<path d="M73 21v22l6-7 6 2V17Z" fill="#ffbb60"/></g>"""
_PAPER = """<g transform="rotate(9 65 52)">
<rect x="27" y="12" width="63" height="78" rx="7" fill="#7898ed"/>
<rect x="32" y="9" width="62" height="76" rx="6" fill="#fcfdff"/>
<rect x="49" y="5" width="29" height="12" rx="4" fill="#b9ceff"/>
<path d="m41 31 3 3 6-8m-9 22 3 3 6-8m-9 22 3 3 6-8M56 30h25M56 47h20M56 64h10" fill="none"/>
</g><g transform="rotate(31 95 60)">
<path d="M87 29h15v49l-7 14-8-14Z" fill="#ffd476"/>
<path d="M87 78h15l-7 14Z" fill="#fffbec"/>
<path d="M87 38V26q0-4 4-4h7q4 0 4 4v12Z" fill="#ff9282"/>
<path d="M94 39v38m-2 10h6"/></g>"""
_REVIEW = """<g transform="rotate(-15 60 54)">
<rect x="19" y="19" width="65" height="61" rx="8" fill="#feb46e"/>
<path d="M30 29h36M30 38h18"/></g>
<g transform="rotate(8 64 54)">
<rect x="32" y="26" width="66" height="59" rx="8" fill="#ffebcd"/>
<rect x="36" y="22" width="66" height="59" rx="8" fill="#fffaf0"/>
<path d="M48 36h22M48 45h39M48 54h21" fill="none"/>
</g><circle cx="87" cy="71" r="21" fill="#ffba74"/>
<path d="M98 72a11 11 0 1 1-4-10l4 5m0-8v8h-9" fill="none" stroke-width="3"/>"""


_TUTOR = """<circle cx="58" cy="49" r="37" fill="#dbcafa"/>
<path d="m12 39 49-21 51 21-51 21Z" fill="#f9f6ff"/>
<path d="M30 47v20q30 22 62 0V47L61 60Z" fill="#b69ded"/>
<path d="M61 39 97 52v18" fill="none"/><circle cx="97" cy="71" r="4" fill="#ffdb84"/>
<path d="m30 67 3 9 9 3-9 3-3 10-3-10-10-3 10-3Z" fill="#ffe086"/>"""


def _art(shape,ink):
    raw=f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 126 108">
    <ellipse cx="66" cy="96" rx="43" ry="5" fill="{ink}" opacity=".13"/>
    <g stroke="{ink}" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.1">
    {shape}<path fill="#fff" d="m109 5 2 7 7 2-7 2-2 7-2-7-7-2 7-2Z"/>
    <path d="M9 55v10m-5-5h10" stroke-width="2.5"/></g></svg>"""
    return b64encode(raw.encode()).decode()


def _style():
    styles="""
    .stApp .st-key-study_dash {container-type:inline-size}
    .stApp .st-key-study_dash .study-name {font-size:1.85rem;font-weight:720;line-height:1.35}
    .stApp .st-key-study_dash .study-space {font-size:.88rem;color:var(--lj-muted);margin-top:.25rem}
    .stApp .st-key-study_dash [class*="st-key-study_panel_"] {
      background:var(--lj-surface);border:1px solid color-mix(in srgb,var(--lj-line) 58%,transparent);
      border-radius:17px;padding:1rem 1.2rem;gap:.6rem}
    .stApp .st-key-study_dash .study-heading {font-size:1.06rem;font-weight:700}
    .study-entry {padding:.85rem 0;min-width:0;display:flex;align-items:center;gap:.8rem}
    .study-entry strong {font-size:.98rem;display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .study-entry small {font-size:.82rem;display:block;color:var(--lj-muted);margin-top:.3rem}
    .study-entry img {width:2.55rem;flex:none;border-radius:.75rem;padding:.55rem;background:var(--lj-subtle);color:var(--lj-focus)}
    .stApp [class*="st-key-study_line_"] button[kind] {padding-inline:.25rem}
    .stApp .st-key-study_dash button[kind*="tertiary" i] {padding:0 .65rem;border:none;background:transparent;color:var(--lj-focus)}
    .stApp .st-key-study_dash button[kind*="tertiary" i]:hover {background:var(--lj-subtle)}
    .stApp .st-key-study_dash .study-heading {line-height:40px}
    .study-entry .exam-file {background:color-mix(in srgb,#7396fa 17%,var(--lj-surface));color:color-mix(in srgb,#7495fa 65%,var(--lj-ink))}
    .study-empty {font-size:.91rem;padding:1.6rem .5rem;text-align:center;color:var(--lj-muted);line-height:1.8}
    .stApp [class*="st-key-study_line_"] {border-top:1px solid color-mix(in srgb,var(--lj-line) 45%,transparent)}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind] {
      padding:1.3rem 1.15rem;text-align:left;justify-content:flex-start;align-items:flex-start;
      min-height:10rem;border-radius:18px;position:relative;isolation:isolate;
      border:1px solid color-mix(in srgb,var(--tint) 28%,var(--lj-surface));
      background:linear-gradient(118deg,color-mix(in srgb,var(--tint) 12%,var(--lj-surface)),color-mix(in srgb,var(--tint) 21%,var(--lj-surface)));
      color:var(--lj-ink);transition:box-shadow .18s,border-color .18s}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind]:hover {
      border-color:var(--tint);box-shadow:0 5px 14px color-mix(in srgb,var(--tint) 16%,transparent)}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind] p {
      position:absolute;left:1.25rem;top:1.2rem;font-size:.86rem;text-align:left;color:var(--lj-muted);line-height:1.7}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] strong {
      font-size:1.24rem;font-weight:700;color:var(--lj-ink);line-height:1.95}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] button:before {
      content:"→";position:absolute;bottom:1rem;left:1.18rem;font-size:1.25rem;font-weight:700;
      color:var(--lj-ink);border-radius:50%;background:color-mix(in srgb,var(--lj-surface) 76%,transparent);
      width:2rem;line-height:2rem;text-align:center}
    .stApp .st-key-study_dash [class*="st-key-study_tile_"] button:after {
      content:"";position:absolute;bottom:6%;right:3%;width:37%;height:66%;
      background:var(--art) no-repeat right bottom/contain;z-index:-1}
    @container (max-width:1210px) {
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button:after {height:45%}
      .study-entry img {display:none}
    }
    @container (max-width:820px) {
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind] {min-height:8.5rem;padding:.7rem .85rem}
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind] p {left:.75rem;top:.6rem;font-size:.78rem}
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button:before {display:none}
      .stApp .st-key-study_dash [class*="st-key-study_panel_"] {padding:.7rem}
    }
    @container (max-width:730px) {
      .stApp .st-key-study_dash [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [class*="st-key-study_tile_"]) {display:grid;grid-template-columns:1fr 1fr}
      .stApp .st-key-study_dash [data-testid="stColumn"]:has([class*="st-key-study_tile_"]) {width:100%}
    }
    @container (max-width:580px) {
      .stApp .st-key-study_dash [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [class*="st-key-study_tile_"]),
      .stApp .st-key-study_dash [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [class*="st-key-study_panel_"]) {display:grid;grid-template-columns:1fr}
      .stApp .st-key-study_dash [data-testid="stColumn"]:has([class*="st-key-study_tile_"]),
      .stApp .st-key-study_dash [data-testid="stColumn"]:has([class*="st-key-study_panel_"]) {width:100%}
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button[kind] {min-height:6rem}
      .stApp .st-key-study_dash [class*="st-key-study_tile_"] button:after {height:42%}
    }
    """
    for name,shape,ink,color in [('tutor',_TUTOR,'#634baa','#af86ee'),('new',_BOOK,'#186956','#29b18a'),
                                 ('exam',_PAPER,'#385d9f','#7297ee'),
                                 ('review',_REVIEW,'#9a5422','#f0a052')]:
        styles+=f'.st-key-study_tile_{name}{{--tint:{color};--art:url(data:image/svg+xml;base64,{_art(shape,ink)})}}'
    st.html('<style>'+styles+'</style>')


def _activity(service,cid):
    """Count each attempted question once, using the most recent correction."""
    if not service.db.scalar("SELECT 1 FROM sqlite_master WHERE type='table' AND name='practice_sets'"):
        return []
    return service.db.query(f"""WITH latest AS (
        SELECT s.title,s.source_ref,MAX(a.id) AS last
        FROM practice_sets s JOIN practice_items i ON i.set_id=s.id
        JOIN practice_attempts a ON a.item_id=i.id
        WHERE s.course_id=? AND s.source_ref LIKE 'study:v1:%'
        GROUP BY i.id)
        SELECT r.run_id,latest.title,COUNT(*) AS tried,SUM(1-a.is_correct) AS wrong,
            MAX(latest.last) AS recent,
            json_extract(r.plan_json,'$.prompt_version') AS kind
        FROM latest JOIN practice_attempts a ON a.id=latest.last
        JOIN study_runs r ON r.run_id=substr(latest.source_ref,10)
        WHERE r.state='completed' AND json_extract(r.plan_json,'$.course_id')=?
        AND {service._visible()}
        GROUP BY r.run_id ORDER BY recent DESC""",(cid,cid))


def _entry(title,detail,paper=False):
    path=('M6 3h9l4 4v14H6ZM14 3v6h5M9 13h7M9 17h5' if paper else
          'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1Zm0 0v14')
    icon='exam-file' if paper else ''
    color='#728fe1' if paper else '#319e89'
    svg=f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="{path}"/></svg>'
    st.html(f"""<div class="study-entry">
        <img alt="" class="{icon}" src="data:image/svg+xml;base64,{b64encode(svg.encode()).decode()}">
        <div style="min-width:0"><strong title="{escape(title)}">{escape(title)}</strong>
        <small>{escape(detail)}</small></div></div>""")


def _date(stamp):
    return ResearchNotes.display_time(stamp)[5:10].replace('-','/')


def _project_rows(service,items):
    from luojia.pages.study import _completed_id,_open_project
    if not items:
        st.html('<div class="study-empty">这里会保留你的学习进度<br>从「整理知识点」开始第一个项目</div>')
    for n,item in enumerate(items):
        pid=item['project_id']
        completed=_completed_id(service,pid)
        detail=f"{len(item['document_ids'])} 份资料 · {_date(item['updated_at'])} 更新"
        with st.container(key='study_line_project_'+pid):
            text,action=st.columns([3,1],vertical_alignment='center')
            with text:
                _entry(item['title'],detail)
            key='study_resume_result' if n==0 and completed else 'study_open_'+pid
            if action.button('继续' if completed else '打开',key=key,width='stretch'):
                _open_project(pid,5 if completed else 2)


def projects(service,cid):
    _style()
    st.subheader('学习项目')
    items=service.projects(course_id=cid,limit=-1)
    query=st.text_input('搜索学习项目',placeholder='输入项目名称',label_visibility='collapsed').strip().casefold()
    if query:
        items=[p for p in items if query in p['title'].casefold()]
        if not items:
            st.info('没有找到匹配的项目。')
            return
    _project_rows(service,items)


def _paper_rows(items,history,cid):
    from luojia.pages.exam import _go as open_exam
    if not items:
        st.html('<div class="study-empty">试卷和答案会自动保存<br>选择「AI 出卷」生成第一套题</div>')
    for item in items:
        rid=item['run_id']
        stats=history.get(rid)
        total=item['actual']
        tried=stats['tried'] if stats else 0
        title=item['title'].rsplit(' · ',1)[0]
        detail=f"已练 {tried}/{total} 题" if tried else f"共 {total} 题 · 未开始"
        if total!=item['requested']:
            detail+=f" · 原定 {item['requested']} 题"
        if stats and stats['wrong']:
            detail+=f" · 错 {stats['wrong']} 题"
        with st.container(key='study_line_paper_'+rid):
            text,action=st.columns([3,1],vertical_alignment='center')
            with text:
                _entry(title,detail+' · '+_date(item['approved_at']),True)
            if action.button('打开',key='study_open_paper_'+rid,width='stretch'):
                st.session_state.pop('study_exam_'+rid+'_done',None)
                open_exam('paper',cid=cid,run=rid)


def dashboard(service,cid,name):
    from luojia.pages.exam import _go as open_exam
    repo=ExamService(service.db)
    items=service.projects(course_id=cid,limit=4)
    papers=repo.papers(cid)
    history={r['run_id']:r for r in _activity(repo,cid)}
    count=sum(row['wrong'] for row in history.values())
    _style()
    with st.container(key='study_dash',gap='medium'):
        with st.container(horizontal=True,vertical_alignment='center'):
            st.html(f'<div class="study-name" role="heading" aria-level="1">智能学习</div><div class="study-space">{escape(name)}</div>')
            if st.button('学习成果',key='study_history_open',icon=':material/bookmarks:'):
                st.session_state.study_history_space=cid
                st.rerun()
            if st.button('返回资料空间',icon=':material/arrow_back:',type='tertiary',key='space_back_study'):
                st.session_state.page='kb'
                st.rerun()
        cards=[('tutor','AI 导师','定计划，逐课学习'),
               ('new','整理知识点','生成大纲和思维导图'),
               ('exam','AI 出卷','按主题定制练习题'),
               ('review','错题复习',f'还有 {count} 道错题待订正' if count else '回顾作答与解析')]
        for col,(view,label,desc) in zip(st.columns(len(cards)),cards):
            with col:
                if st.button(f'**{label}**  \n{desc}',width='stretch',key='study_tile_'+view):
                    if view=='exam':
                        open_exam('create',cid=cid)
                    _go(view)
        left,right=st.columns(2)
        with left,st.container(key='study_panel_projects'):
            with st.container(horizontal=True,vertical_alignment='center'):
                st.html('<div class="study-heading">最近项目</div>')
                if len(items)>3 and st.button('全部项目',key='study_all',type='tertiary'):
                    _go('projects')
            _project_rows(service,items[:3])
        with right,st.container(key='study_panel_papers'):
            with st.container(horizontal=True,vertical_alignment='center'):
                st.html('<div class="study-heading">最近试卷</div>')
                if st.button('我的试卷',key='study_exam_library',type='tertiary'):
                    open_exam('library',cid=cid)
            _paper_rows(papers[:3],history,cid)


def review(service,cid):
    from luojia.pages.study import _practice
    history=_activity(ExamService(service.db),cid)
    chosen=st.session_state.get('study_review_target')
    if chosen:
        if st.button('返回复习列表',key='study_review_close'):
            st.session_state.pop('study_review_target')
            st.rerun()
        if any(row['run_id']==chosen for row in history):
            _practice(service,chosen,'study_review_'+chosen)
        else:
            st.info('这次练习不在当前空间，或关联资料已移除。')
        return
    _style()
    st.subheader('错题复习')
    if not history:
        st.info('还没有作答记录。提交试卷或完成随堂练习后，错题会自动出现在这里。')
        if st.button('AI 出卷',key='study_review_start'):
            from luojia.pages.exam import _go as open_exam
            open_exam('create',cid=cid)
        return
    wrong=sum(r['wrong'] for r in history)
    mode=st.segmented_control('复习范围',['待订正','全部练习'],default='待订正' if wrong else '全部练习',
                              key='study_review_filter',label_visibility='collapsed')
    if not wrong:
        st.success('当前没有待订正的错题。')
    for row in history:
        if mode=='待订正' and not row['wrong']:
            continue
        rid=row['run_id']
        paper=row['kind']=='exam-v1'
        detail=('试卷' if paper else '随堂练习')+f" · 已练 {row['tried']} 题 · 待订正 {row['wrong']} 题"
        with st.container(key='study_line_review_'+rid):
            text,action=st.columns([4,1],vertical_alignment='center')
            with text:
                _entry(row['title'],detail,paper)
            target_wrong=mode=='待订正'
            if action.button('练错题' if target_wrong else '查看记录',key='study_review_open_'+rid):
                key='study_review_'+rid
                st.session_state.pop(key+'_receipt',None)
                st.session_state.pop(key+'_done',None)
                st.session_state[key+('_range' if paper else '_mode')]=(
                    '错题' if target_wrong else '上次作答' if paper else '学习进度')
                st.session_state.study_review_target=rid
                st.rerun()
