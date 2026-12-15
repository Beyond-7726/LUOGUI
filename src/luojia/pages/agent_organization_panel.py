"""Host-only confirmation panel for Agent organization proposals."""
import streamlit as st

from luojia.agent_organization import AgentOrganization
from luojia.organization import OrganizationError


def render(db, session_id, scope):
    from luojia.agent_organization import supports_management
    from luojia.model_configs import LLMConfigRepository
    key = f'agent_organize_{session_id}'
    if scope is None or scope.is_invalid or scope.document_ids is not None or not scope.course_ids:
        st.session_state.pop(key, None)
        return
    service = AgentOrganization(db, session_id, scope.course_ids)
    if supports_management(LLMConfigRepository(db).get_active()):
        st.toggle('允许 Agent 提出资料整理方案', key=key,
                  help='本机 Ollama 可读取当前课程的文件名、文件夹和标签，生成待确认方案。')
    else:
        st.session_state.pop(key, None)
    plans = service.plans()
    if not plans:
        return
    if message := st.session_state.pop(f'agent_org_flash_{session_id}', None):
        st.success(message)
    with st.expander('资料整理方案与操作历史', expanded=any(p['status']=='pending' for p in plans)):
        st.caption('方案需在30分钟内确认；资料或归属变化后，请重新生成预览。')
        folders = {f['id']:f['path'] for f in service.org.folder_tree()}
        tags = {t['id']:t['name'] for t in service.org.tags()}
        labels = {'pending':'待确认','applied':'已执行','undone':'已撤销','rejected':'已拒绝'}
        for plan in plans:
            identifier = plan['id']
            st.markdown(f"**{labels[plan['status']]} · {len(plan['before'])} 份资料**")
            rows = []
            for before, after in zip(plan['before'], plan['after']):
                rows.append({'资料':before['filename'],
                             '原文件夹':folders.get(before['folder_id'],'未归档'),
                             '目标文件夹':folders.get(after['folder_id'],'未归档'),
                             '原标签':'、'.join(tags.get(t,str(t)) for t in before['tag_ids']),
                             '目标标签':'、'.join(tags.get(t,str(t)) for t in after['tag_ids'])})
            st.dataframe(rows, hide_index=True, use_container_width=True)
            try:
                if plan['status']=='pending':
                    confirmed = st.checkbox('已核对以上变化，确认执行整批操作',key='org_confirm_'+identifier)
                    if st.button('执行此方案', key='org_apply_'+identifier, disabled=not confirmed):
                        result = service.apply(identifier,confirmed=confirmed)
                        st.session_state[f'agent_org_flash_{session_id}'] = '整批方案已执行，可在下方撤销。' if result['operation_id'] else '资料已经符合方案，无需变更。'
                        st.rerun()
                    if st.button('拒绝此方案',key='org_reject_'+identifier):
                        service.reject(identifier)
                        st.rerun()
                elif plan['status']=='applied' and plan['operation_id']:
                    confirmed = st.checkbox('确认撤销此批组织变更',key='org_undo_confirm_'+identifier)
                    if st.button('撤销此方案',key='org_undo_'+identifier,disabled=not confirmed):
                        service.undo(identifier,confirmed=confirmed)
                        st.session_state[f'agent_org_flash_{session_id}'] = '此批组织变更已撤销。'
                        st.rerun()
            except OrganizationError as exc:
                st.error(str(exc))