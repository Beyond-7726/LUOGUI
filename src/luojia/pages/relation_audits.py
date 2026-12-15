"""User-started, bounded, resumable source observations for the visible page."""
from uuid import uuid4
import streamlit as st
from luojia.relation_audits import RelationAudits,LABELS
from luojia.research_notes import ResearchNotes
from luojia.saved_searches import canonical,digest

STATES={'open':'未完成','completed':'已完成','cancelled':'已停止'}


def render(repo,rows):
    service=RelationAudits(repo.db)
    st.caption('检查本页选中的联系；不会调用模型、改写证据或自动归档。每组最多5条，较慢时检查完当前联系后暂停，可稍后继续。')
    if not service.available():
        st.info('首次启用检查记录会先备份数据库。打开此面板不会扫描原文。')
        if st.button('启用批量检查记录',key='audit_enable'):
            service.enable(confirmed=True);st.rerun()
        return
    by_id={r['relation_id']:r for r in rows}
    selection_key=digest(canonical([(r['relation_id'],r['revision_id']) for r in rows]))[:16]
    selected=st.multiselect('本次检查的联系（最多25条）',list(by_id),default=list(by_id),format_func=lambda rid:by_id[rid]['payload']['title'],key='audit_scope_'+selection_key,placeholder='请选择，可多选')
    if st.button('开始检查所选联系',key='audit_start',disabled=not selected):
        scope=[dict(relation_id=rid,revision_id=by_id[rid]['revision_id']) for rid in selected]
        rid=service.start(scope,request_key=uuid4().hex)
        st.session_state.audit_view=rid;service.step(rid);st.rerun()
    cid=st.session_state.get('active_space')
    runs=service.recent(course_id=cid)
    if not runs:st.caption('尚无检查记录。');return
    labels={r['run_id']:ResearchNotes.display_time(r['created_at'])+' · '+STATES[r['state']] for r in runs}
    current=st.session_state.get('audit_view')
    if current and current not in labels and service.recent(course_id=cid,run_id=current):
        old=service.get(current);labels[current]=ResearchNotes.display_time(old['created_at'])+' · '+STATES[old['state']]
    history_key='audit_history_'+digest(canonical(list(labels.items())))[:20]
    identifiers=list(labels)
    if st.session_state.get(history_key) not in labels:st.session_state.pop(history_key,None)
    identifier=st.selectbox('检查历史（最近20次及当前查看项）',identifiers,index=identifiers.index(current) if current in identifiers else 0,format_func=labels.get,key=history_key)
    if identifier is None:st.info('请选择一条检查记录。');return
    st.session_state.audit_view=identifier
    run=service.get(identifier)
    st.write(f"{STATES[run['state']]} · 已检查 {len(run['results'])}/{len(run['scope'])} 条")
    st.progress(len(run['results'])/len(run['scope']))
    st.caption('以下是所示时间的历史观察，不代表文件现在或今后仍然有效。')
    if run['state']=='open':
        a,b=st.columns(2)
        if a.button('继续检查（最多5条）',key='audit_continue'):
            service.step(identifier);st.rerun()
        if b.button('停止本次检查',key='audit_cancel'):
            service.cancel(identifier);st.rerun()
    counts={k:sum(r['status']==k for r in run['results']) for k in LABELS}
    st.write(' · '.join(LABELS[k]+' '+str(v) for k,v in counts.items()))
    problems_only=st.checkbox('只看需处理的检查结果',key='audit_problems')
    for result in run['results']:
        if problems_only and result['status']=='passed':continue
        latest=repo.db.query_one('SELECT revision_id FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 1',(result['relation_id'],))
        changed=not latest or latest[0]!=result['revision_id']
        st.markdown('**'+result['title']+'**')
        st.caption(ResearchNotes.display_time(result['checked_at'])+' · '+LABELS[result['status']]+(' · 联系已有新版，需重新检查' if changed else ''))
        for check in result['checks']:
            st.write(check['filename']+'：'+check['reason'])
        if not result['checks']:st.write(result['reason'])
        if st.button('打开联系',key='audit_open_'+identifier+'_'+result['relation_id']):
            st.session_state.relations_target=result['relation_id'];st.rerun()
    st.download_button('导出检查报告',service.markdown(identifier),file_name='knowledge-relations-check-'+identifier[:8]+'.md',mime='text/markdown',key='audit_export')


def summary(repo,record):
    result=RelationAudits(repo.db).latest_for(record)
    if result:
        st.caption('上次检查 '+ResearchNotes.display_time(result['checked_at'])+'：'+LABELS[result['status']]+('；联系已有新版，请重新检查' if result['record_updated'] else '（仅当时结果）'))
