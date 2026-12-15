"""Human-readable classification changes and explicit batch execution."""
import json
import streamlit as st
from luojia.classification_plan import ClassificationPlan
from luojia.research_notes import ResearchNotes


def render(daily):
    planner=ClassificationPlan(daily);batches=daily.batches()
    st.subheader('文件放在哪里')
    st.caption('选择合适的文件夹，再确认整理。原文件会保留。')
    if not batches:st.info('先选择资料运行一次AI整理，完成后在这里查看归类方案。');return
    ids=[b['id'] for b in batches]
    batch=st.selectbox('选择整理记录',ids,key='classify_batch',format_func=lambda i:'最近一次整理' if i==ids[0] else '较早记录 · '+ResearchNotes.display_time(batches[ids.index(i)]['approved_at']))
    rows=planner.candidates(batch);documents={r['document_id']:daily.db.scalar('SELECT filename FROM documents WHERE id=?',(r['document_id'],)) for r in rows}
    selected=[];edits={};invalid=False
    folder_paths={f['id']:f['path'] for f in planner.service.org.folder_tree()}
    layout=st.radio('怎么查看',['按文件夹查看','逐份调整'],horizontal=True,key='classify_layout')
    if layout=='按文件夹查看':
        from luojia.pages.classification_groups import render_groups
        selected,edits,invalid=render_groups(planner,batch,rows,folder_paths)
    else:
        for did,name in documents.items():
            with st.container(border=True):
                st.markdown('**'+name+'**')
                folders={};tags=[]
                for r in rows:
                    if r['document_id']!=did:continue
                    if r['kind']=='folder':folders.setdefault(json.dumps(json.loads(r['payload']),sort_keys=True),r)
                    else:tags.append(r)
                choices={r['suggestion_id']:r for r in folders.values()}
                if choices:
                    target=st.selectbox('放到哪个文件夹',[None,*choices],index=1 if len(choices)==1 else 0,key='classify_folder_'+batch+str(did),format_func=lambda i:'暂不移动' if i is None else planner.workspace.describe(choices[i]).replace('新建分类：','新建文件夹：').replace('移动到：',''))
                    if target:
                        selected.append(target)
                        with st.expander('改一下放置位置'):
                            mode=st.radio('如何调整',['按建议','选择已有文件夹','新建文件夹'],key='classify_edit_mode_'+target)
                            if mode=='选择已有文件夹':
                                if folder_paths:
                                    folder=st.selectbox('选择文件夹',list(folder_paths),format_func=folder_paths.get,key='classify_existing_'+target)
                                    edits[target]={'folder_id':folder}
                                else:st.info('还没有已有文件夹，可以选择新建。');invalid=True
                            elif mode=='新建文件夹':
                                original=json.loads(choices[target]['payload'])
                                name=st.text_input('文件夹名称',value=original.get('name',''),max_chars=100,key='classify_name_'+target)
                                parent=st.selectbox('放在哪个文件夹里面',[None,*folder_paths],format_func=lambda i:'最外层' if i is None else folder_paths[i],key='classify_parent_'+target)
                                edits[target]={'name':name,'parent_id':parent}
                                if not name.strip():st.caption('请填写文件夹名称。');invalid=True
                        if target in edits:
                            st.caption('你改为：'+planner.workspace.describe(choices[target],payload=edits[target]).replace('新建分类：','新建文件夹：').replace('移动到：',''))
                        with st.expander('AI原来的建议' if target in edits else '为什么这样放'):
                            st.write(choices[target]['reason'])
                    if len(choices)>1:st.caption('AI对这份资料有不同归类意见，请选择一个位置。')
                unique={}
                for r in tags:unique.setdefault(json.dumps(json.loads(r['payload']),sort_keys=True),r)
                if unique:
                    choices={r['suggestion_id']:r for r in unique.values()}
                    with st.expander('标签（可选）'):
                        selected.extend(st.multiselect('用于查找的标签',list(choices),default=list(choices),key='classify_tags_'+batch+str(did),format_func=lambda i:planner.workspace.describe(choices[i]).replace('新建分类：','新建文件夹：').replace('移动到：',''),placeholder='选择标签'))
    if len(selected)>100:
        st.warning('这次调整较多，请减少所选资料或标签，分几次整理。');invalid=True
    signature=json.dumps([batch,selected,edits],sort_keys=True)
    if signature!=st.session_state.get('classify_selection'):
        st.session_state.classify_selection=signature;st.session_state.pop('classify_preview',None)
    if not rows:st.info('当前记录没有待采用的归类建议。已采用的分类可在资料库查看。')
    if st.button('下一步：查看变化',disabled=not selected or invalid,key='classify_preview_button'):
        try:st.session_state.classify_preview=planner.preview(batch,selected,edits=edits)
        except ValueError as exc:st.error(str(exc))
    plan=st.session_state.get('classify_preview')
    if plan:
        polling=planner.busy()
        @st.fragment(run_every='2s' if polling else None)
        def confirmation():
            _confirmation(planner,plan,polling=polling)
        confirmation()
    if st.session_state.pop('classify_done',False):st.success('资料库已按方案整理。现在可以按分类和标签查找资料。')
    receipt=st.session_state.get('classify_receipt')
    if receipt:
        record=next((r for r in planner.history(100) if r['request_key']==receipt),None)
        if record:
            from luojia.workspace_navigation import show_reading
            completed_ids=[d['document_id'] for d in record['documents']]
            destinations={planner.service.org.document_state(i)['folder_id'] for i in completed_ids}
            for destination in sorted(i for i in destinations if i in folder_paths):
                if st.button('打开文件夹：'+folder_paths[destination],key='classify_read_folder_'+str(destination)):
                    from luojia.workspace_navigation import show_library_folder
                    show_library_folder(st.session_state,daily.db,destination,document_ids=completed_ids);st.rerun()
            if 0<len(completed_ids)<=50 and st.button('阅读这次整理的资料',key='classify_read_documents'):
                show_reading(st.session_state,document_ids=completed_ids);st.rerun()
        if st.button('撤销这次整理',key='classify_undo'):
            planner.undo(receipt);st.session_state.pop('classify_receipt',None);st.success('已恢复整理前的归属和标签。')
    with st.expander('以前的整理记录'):
        history=planner.history()
        if not history:st.caption('还没有执行过的整理。')
        else:
            records={r['request_key']:r for r in history}
            states={'completed':'已完成','undone':'已撤销','partial':'部分已撤销','no_changes':'没有实际变化','unavailable':'记录需核对'}
            key=st.selectbox('选择一次整理',list(records),format_func=lambda k:ResearchNotes.display_time(records[k]['created_at'])+' · '+str(len(records[k]['documents']))+'份资料 · '+states[records[k]['state']],key='classify_history')
            record=records[key]
            st.write('、'.join(d['filename'] for d in record['documents']) or '相关资料已移除')
            if record['state']=='completed':
                consent=st.checkbox('恢复这次整理前的文件夹和标签',key='classify_history_consent_'+key)
                if st.button('撤销所选整理',disabled=not consent,key='classify_history_undo'):
                    try:
                        planner.undo(key);st.session_state.pop('classify_receipt',None);st.session_state.classify_history_done=True;st.rerun()
                    except ValueError as exc:st.error('未撤销：'+str(exc))
            elif record['state']=='partial':st.caption('其中一些调整已经单独撤销，请在资料库中核对。')
        if st.session_state.pop('classify_history_done',False):st.success('所选整理已撤销。')
    if st.button('去资料库查看',key='classify_open_library'):
        st.session_state.page='organization';st.rerun()


