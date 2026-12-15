"""Study workspace for paper creation, local attempts and optional AI feedback."""
import asyncio
from datetime import datetime, timezone
import sqlite3
import streamlit as st

from luojia.domains.learning.exams import ExamService, EXAM, TYPES, GOALS, LEVELS
from luojia.domains.learning.practice import LETTERS
from luojia.domains.learning.sources import LearningError
from luojia.domains.learning.study_practice import StudyPractice
from luojia.research_notes import ResearchNotes


def _service(base):
    return ExamService(base.db,transport=base.transport,credential_loader=base.loader)


def _error(code):
    from luojia.pages.study import _error_text
    return {'exam_topic':'有题目未体现指定主题或考点，已排除。请使用简短的知识点名称。',
            'exam_invalid':'模型返回的题目或评分未通过格式、答案或重复性检查。',
            'exam_empty':'模型没有生成题目。可换一个重点知识或减少题量后再试。',
            'exam_count':'模型返回的题量与要求不符。建议先试一份小卷。',
            'exam_kind':'模型返回的题型与所选题型不符。',
            'provider_quote_not_in_sent_excerpt':'模型标注的来源与所选原文不匹配，未采用这些题目。',
            'exam_expired':'预览已过期，请重新核对。',
            'authorization_scope_mismatch':'资料或模型已变化，请重新核对。',
            'preflight_failed':'发送前检查未通过，请核对资料和模型。',
            'result_unknown':'未收到完整结果。请求可能已计费，不会自动重试。'}.get(code) or _error_text(code)


def _stale(row):
    if row['state'] not in ('authorized','dispatched'):
        return False
    elapsed=datetime.now(timezone.utc)-datetime.fromisoformat(row['approved_at'])
    return elapsed.total_seconds()>300


def _edit_plan(plan, stems=None):
    spec=plan['spec']
    _go('create',cid=plan['course_id'],ids=[d['id'] for d in plan['documents']],
        focus=spec['focus'],variants=spec['variants'] if stems is None else stems,defaults=spec)


def _title(title,actual,requested):
    return title if actual==requested else title.rsplit(' · ',1)[0]+f' · 已保留 {actual}/{requested} 题'


def _go(view, **kwargs):
    st.session_state.study_exam = dict(view=view, **kwargs)
    st.rerun()


def workspace(base,cid,load_documents):
    state = st.session_state.get('study_exam',{})
    if state.get('cid') != cid:
        state = {}
        st.session_state.pop('study_exam',None)
    service = _service(base)
    if not state:
        return False
    from luojia.pages.study_home import reset
    with st.container(horizontal=True):
        if st.button('学习首页',icon=':material/arrow_back:',type='tertiary',key='study_exam_home'):
            reset()
            st.rerun()
        if st.session_state.get('study_tutor_run') and st.button('返回本课',icon=':material/school:',key='study_to_lesson'):
            st.session_state.pop('study_exam',None)
            st.session_state.update(study_home_view='tutor',study_step=1)
            st.rerun()
        if state['view']!='create' and st.button('AI 出卷',icon=':material/quiz:'):
            _go('create',cid=cid)
        if state['view']!='library' and st.button('我的试卷',icon=':material/assignment:'):
            _go('library',cid=cid)
    try:
        if state['view']=='create':
            _create(service,cid,state,load_documents)
        elif state['view']=='preview':
            _preview(service,cid,state['plan'])
        elif state['view']=='waiting':
            _waiting(service,cid,state['run'])
        elif state['view']=='library':
            st.subheader('我的试卷')
            library(service.db,cid)
        else:
            quiz = StudyPractice(service,cid,state['run'])
            paper_view(quiz,'study_exam_'+state['run'])
    except (ValueError, LearningError) as exc:
        st.warning(_error(str(exc)) if str(exc) in ('exam_expired','exam_invalid','authorization_scope_mismatch') else str(exc))
    except (KeyError,sqlite3.Error):
        st.warning('暂时无法读取试卷，请返回学习页重新打开。')
    return True


