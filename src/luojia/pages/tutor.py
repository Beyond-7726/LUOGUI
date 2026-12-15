"""A paced learning path, independent of the material analysis form."""
import json
import sqlite3
import streamlit as st

from luojia.domains.learning.tutor import TutorService, LEVELS, MODES
from luojia.pages.exam import _consent, _go, _error
from luojia.pages.study_jobs import start
from luojia.research_notes import ResearchNotes


def _label(text):
    return text.replace('[','［').replace(']','］')


def render(base,cid,load_documents):
    service=TutorService(base.db,transport=base.transport,credential_loader=base.loader)
    try:
        preview=st.session_state.get('study_tutor_preview')
        rid=st.session_state.get('study_tutor_run')
        if preview and preview['course_id']==cid:
            _preview(service,preview)
        elif rid:
            _read(service,cid,rid)
        else:
            _new(service,cid,load_documents)
    except ValueError as exc:
        st.warning(_error(str(exc)) if str(exc) in ('exam_expired','authorization_scope_mismatch','provider_protocol_failed') else str(exc))
    except (KeyError,sqlite3.Error):
        st.warning('暂时不能读取这条学习记录，请返回首页后重试。')


def _new(service,cid,load_documents):
    st.subheader('AI 导师')
    goal=st.text_input('你想学什么？',max_chars=300,key='study_tutor_goal',
                       placeholder='例如，两周学会 C 语言指针，重点练习函数传参')
    left,middle,right=st.columns([2,2,1])
    mode=left.selectbox('学习方式',MODES,key='study_tutor_mode')
    level=middle.selectbox('当前基础',LEVELS,key='study_tutor_level')
    days=right.number_input('计划天数',1,30,7,key='study_tutor_days')
    ids=[]
    if mode!='自由学习':
        docs={d['id']:d['filename'] for d in load_documents(service.db,cid) if d['reading']}
        if docs:
            ids=st.multiselect('参考资料',list(docs),format_func=docs.get,key='study_tutor_docs',
                placeholder='仅使用选中的资料。留空时使用模型知识。' if mode=='混合学习' else '请选择有正文的资料')
        elif mode=='资料优先':
            st.info('当前空间没有可读资料，可以先选择自由学习。')
    if ids:
        st.caption('只发送所选资料中的匹配段落。'+('每课都必须附原文。' if mode=='资料优先' else '没有匹配时使用模型知识。'))
    else:
        st.caption('无需上传课件，按目标生成讲解、例题与自测。不会自动发送你的资料。')
    if st.button('制定学习计划',key='study_tutor_prepare',type='primary',
                 disabled=not goal.strip() or (mode=='资料优先' and not ids)):
        st.session_state.study_tutor_preview=service.prepare_course(cid,goal,days,level,mode,ids)
        st.rerun()
    courses=service.courses(cid)
    if courses:
        st.markdown('#### 继续学习')
    for row in courses:
        rid=row['run_id']
        done=service.progress(cid,rid).bit_count()
        left,right=st.columns([4,1],vertical_alignment='center')
        left.text(row['title'])
        left.caption(f"已读 {done}/{row['total']} 课 · "+ResearchNotes.display_time(row['approved_at']))
        if right.button('继续学习',key='study_continue_'+rid):
            st.session_state.study_tutor_run=rid
            st.rerun()


def _preview(service,plan):
    spec=plan['spec']
    st.subheader(_label(plan['title']),anchor=False)
    st.text(f"{spec['days']} 天 · {spec['count']} 课 · {spec['level']} · {spec['mode']}")
    if spec['revisit']:
        st.text('换个讲法 · '+spec['revisit'])
    refs=json.loads(plan['payload']['messages'][1]['content'])['sources']
    ids={r['document_id'] for r in refs.values()}
    if refs:
        st.text(f"会发送 {len(refs)} 段原文 · "+'、'.join(d['filename'] for d in plan['documents'] if d['id'] in ids))
    else:
        st.info(('没有匹配段落。' if plan['documents'] else '')+('使用模型知识，并发送上方旧例。' if spec['revisit'] else '使用模型知识，不发送文件内容。'))
    _consent(plan)
    with st.container(horizontal=True):
        if st.button('同意发送并开始学习',type='primary',key='study_tutor_send_'+plan['plan_hash']):
            rid=service.authorize(plan,request_key='tutor-'+plan['plan_hash'],confirmed=True)
            st.session_state.pop('study_tutor_preview')
            start(service,rid)
        if st.button('取消',key='study_tutor_cancel'):
            st.session_state.pop('study_tutor_preview')
            st.rerun()