def _confirmation(planner,plan,*,polling=False):
    busy=planner.busy()
    if polling and not busy:st.rerun()
    st.markdown('### 确认这些调整')
    destinations={}
    for item in plan['items']:
        label=item['target'].replace('新建分类：','新建文件夹：').replace('移动到：','')
        if item['kind']=='folder':destinations.setdefault(label,[]).append(item)
        else:st.write(item['filename']+'：添加 '+label)
    for label,items in destinations.items():
        st.text(label+' · '+str(len(items))+'份资料')
        for item in items:st.write(item['filename']+'（原位置：'+item['current_folder']+'）')
    if busy:
        st.info('还有分析任务未结束，暂时不能移动文件。可以等它完成，或停止未完成的分析，保留已有结果。')
        pending=planner.pending_work()
        repairable=any(not planner.daily.running(i) and planner.daily.owner_alive(planner.daily.state(i)) is not True for i in pending['daily'])
        if repairable:
            st.caption('旧队列可能已经停止，但请求状态没有收尾。修复前会备份；未返回请求的费用仍保留，不会自动重发。')
            acknowledged=st.checkbox('确认旧任务已中断，只修复本机状态（不会重新发送）',key='classify_repair_ack')
            if st.button('修复卡住的任务状态',disabled=not acknowledged,key='classify_repair'):
                result=planner.reconcile_pending(confirmed=acknowledged)
                st.session_state.classify_repair_notice='已修复 '+str(len(result['repaired']))+' 条中断记录。'+' '.join(result['waiting'])
                st.rerun()
        if pending['daily'] or pending['filing']:
            if st.button('停止未完成的分析，保留已有结果',key='classify_stop_pending'):
                try:planner.stop_pending(confirmed=True);st.rerun()
                except ValueError as exc:st.error(str(exc))
        else:st.caption('已发送的请求仍在等待结束或核对，请先到任务记录处理；已有结果会保留。')
        if st.button('查看未结束的任务',key='classify_pending_tasks'):
            st.session_state.daily_tab_target='历史记录';st.session_state.page='suggestions';st.rerun()
        if st.button('刷新分析状态',key='classify_refresh'):st.rerun()
    if notice:=st.session_state.pop('classify_repair_notice',None):st.info(notice)
    confirmed=st.checkbox('我确认以上文件夹和标签调整',key='classify_confirm_'+plan['hash'])
    if st.button('确认整理',disabled=not confirmed or busy,key='classify_apply'):
        try:
            receipt=planner.apply(plan,confirmed=confirmed)
            st.session_state.classify_receipt=receipt['request_key'];st.session_state.pop('classify_preview',None)
            st.session_state.classify_done=True;st.rerun()
        except ValueError as exc:st.error('未能整理：'+str(exc))
