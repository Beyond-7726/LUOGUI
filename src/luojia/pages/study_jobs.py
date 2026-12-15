"""Background study work. Reopening a persistent receipt never sends a request."""
import asyncio
import streamlit as st
from luojia.domains.learning.exams import ExamService, GRADE
from luojia.study_analysis import PROMPT_VERSION
from luojia.pages.exam import _error, _stale
from luojia.research_notes import ResearchNotes

from luojia.domains.learning.tutor import TUTOR
LABELS={PROMPT_VERSION:'整理知识点',GRADE:'主观题批改',TUTOR:'AI 导师'}


def start(service,rid,*,inline=False):
    from luojia.pages.background import launch
    plan=service.get(rid)['plan']
    label=LABELS[plan['prompt_version']]
    launch(service.db,'learning',plan['course_id'],label,rid,
           lambda:asyncio.run(service.execute(rid,timeout=180))['state'])
    if not inline:
        st.session_state.study_ticket=rid
    st.rerun()


def receipts(db,limit=10):
    repo=ExamService(db)
    if not repo.available():
        return []
    return db.query(f"""SELECT r.run_id,r.state,r.approved_at,r.error_code,c.id AS cid,c.name AS space,
        json_extract(r.plan_json,'$.prompt_version') AS kind,json_extract(r.plan_json,'$.title') AS title
        FROM study_runs r JOIN courses c ON c.id=json_extract(r.plan_json,'$.course_id')
        LEFT JOIN study_projects p ON r.project_id=p.project_id
        WHERE ((kind=? AND p.course_id=c.id AND p.archived=0)
            OR (kind=? AND r.project_id='exam:'||c.id) OR (kind=? AND r.project_id='tutor:'||c.id))
            AND {repo._visible()}
        ORDER BY r.seq DESC LIMIT ?""",(PROMPT_VERSION,GRADE,TUTOR,limit))


def checked(service,cid,rid):
    run=service.get(rid)
    plan=run['plan']
    if plan['course_id']!=cid or plan['prompt_version'] not in LABELS:
        raise ValueError
    service._check_documents([d['id'] for d in plan['documents']],cid,allow_empty=True)
    if plan['prompt_version']==PROMPT_VERSION and service.project(plan['project_id'])['course_id']!=cid:
        raise ValueError
    return run


def waiting(service,run):
    rid=run['run_id']
    if run['state'] not in ('authorized','dispatched'):
        return False
    job=next((j for j in st.session_state.get('background_jobs',{}).values()
              if j['kind']=='learning' and j['key']==rid),None)
    if _stale(run) or (job and job['future'].done() and job['future'].exception()):
        st.warning('任务可能中断，尚未收到完整结果。请先核对用量，不会自动重发。')
    else:
        label=LABELS[run['plan']['prompt_version']]
        st.info(label+' · '+('排队中' if run['state']=='authorized' else '正在处理')+
                '。可切换页面，完成后在任务中心打开。请保持应用运行。')
    if run['state']=='authorized' and st.button('取消尚未发送的请求',key='cancel_'+rid):
        service.cancel(rid)
        st.rerun()
    return True


def _finish_grade(run,pending):
    pending.pop('grading',None)
    if run['state']=='completed':
        pending['grades']=run['result']['grades']
        pending.pop('error',None)
    else:
        pending['error']='本次批改已取消。' if run['state']=='cancelled' else _error(run['error_code'])+' 不会自动重试，可自行核对。'


@st.fragment(run_every='2s')
def wait_grade(service,cid,pending):
    try:
        run=checked(service,cid,pending['grading'])
    except (ValueError,KeyError):
        st.warning('资料或批改记录已变化，请返回学习首页。')
        return
    if not waiting(service,run):
        _finish_grade(run,pending)
        st.rerun()
    elif st.button('先自行评分',key='manual_'+run['run_id']):
        pending.pop('grading')
        pending['manual']=True
        st.rerun()


@st.fragment(run_every='2s')
def follow(service,cid,rid):
    try:
        run=checked(service,cid,rid)
    except (ValueError,KeyError):
        st.warning('原资料或任务已不可用，请回到学习首页。')
        return
    plan=run['plan']
    kind=plan['prompt_version']
    st.text(plan['title'])
    if waiting(service,run):
        return
    if run['state']!='completed':
        st.warning('已取消' if run['state']=='cancelled' else _error(run['error_code'])+' 不会自动重发。')
        if kind==PROMPT_VERSION and st.button('重新选择资料'):
            from luojia.pages.study import _open_project
            st.session_state.pop('study_ticket',None)
            _open_project(plan['project_id'],2)
        return
    if kind==GRADE:
        paper=plan['spec']['paper_id']
        from luojia.domains.learning.study_practice import StudyPractice
        from luojia.pages.exam import _show_answer
        try:
            quiz=StudyPractice(service,cid,paper)
        except (KeyError,ValueError,RuntimeError):
            st.warning('原试卷已不可用。')
            return
        for prefix in ('study_exam_','study_review_'):
            key=prefix+paper+'_pending'
            pending=st.session_state.get(key,{})
            if pending.get('grading')==rid and pending.get('version')==quiz.version:
                _finish_grade(run,pending)
                if prefix=='study_review_':
                    st.session_state.study_home_view='review'
                    st.session_state.study_review_target=paper
                else:
                    st.session_state.study_exam=dict(view='paper',cid=cid,run=paper)
                st.session_state.pop('study_ticket')
                st.rerun()
        st.caption('历史批改仅供核对，不会再次保存成绩。')
        for task in plan['spec']['tasks']:
            n=task['number']
            _show_answer(quiz,quiz.questions[n-1][0],task['response'],run['result']['grades'][str(n)])
        if st.button('打开原试卷'):
            st.session_state.pop('study_ticket')
            st.session_state.study_exam=dict(view='paper',cid=cid,run=paper)
            st.rerun()
        return
    st.session_state.pop('study_ticket')
    if kind==TUTOR:
        st.session_state.update(study_step=1,study_home_view='tutor',study_tutor_run=rid)
    else:
        st.session_state.pop('study_practice_run',None)
        st.session_state.update(study_project_id=plan['project_id'],study_step=5,study_pinned=rid)
    st.rerun()