def _create(service,cid,state,load_documents):
    st.subheader('AI 出卷')
    defaults=state.get('defaults',{})
    focus=st.text_input('出卷主题（必填）',value=state.get('focus',''),max_chars=300,
                        key='study_exam_focus',placeholder='例如，C 语言指针')
    instructions=st.text_area('命题要求（可选）',value=defaults.get('instructions',''),max_chars=2000,
        placeholder='例如，仿期末卷。选择题考指针运算和数组，简答题要求分析代码输出，最后一道编程题用指针交换两个变量。')
    goal_col,level_col=st.columns(2)
    goal=goal_col.selectbox('练习目的',GOALS,index=GOALS.index(defaults.get(
        'goal',GOALS[2 if state.get('variants') else 0])))
    level=level_col.selectbox('难度',LEVELS,index=LEVELS.index(defaults.get('level',LEVELS[1])))
    default_types=defaults.get('types',['single','single','blank','blank','short'])
    requested=st.multiselect('题型（按选择顺序排卷）',list(TYPES),default=list(dict.fromkeys(default_types)),
                             format_func=TYPES.get)
    st.caption('每类可填一个考点，或用 | 分隔逐题指定。例如两道单选可填「取地址 | 解引用」。')
    types,targets=[],[]
    invalid=''
    for kind in requested:
        left,right=st.columns([1,3])
        prior=[t for k,t in zip(default_types,defaults.get('targets',[])) if k==kind]
        if len(set(prior))==1:
            prior=prior[:1]
        n=left.number_input(TYPES[kind]+'题数',1,20,max(1,default_types.count(kind)),key='exam_count_'+kind)
        points=right.text_input(TYPES[kind]+'考点（可选）',value=' | '.join(prior),key='exam_point_'+kind,
                                placeholder='留空时按主题和命题要求出题')
        parts=[v.strip() for v in points.replace('｜','|').split('|')]
        if len(parts) not in (1,n) or any(len(t)>100 for t in parts):
            invalid=f'{TYPES[kind]}请填一个考点或按 {n} 题分别填写，每个考点最多 100 字。'
        types.extend([kind]*n)
        targets.extend(parts*n if len(parts)==1 else parts)
    if not 1<=len(types)<=20:
        invalid='每套试卷合计可出 1 至 20 题，请调整题型或数量。'
    if invalid:
        st.warning(invalid)
    st.markdown('#### 参考资料')
    docs={d['id']:d['filename'] for d in load_documents(service.db,cid)}
    selected=[]
    if docs:
        selected=st.multiselect('当前空间的资料（可选）',list(docs),
            default=[i for i in (state.get('ids') or []) if i in docs],format_func=docs.get,
            placeholder='可选课件或往年试卷，留空时按主题出题',key='study_exam_files')
    extend=True
    if selected:
        extend=st.radio('命题依据',['参考资料，允许 AI 补充','仅依据资料'],horizontal=True,
                        index=0 if defaults.get('extend',True) else 1)=='参考资料，允许 AI 补充'
    else:
        st.caption('仅按主题与要求出卷，使用模型知识，不发送资料。')
    variants=state.get('variants',[]) if set(selected)==set(state.get('ids') or []) else []
    if variants:
        if defaults:
            if not st.checkbox(f'参考原卷 {len(variants)} 道题的题干，避免重复',value=True):
                variants=[]
        else:
            st.caption(f'将参考 {len(variants)} 道错题的题干出变式题，不发送作答记录。')
    suggested=service.weak_concepts(cid,selected) if 0<len(selected)<=40 else []
    if suggested:
        st.caption('建议巩固 · '+'、'.join(suggested))
        def use_weak():
            st.session_state.study_exam_focus='、'.join(suggested)[:300]
        st.button('使用推荐知识点',key='study_exam_weak',on_click=use_weak)
    st.caption(f'共 {len(types)} 题 · 试卷和答案将自动保存到成果库，答案默认隐藏。')
    if st.button('准备试卷',type='primary',disabled=bool(invalid)):
        if not focus.strip():
            st.warning('请先填写出卷主题，例如「指针」。')
            return
        plan=service.prepare_paper(cid,selected,types,level,goal,focus,extend,variants,
                                   targets=targets,instructions=instructions)
        _go('preview',cid=cid,plan=plan)