def _read(service,cid,rid):
    run=service.course(cid,rid)
    lessons=run['result']['lessons']
    spec=run['plan']['spec']
    mask=service.progress(cid,rid)
    count=len(lessons)
    days=spec['days']
    scores=service.scores(cid)
    if st.button('我的学习计划',key='study_tutor_list',icon=':material/list:'):
        st.session_state.pop('study_tutor_run',None)
        st.rerun()
    st.subheader(_label(spec['goal']),anchor=False)
    st.progress(mask.bit_count()/count,text=f"{days} 天 · 已读 {mask.bit_count()}/{count} 课 · {spec['level']}")
    focus='study_tutor_stage_'+rid
    default=next((i for i in range(count) if not mask&(1<<i)),0)
    left,right=st.columns([1,2.2],gap='large')
    with left:
        st.markdown('#### 学习路径')
        for i,lesson in enumerate(lessons):
            first=i*days//count+1
            last=(i+1)*days//count
            day=f'第 {first} 天' if first==last else f'第 {first}–{last} 天'
            score=scores.get(lesson['concept'])
            st.caption(day+(' · 已读' if mask&(1<<i) else '')+(f' · 掌握度 {score[0]:.0%}' if score else ''))
            if st.button(_label(lesson['concept']),key=focus+'_'+str(i),width='stretch',
                         type='primary' if i==st.session_state.get(focus,default) else 'secondary'):
                st.session_state[focus]=i
                st.rerun()
    index=st.session_state.get(focus,default)
    item=lessons[index]
    concept=item['concept']
    score=scores.get(concept)
    ids=[d['id'] for d in run['plan']['documents']]
    with right:
        st.subheader(_label(concept),anchor=False)
        source=item['source']
        st.caption('AI 讲解 · 参考所选资料，请对照原文核实' if source else 'AI 讲解 · 模型知识')
        if score:
            st.caption(f'本空间同名考点 · {score[1]} 次作答 · 掌握度 {score[0]:.0%}')
            if score[2]:
                st.warning('最近两次没有答对。建议先换个例子理解，再做基础练习。')
        st.text(item['body'])
        st.markdown('#### 举个例子')
        st.text(item['example'])
        if source:
            doc=next(d for d in run['plan']['documents'] if d['id']==source['document_id'])
            with st.popover('查看参考原文'):
                st.text(doc['filename']+' · '+str(source['locator'] or '正文'))
                st.text(source['text'])
        with st.container(border=True):
            st.markdown('**先想一想**')
            st.text(item['question'])
            if st.toggle('查看参考思路',key=focus+'_answer_'+str(index)):
                st.text(item['answer'])
        with st.container(horizontal=True):
            if not mask&(1<<index) and st.button('读完本课',type='primary',key='study_tutor_read'):
                service.mark_read(cid,rid,index,True)
                st.session_state[focus]=next((j for j in range(index+1,count) if not mask&(1<<j)),
                    next((j for j in range(index) if not mask&(1<<j)),index))
                st.rerun()
            if st.button('练习本课',key='study_tutor_practice'):
                weak=score and (score[0]<.6 or score[2])
                defaults=dict(level='基础巩固' if weak else '综合挑战' if score and score[0]>=.85 else '理解提升',
                    types=['single','blank','short'],targets=[concept]*3,extend=spec['mode']!='资料优先',
                    instructions='每题的知识点名称请与指定考点完全一致。'+('从一个具体例子入手，分步骤检查基础理解。' if weak else '每道题采用不同的实际场景。'))
                _go('create',cid=cid,ids=ids,focus=concept,defaults=defaults)
            if st.button('换个讲法',key='study_tutor_again'):
                revisit='用更简单的类比拆解常见误区，旧例为 '+item['example'][:550]
                st.session_state.study_tutor_preview=service.prepare_course(cid,concept,1,LEVELS[0],spec['mode'],ids,revisit=revisit)
                st.rerun()
        if mask.bit_count()==count:
            st.success('全课已读完，可以做练习检验理解程度。')
