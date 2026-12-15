"""Folder-first presentation of verified proposals; edits require fresh preview."""
import streamlit as st


def render_groups(planner,batch,rows,paths):
    groups,conflicts=planner.group_folders(rows)
    selected=[];edits={};invalid=False
    document_ids=set(planner.daily.state(batch)['document_ids'])
    covered={r['document_id'] for g in groups for r in g['members']}
    held=document_ids-covered
    if held:
        st.info(str(len(held))+'份资料暂不移动；可以切换到“逐份调整”查看。')
        with st.expander('暂不移动的资料'):
            for did in sorted(held):
                name=planner.db.scalar('SELECT filename FROM documents WHERE id=?',(did,),'已移除的资料')
                st.write(name+('：建议有分歧，请选择一个位置' if did in conflicts else '：没有可用的文件夹建议，或已处理'))
    st.caption('相同文件夹的建议合在一起。名称不同的文件夹由你决定是否合并。')
    for group in groups:
        members={r['document_id']:r for r in group['members']};key=batch+group['key']
        label=planner.workspace.describe(group['members'][0]).replace('新建分类：','新建文件夹：').replace('移动到：','')
        with st.container(border=True):
            st.text(label)
            labels={did:planner.db.scalar('SELECT filename FROM documents WHERE id=?',(did,),'已移除的资料') for did in members}
            with st.expander('查看或取消资料（'+str(len(members))+'份）'):
                docs=st.multiselect('放入这些资料',list(members),default=list(members),format_func=labels.get,key='classify_group_docs_'+key)
            st.caption('已选 '+str(len(docs))+' 份')
            payload=None
            with st.expander('改名或换个位置'):
                mode=st.radio('这组资料放到哪里',['按建议','选择已有文件夹','新建文件夹'],key='classify_group_mode_'+key)
                if mode=='选择已有文件夹':
                    if paths:
                        folder=st.selectbox('选择文件夹',list(paths),format_func=paths.get,key='classify_group_existing_'+key)
                        payload={'folder_id':folder}
                    elif docs:st.caption('还没有已有文件夹，请选择新建。');invalid=True
                elif mode=='新建文件夹':
                    name=st.text_input('文件夹名称',value=group['payload'].get('name',''),max_chars=100,key='classify_group_name_'+key)
                    parent=st.selectbox('放在哪个文件夹里面',[None,*paths],format_func=lambda i:'最外层' if i is None else paths[i],key='classify_group_parent_'+key)
                    payload={'name':name,'parent_id':parent}
                    if docs and not name.strip():st.caption('请填写文件夹名称。');invalid=True
            for did in docs:
                sid=members[did]['suggestion_id'];selected.append(sid)
                if payload is not None:edits[sid]=payload
            if docs and payload is not None:
                st.caption('整组改为：'+planner.workspace.describe(group['members'][0],payload=payload).replace('新建分类：','新建文件夹：').replace('移动到：',''))
    if groups:
        with st.expander('标签（可选）'):
            if st.checkbox('同时添加所选资料的推荐标签',key='classify_group_tags_'+batch):
                chosen={r['document_id'] for g in groups for r in g['members'] if r['suggestion_id'] in selected}
                seen=set()
                for row in rows:
                    identity=(row['document_id'],row['payload'])
                    if row['kind']=='tag' and row['document_id'] in chosen and identity not in seen:
                        selected.append(row['suggestion_id']);seen.add(identity)
                st.caption('下一步会列出将添加的标签，确认后才应用。')
    return selected,edits,invalid