def _consent(plan):
    cfg = plan['config']
    st.text(f"{cfg['provider']} · {cfg['model']} · {cfg['endpoint']}")
    if cfg['provider']=='ollama':
        st.caption('请求发往本机 Ollama。请确认所选模型在本地运行。')
    else:
        st.caption('调用云端模型可能收费，实际费用由供应商结算。本次授权只执行一次。')
    with st.popover('查看完整发送内容'):
        for message in plan['payload']['messages']:
            st.text(message['content'])


def _preview(service,cid,plan):
    from luojia.pages.background import launch
    spec = plan['spec']
    st.subheader('核对这次出卷')
    st.text('出卷主题 · '+spec['focus'])
    if spec.get('instructions'):
        st.text(spec['instructions'])
    st.caption(f"{spec['goal']} · {spec['level']} · 共 {len(spec['types'])} 题")
    for kind in dict.fromkeys(spec['types']):
        points=[t for k,t in zip(spec['types'],spec['targets']) if k==kind]
        st.text(f"{TYPES[kind]} × {len(points)}"+(' · '+' / '.join(t or '按主题' for t in points) if any(points) else ''))
    import json
    sources=json.loads(plan['payload']['messages'][1]['content'])['sources']
    used={source['document_id'] for source in sources.values()}
    if used:
        st.text('参考资料 · '+'、'.join(d['filename'] for d in plan['documents'] if d['id'] in used))
        st.caption(f"共 {len(sources)} 段相关原文 · "+('允许 AI 补充并标注' if spec['extend'] else '仅依据资料'))
    else:
        st.info(('没有匹配到相关段落。' if plan['documents'] else '')+'仅使用模型知识，不发送文件内容。')
    if spec['variants']:
        st.caption(f"另发送 {len(spec['variants'])} 道旧题的题干，不发送作答记录。")
    _consent(plan)
    with st.container(horizontal=True):
        if st.button('同意发送并生成试卷',type='primary',key='study_send_'+plan['plan_hash']):
            rid = service.authorize(plan,request_key='paper-'+plan['plan_hash'],confirmed=True)
            def run():
                return asyncio.run(service.execute(rid,timeout=180))['state']
            launch(service.db,'exam',cid,'AI 出卷 · '+plan['title'],rid,run)
            _go('waiting',cid=cid,run=rid)
        if st.button('取消'):
            _edit_plan(plan)


@st.fragment(run_every='3s')
def _waiting(service,cid,rid):
    run = service.get(rid)
    if run['plan']['course_id']!=cid or run['plan']['prompt_version']!=EXAM:
        st.warning('请切换回原资料空间。')
        return
    job = next((j for j in st.session_state.get('background_jobs',{}).values()
                if j['kind']=='exam' and j['key']==rid),None)
    service._check_documents([d['id'] for d in run['plan']['documents']],cid,allow_empty=True)
    interrupted=job and job['future'].done() and job['future'].exception()
    if run['state']=='completed':
        st.session_state.pop('study_exam_'+rid+'_done',None)
        _go('paper',cid=cid,run=rid)
    elif run['state'] in ('authorized','dispatched'):
        if interrupted or _stale(run):
            st.warning('任务可能已中断，尚未取得试卷。请核对用量，系统不会自动重发。')
        else:
            st.info('正在生成试卷。可以切换页面，完成后从任务中心或我的试卷打开。')
        if run['state']=='authorized' and st.button('取消尚未发送的请求'):
            service.cancel(rid)
            st.rerun()
    elif run['state']=='cancelled':
        st.caption('本次出卷已取消。')
    else:
        st.warning(_error(run['error_code']))
        st.caption('本次没有保存试卷，不会自动重发。已发送的请求可能产生费用。')
    if run['state'] in ('cancelled','unknown','failed') or _stale(run) or interrupted:
        if st.button('沿用设置重新出卷',key='retry_exam_'+rid):
            _edit_plan(run['plan'])

