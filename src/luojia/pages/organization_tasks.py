"""Opt-in S6 offline task controls. No default DB, credentials or live transport."""
import asyncio
from uuid import uuid4

import streamlit as st


def render(workflow):
    from luojia.organization_workflow import OrganizationWorkflow
    if type(workflow) is not OrganizationWorkflow:
        st.error('离线任务面板不接受云端工作流；未创建或派发请求。')
        return
    st.markdown('<style>.st-key-s6_tasks summary,.st-key-s6_tasks summary *{background:var(--lj-surface)!important;color:var(--lj-ink)!important}</style>',unsafe_allow_html=True)
    with st.container(key='s6_tasks'),st.expander('S6 离线任务与用量',expanded=True):
        st.warning('HTTP fixture 模拟 Provider · 非真实模型输出 · 真实调用关闭。')
        grants=workflow.db.query('SELECT grant_id,snapshot,revoked_at FROM ai_org_grants ORDER BY grant_id')
        import json
        allowed=[g for g in grants if not g['revoked_at'] and json.loads(g['snapshot'])['transport']=='cloud']
        if allowed:
            grant_id=st.selectbox('离线测试授权',[g['grant_id'] for g in allowed],key='s6_grant')
            grant=workflow.tasks._grant(grant_id)
            st.caption('Provider '+grant['approval']['provider']+' · Model '+grant['approval']['model']+' · 仅内存HTTP fixture')
            doc=st.selectbox('待分析资料',[d[0] for d in grant['documents']],format_func=lambda i:workflow.db.scalar('SELECT filename FROM documents WHERE id=?',(i,)),key='s6_document')
            st.caption('用途：'+grant['purpose']+'；预算上限：'+grant['approval']['total_cost_limit_cny']+' 元（测试价格，非实测费用）。')
            if st.button('创建离线分析任务'):
                key=st.session_state.setdefault('s6_enqueue_key',uuid4().hex)
                try:
                    task=workflow.enqueue(grant_id=grant_id,document_id=doc,request_key=key)
                    st.session_state.s6_current_task=task;st.session_state.pop('s6_enqueue_key',None);st.success('已创建，尚未派发。')
                except ValueError as exc:st.error(str(exc))
            if st.button('撤销此离线授权'):
                workflow.tasks.revoke(grant_id);st.success('授权已撤销；不会派发新请求。')
        else:st.info('没有有效离线测试授权；不会自动授权或切换真实 Provider。')
        latest=workflow.db.query('SELECT task_id,state FROM ai_org_tasks ORDER BY rowid DESC LIMIT 100')
        if latest:
            states={r['task_id']:r['state'] for r in latest}
            restore=st.selectbox('恢复已有任务',[r['task_id'] for r in latest],format_func=lambda t:t+' · '+states[t],key='s6_restore')
            if st.button('查看该任务'):st.session_state.s6_current_task=restore
        task_id=st.session_state.get('s6_current_task')
        if task_id:
            task=workflow.tasks.task(task_id);st.caption('任务 '+task_id+' · '+task['state'])
            background=workflow.background_status(task_id)
            if background['running']:st.info('离线任务执行中；可以取消、撤销授权或刷新状态。')
            elif background['error']:st.error(background['error'])
            elif background['suggestion_ids']:
                if st.session_state.get('s6_applied_result')!=task_id:
                    st.session_state.aic_detail=background['suggestion_ids'][0]
                    st.session_state.s6_applied_result=task_id
                st.success('已验证并进入待审核，未修改正式组织数据。')
            if st.button('刷新任务状态'):st.rerun()
            if st.button('运行离线 HTTP fixture',disabled=task['state'] not in ('queued','completed')):
                try:
                    workflow.start(task_id);st.info('离线任务已启动，点击刷新查看结果。')
                except ValueError as exc:st.error(str(exc))
            if st.button('取消当前任务',disabled=task['state'] not in ('queued','dispatched')):
                workflow.tasks.cancel(task_id);st.success('已记录取消；已派发请求可能计费，未知用量继续占用预留。')
            if st.button('使用新尝试重试',disabled=task['state'] not in ('failed','cancelled','timed_out')):
                try:
                    call=workflow.db.query_one('SELECT state FROM ai_org_calls WHERE task_id=?',(task_id,))
                    if call and call['state'] in ('outcome_unknown','usage_unknown'):raise ValueError('prior_call_requires_reconciliation')
                    child=workflow.enqueue(grant_id=task['grant_id'],document_id=task['document_id'],request_key=uuid4().hex)
                    st.session_state.s6_current_task=child;st.success('新尝试已排队，仍受原授权预算限制。')
                except ValueError as exc:st.error(str(exc))
        rows=workflow.tasks_page(after=st.session_state.get('s6_task_cursor',0))
        st.caption('台账每页最多25条；费用来自fixture用量及测试价格，不是云端账单。')
        st.dataframe(rows,use_container_width=True)
        if len(rows)==25 and st.button('更多任务'):st.session_state.s6_task_cursor=rows[-1]['cursor'];st.rerun()
        if st.session_state.get('s6_task_cursor') and st.button('任务首页'):st.session_state.s6_task_cursor=0;st.rerun()