def _show_answer(quiz, item, given=None, feedback=None):
    n = item.ordinal
    raw = quiz.result['items'][n-1]
    cite = quiz.result['citations'][n-1]
    doc = next((d for d in quiz.plan['documents'] if d['id']==cite['document_id']),None)
    st.text(f'{n}. {item.stem}')
    for i,option in enumerate(item.options):
        st.text(f'{LETTERS[i]}. {option}')
    if given is not None:
        st.text('你的答案 · '+given)
    st.text('参考答案 · '+item.answer)
    if feedback:
        st.text(f"AI 参考分 {feedback['score']}/10 · {feedback['feedback']}")
    st.text('解析 · '+item.explanation)
    st.text('易错点 · '+raw['pitfall'])
    if doc is None:
        st.caption(item.concept+' · AI 补充，未引用资料')
        return
    st.caption(item.concept+' · '+doc['filename']+' · '+str(cite['locator'] or '正文')+
               (' · 拓展题，摘录仅支持相关知识点' if raw['extension'] else ''))
    st.text(cite['quote'])


def _save(quiz,key,pending,marks):
    verdicts = quiz.submit(pending['answers'], marks=marks)
    st.session_state[key+'_done'] = dict(pending, version=quiz.saved_version,
                                         verdicts={n:v['correct'] for n,v in verdicts.items()})
    st.session_state.pop(key+'_pending',None)
    st.rerun()


def _review(quiz,key,pending):
    service = _service(quiz.service)
    answers = pending['answers']
    subjective = [q for q,_ in quiz.questions if q.kind=='short' and q.ordinal in answers]
    if pending.get('grading'):
        from luojia.pages.study_jobs import wait_grade
        wait_grade(service,quiz.cid,pending)
        return
    st.subheader('核对主观题')
    st.caption('可直接对照参考答案自评。选择 AI 批改时只发送主观题、参考答案、解析、对应摘录和你的作答。')
    if st.button('返回重新作答',key=key+'_discard'):
        st.session_state.pop(key+'_pending',None)
        st.rerun()
    if 'grades' not in pending and not pending.get('manual'):
        if 'plan' not in pending:
            if st.button('请 AI 批改',key=key+'_ask'):
                pending['plan'] = service.prepare_grading(quiz.cid,quiz.run_id,answers)
                st.rerun()
        else:
            plan = pending['plan']
            _consent(plan)
            with st.container(horizontal=True):
                if st.button('同意发送并批改',key=key+'_grade_'+plan['plan_hash'],type='primary'):
                    rid = service.authorize(plan,request_key='grade-'+plan['plan_hash'],confirmed=True)
                    from luojia.pages.study_jobs import start
                    pending.pop('plan')
                    pending['grading']=rid
                    start(service,rid,inline=True)
                if st.button('取消发送',key=key+'_cancel_grade'):
                    pending.pop('plan')
                    st.rerun()
    if pending.get('error'):
        st.warning(pending['error'])
    if pending.get('grades'):
        st.caption('AI 评分仅供参考，暂以 6 分为达标线。可逐题修改认定，保存后更新错题和复习安排。')
    marks = {}
    for item in subjective:
        n = item.ordinal
        feedback = pending.get('grades',{}).get(str(n))
        with st.container(border=True):
            _show_answer(quiz,item,answers[n],feedback)
            marks[n] = st.radio('这次作答', [True,False], format_func=lambda v:'已掌握' if v else '需要复习',
                                index=(0 if feedback['score']>=6 else 1) if feedback else None,
                                horizontal=True,key=f'{key}_mark_{quiz.version}_{n}_{bool(feedback)}')
    if st.button('确认并保存成绩',key=key+'_save',type='primary',disabled=None in marks.values()):
        _save(quiz,key,pending,marks)


def _question(quiz,item,key):
    raw = quiz.result['items'][item.ordinal-1]
    st.caption(TYPES[raw['type']]+(' · AI 补充' if raw['extension'] else ''))
    st.text(f'{item.ordinal}. {item.stem}')
    label = f'第 {item.ordinal} 题答案'
    options = list(LETTERS[:len(item.options)])
    def describe(letter):
        option = item.options[LETTERS.index(letter)]
        return letter+' · '+option.replace('\\','\\\\').replace('[','\\[').replace(']','\\]')
    kwargs = dict(key=key,label_visibility='collapsed')
    if item.kind=='single':
        return st.radio(label,options,index=None,format_func=describe,**kwargs)
    if item.kind=='multi':
        picks = [letter for letter in options if st.checkbox(describe(letter),key=key+letter)]
        return ''.join(picks)
    widget = st.text_area if item.kind=='short' else st.text_input
    return widget(label,max_chars=2000,placeholder='在这里作答',**kwargs)


def library(db,cid):
    """A single local copy shared by study and the results library."""
    from luojia.pages.spaces import enter
    if not cid:
        st.info('请先在左侧选择资料空间。')
        return
    service=ExamService(db)
    rows=service.papers(cid) if service.available() else []
    if not rows:
        st.info('当前空间还没有试卷。请到智能学习选择「AI 出卷」。')
        return
    for row in rows:
        rid=row['run_id']
        title=_title(row['title'],row['actual'],row['requested'])
        if st.button(title+' · '+ResearchNotes.display_time(row['approved_at']),
                     key='study_exam_open_'+rid,icon=':material/description:'):
            enter(cid,'study')
            st.session_state.pop('study_history_space',None)
            st.session_state.pop('study_exam_'+rid+'_done',None)
            _go('paper',cid=cid,run=rid)


def _word(quiz, *, answers=False):
    from docx import Document
    from docx.shared import Pt
    from docx.oxml.ns import qn
    from io import BytesIO
    import re
    def clean(value):
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', value)
    doc=Document()
    style=doc.styles['Normal']
    style.font.size=Pt(11)
    style.font.name='Calibri'
    style.element.rPr.rFonts.set(qn('w:eastAsia'),'宋体')
    title=_title(quiz.plan['title'],len(quiz.questions),len(quiz.plan['spec']['types']))
    doc.add_heading(clean(title),0)
    doc.add_paragraph('参考答案与解析 · 教师用' if answers else '姓名 __________________    班级 __________________')
    for item,_ in quiz.questions:
        raw=quiz.result['items'][item.ordinal-1]
        doc.add_paragraph(clean(f'{item.ordinal}. 【{TYPES[raw["type"]]}】{item.stem}'))
        if answers:
            answer=item.answer
            if item.options:
                answer='、'.join(c+' · '+item.options[LETTERS.index(c)] for c in item.answer)
            doc.add_paragraph(clean('参考答案　'+answer))
            doc.add_paragraph(clean('解析　'+item.explanation))
            doc.add_paragraph(clean('易错点　'+raw['pitfall']))
            if raw['extension']:
                doc.add_paragraph('含 AI 补充，请核对后使用。')
        else:
            for i,option in enumerate(item.options):
                doc.add_paragraph(clean(f'{LETTERS[i]}. {option}'))
            if item.kind=='short':
                doc.add_paragraph('\n\n\n')
    buffer=BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


@st.dialog('参考答案与解析',width='large')
def _answers(quiz,key):
    quiz._check_scope()
    st.caption('查看答案不会提交试卷，也不会改变成绩。AI 生成内容请在教学使用前核对。')
    st.download_button('下载教师答案（Word）',data=_word(quiz,answers=True),file_name='教师答案.docx',
                       key=key+'_doc_answers',on_click='ignore')
    for item,_ in quiz.questions:
        with st.container(border=True):
            _show_answer(quiz,item)


@st.fragment
def _paper_tools(quiz,key):
    with st.container(horizontal=True):
        st.download_button('下载学生卷（Word）',data=_word(quiz),file_name='学生试卷.docx',
                           key=key+'_doc_paper',on_click='ignore')
        if st.button('查看答案与解析',key=key+'_reveal',icon=':material/key:'):
            _answers(quiz,key)
        if st.button('按此卷再出一套',key=key+'_reuse'):
            _edit_plan(quiz.plan,[item.stem for item,_ in quiz.questions])


def paper_view(quiz,key):
    spec = quiz.plan['spec']
    st.subheader(_title(quiz.plan['title'],len(quiz.questions),len(spec['types'])),anchor=False)
    _paper_tools(quiz,key)
    if quiz.result.get('skipped'):
        reasons=list(dict.fromkeys(_error(i['reason']) for i in quiz.result['skipped']))
        st.warning(f"已跳过 {len(quiz.result['skipped'])} 道未通过检查的题，仅对保留的题目计分。"+' '.join(reasons))
        for skipped in quiz.result['skipped']:
            original=skipped['number']
            target=(spec.get('targets') or ['']*len(spec['types']))[original-1]
            st.caption(f"原第 {original} 题 · {TYPES[spec['types'][original-1]]}"+(' · '+target if target else '')+' · '+_error(skipped['reason']))
    wrong = quiz.select('错题')
    st.caption(f"{spec['level']} · 已练 {len(quiz.progress)}/{len(quiz.questions)} · 错题 {len(wrong)} · 到期复习 {len(quiz.select('到期复习'))} · 已保存至成果库")
    if wrong and st.button('根据错题出变式卷',key=key+'_variants'):
        _go('create',cid=quiz.cid,ids=[d['id'] for d in quiz.plan['documents']],
            focus='、'.join(dict.fromkeys(q.concept for q,_ in wrong))[:300],
            variants=[q.stem for q,_ in wrong])
    done = st.session_state.get(key+'_done',{})
    if done.get('version')==quiz.version:
        results = done['verdicts']
        st.subheader(f'答对 {sum(results.values())} / {len(results)} 题')
        if done['skipped']:
            st.caption(f"跳过 {done['skipped']} 题，未计分。")
        if st.button('继续练习',key=key+'_again',type='primary'):
            st.session_state.pop(key+'_done')
            st.session_state[key+'_range']='错题' if wrong else '未做' if quiz.select('未做') else '全部'
            st.rerun()
        for n,ok in results.items():
            with st.container(border=True):
                st.write('答对了' if ok else '需要复习')
                _show_answer(quiz,quiz.questions[n-1][0],done['answers'][n],done.get('grades',{}).get(str(n)))
        return
    pending = st.session_state.get(key+'_pending',{})
    if pending.get('version')==quiz.version:
        _review(quiz,key,pending)
        return
    mode = st.segmented_control('练习范围',['全部','未做','错题','到期复习','上次作答','批改记录'],
                                default='全部',key=key+'_range') or '全部'
    if mode=='批改记录':
        records = _service(quiz.service).feedback(quiz.cid,quiz.run_id)
        if not records:
            st.info('还没有 AI 批改记录。可在提交主观题后选择批改。')
        for run in records:
            st.caption(ResearchNotes.display_time(run['approved_at'])+' · '+run['plan']['config']['model'])
            for task in run['plan']['spec']['tasks']:
                n = task['number']
                with st.container(border=True):
                    _show_answer(quiz,quiz.questions[n-1][0],task['response'],run['result']['grades'][str(n)])
        return
    if mode=='上次作答':
        if not quiz.progress:
            st.info('提交后可在这里查看答案和解析。')
        for n, entry in quiz.progress.items():
            with st.container(border=True):
                st.text(('上次答对' if entry['history'][-1] else '待订正')+
                        f" · 掌握度 {entry['score']:.0%} · 建议复习 "+entry['due'].astimezone().strftime('%Y-%m-%d %H:%M'))
                _show_answer(quiz,quiz.questions[n-1][0],entry['given'])
        return
    group = quiz.select(mode)
    if not group:
        st.info('当前没有这类题目，可以切回全部。')
        return
    st.caption('客观题本机判分，填空按原词核对。主观题可自评或单独授权批改。切换页面前请先提交。')
    prefix = f'{key}_{mode}_{quiz.version}'
    with st.form(prefix):
        answers = {}
        for item,_ in group:
            with st.container(border=True):
                value = _question(quiz,item,prefix+'_'+str(item.ordinal))
                if value and value.strip():
                    answers[item.ordinal]=value.strip()
        if st.form_submit_button('提交试卷',type='primary'):
            if not answers:
                st.warning('请至少回答一道题。')
                return
            pending = dict(answers=answers,version=quiz.version,skipped=len(group)-len(answers))
            if any(quiz.questions[n-1][0].kind=='short' for n in answers):
                st.session_state[key+'_pending']=pending
                st.rerun()
            _save(quiz,key,pending,{})
