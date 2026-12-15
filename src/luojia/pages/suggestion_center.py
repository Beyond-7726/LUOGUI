"""S3 review workbench, deliberately without a model configuration or chat input."""
import json
import sqlite3
from uuid import uuid4

import streamlit as st

from luojia.db import get_db
from luojia.suggestion_workspace import SuggestionWorkspace, KINDS, STATES
from luojia.ui.components import back_button, breadcrumb, page_header


def _error(exc):
    messages={'explicit_move_confirmation_required':'请明确确认从已有文件夹移动资料。',
        'suggestion_expired_refresh_required':'建议已失效，请取消预览并重新选择。',
        'review_idempotency_conflict':'审核请求内容已改变，请取消预览后重新确认。',
        'already_reviewed_or_invalid_decision':'部分建议已审核，整批未重复执行。',
        'conflicting_folder_batch':'同一资料存在多个文件夹目标，请拆分选择。'}
    st.error('操作未完成；当前选择已保留。原因：'+messages.get(str(exc),str(exc)))


def render(db=None):
    db=db if db is not None else get_db()
    workspace=SuggestionWorkspace(db)
    # Preserve explicit pilot/fixture workbenches; ordinary libraries get the daily flow.
    fixture = getattr(db,'s6_pilot',None) is not None or getattr(db,'s6_workflow',None) is not None
    legacy_mock = workspace.available() and db.scalar("SELECT COUNT(*) FROM ai_org_calls WHERE origin='mock'")
    if db.get_setting('daily_organization_enabled')=='1' or (not fixture and not legacy_mock):
        from luojia.pages.daily_organization import render as render_daily
        render_daily(db)
        return
    if legacy_mock and not fixture:
        with st.expander('启用日常 AI 整理'):
            st.info('下方是历史模拟建议。启用日常整理会先备份数据库，再开放所选资料的云端预览与授权。')
            if st.button('启用日常 AI 整理',key='daily_enable_legacy'):
                from luojia.pages.daily_organization import service_for
                service_for(db).enable(confirmed=True);st.rerun()
    if st.session_state.pop('aic_reset_picks',False):
        for key in list(st.session_state):
            if key.startswith('aic_pick_'): del st.session_state[key]
    # 二级页：进入路径是「资料库 → 更多操作 → 查看AI整理记录」，必须能原路返回。
    breadcrumb('资料库','AI 整理与审核')
    if back_button('← 返回资料库','kb',key='aic_back'):return
    page_header('AI 整理与审核','查看分析候选、核对原文，再决定如何整理。')
    st.markdown('<style>.st-key-aic_source summary,.st-key-aic_source summary *{'
        'background:var(--lj-surface)!important;color:var(--lj-ink)!important}</style>',unsafe_allow_html=True)
    tables={r['name'] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    has_real='ai_org_calls' in tables and db.scalar("SELECT COUNT(*) FROM ai_org_calls WHERE origin='real_provider'")
    real_pilot=getattr(db,'s6_pilot',None) is not None and db.s6_pilot.workflow.transport is None
    if has_real:st.warning('这里包含真实模型生成的建议。请结合原文判断建议是否准确。')
    elif real_pilot:st.warning('云端试用需要授权后才会分析资料。请留意每条建议标注的来源。')
    else:st.warning('离线模拟建议 · 非真实模型输出。请结合原文判断建议是否准确。')
    if message:=st.session_state.pop('aic_flash',None): st.success(message)
    if not workspace.available():
        st.info('当前资料库尚未启用 AI 整理。打开此页不会更改资料或创建演示建议。')
        identifier = st.session_state.get('aic_doc')
        if type(identifier) is int and identifier > 0 and st.button('返回资料与原文', key='aic_return_unavailable'):
            from luojia.workspace_navigation import show_original
            show_original(st.session_state, identifier); st.rerun()
        return
    try:
        if getattr(db,'s6_pilot',None) is not None:
            from luojia.pages.s6_pilot_center import render as pilot_render
            pilot_render(db.s6_pilot)
        if getattr(db,'s6_workflow',None) is not None:
            from luojia.pages.organization_tasks import render as tasks_render
            tasks_render(db.s6_workflow)
        _workspace(workspace)
    except (ValueError,sqlite3.Error) as exc: _error(exc)
    except Exception as exc:
        st.error('后端暂不可用；当前选择与审核预览已保留，请稍后重试。')
        st.caption('真实原因：'+type(exc).__name__+'：'+str(exc))


def _workspace(w):
    docs={r['id']:r['filename'] for r in w.db.query('SELECT id,filename FROM documents ORDER BY filename,id')}
    if st.session_state.get('aic_doc', 0) not in {0, *docs}:
        st.session_state.aic_doc = 0
    columns=st.columns([2,1,1])
    with columns[0]: doc=st.selectbox('资料',[0,*docs],format_func=lambda i:docs.get(i,'全部资料'),key='aic_doc')
    with columns[1]: kind=st.selectbox('建议类型',['',*KINDS],format_func=lambda k:KINDS.get(k,'全部类型'),key='aic_kind')
    with columns[2]: status=st.selectbox('审核状态',['',*STATES],format_func=lambda k:STATES.get(k,'全部状态'),key='aic_status')
    if doc and st.button('返回这份资料与原文', key='aic_return_document'):
        from luojia.workspace_navigation import show_original
        show_original(st.session_state, doc); st.rerun()
    with st.expander('待整理资料（尚无分析建议）'):
        unprocessed=w.db.query('''SELECT d.filename FROM documents d WHERE NOT EXISTS
            (SELECT 1 FROM ai_org_suggestions s WHERE s.document_id=d.id) ORDER BY d.id LIMIT 50''')
        if unprocessed:
            for item in unprocessed: st.caption(item['filename']+' · 尚无分析')
            st.caption('最多展示50份；可通过资料筛选查看具体文档。不会自动调用模型。')
        else: st.caption('当前资料均已有建议；再次生成不会覆盖历史。')
    context=(doc,kind,status)
    if st.session_state.get('aic_filter_context')!=context:
        st.session_state.aic_filter_context=context; st.session_state.aic_cursor=0
        st.session_state.aic_previous=[]
    cursor=st.session_state.get('aic_cursor',0)
    with st.spinner('核对来源与建议有效性…'):
        rows,next_cursor,more=w.page(document_id=doc,kind=kind,status=status,after=cursor)
    left,right=st.columns([1.25,1.75],gap='large')
    with left:
        st.markdown('#### 建议队列')
        st.caption('每批最多25条；按来源验证后的状态筛选。待整理资料可从上方资料筛选查看。')
        for row in rows:
            sid=row['suggestion_id']
            if 'aic_pick_'+sid not in st.session_state:
                st.session_state['aic_pick_'+sid]=sid in st.session_state.get('aic_selected',[])
            st.checkbox('选择 '+KINDS[row['kind']]+' · '+docs.get(row['document_id'],'已删除资料'),key='aic_pick_'+sid,
                disabled=row['status']!='pending',on_change=_pick,args=(sid,))
            if st.button(KINDS[row['kind']]+' · '+STATES[row['status']],key='aic_view_'+sid,use_container_width=True):
                st.session_state.aic_detail=sid
            st.caption(docs.get(row['document_id'],'')+' · '+('来源及上下文有效' if row['evidence_valid'] else '已失效'))
        if not rows: st.info('这一批没有符合条件的建议；资料可能尚未生成分析建议。')
        previous=st.session_state.get('aic_previous',[])
        a,b=st.columns(2)
        if a.button('上一批',disabled=not previous):
            st.session_state.aic_cursor=previous[-1]; st.session_state.aic_previous=previous[:-1]; st.rerun()
        if b.button('继续加载',disabled=not more):
            st.session_state.aic_previous=[*previous,cursor]; st.session_state.aic_cursor=next_cursor; st.rerun()
        # Selection survives paging and errors. Limit is also enforced by S2.
        selected=st.session_state.get('aic_selected',[])
        st.caption(f'已选择 {len(selected)} 条建议（最多100条）')
        if st.button('清空选择'):
            st.session_state.aic_selected=[]; st.session_state.aic_reset_picks=True; st.rerun()
        choice=st.radio('批量操作',['accept','reject'],format_func=lambda v:'接受所选' if v=='accept' else '拒绝所选',key='aic_batch_decision')
        if st.button('预览批量审核',disabled=not 0<len(selected)<=100):
            _stage([{'suggestion_id':i,'decision':choice} for i in sorted(selected)])
    with right:
        st.markdown('#### 文档分析与建议详情')
        if doc:
            with st.expander('本资料分析概览'):
                document_rows,_,has_more=w.page(document_id=doc)
                for item in document_rows:
                    st.markdown('**'+KINDS[item['kind']]+' · '+STATES[item['status']]+'**')
                    try: st.write(w.describe(item))
                    except ValueError: st.caption('目标已失效。')
                    st.caption(('AI 生成 · ' if item['generation_info']['origin']=='real_provider' else '模拟建议 · ')+('来源及上下文有效' if item['evidence_valid'] else '已过期'))
                if has_more: st.caption('这里只展示前25条；其余请通过建议队列继续加载。')
        sid=st.session_state.get('aic_detail')
        if sid: _detail(w,sid,docs)
        elif doc:
            st.info('选择左侧建议，逐项查看该文档的概览、主题、关键词、知识点、结构与组织候选。')
        else: st.info('从左侧进入建议详情，或先选择一份资料。')
    _preview(w,docs)


def _pick(sid):
    selected=set(st.session_state.get('aic_selected',[]))
    if st.session_state.get('aic_pick_'+sid): selected.add(sid)
    else: selected.discard(sid)
    st.session_state.aic_selected=sorted(selected)


def _stage(actions):
    st.session_state.aic_preview={'key':uuid4().hex,'actions':actions}
    st.session_state.aic_confirm_move=False


def _detail(w,sid,docs):
    row=w.service.get(sid)  # Never trust a list's previous status.
    st.markdown('**'+docs.get(row['document_id'],'已删除资料')+' · '+KINDS[row['kind']]+'**')
    info=row['generation_info']
    task_label='AI 生成' if info['origin']=='real_provider' else '模拟建议'
    st.caption(f"{task_label} · {info['provider']} · {info['model']} · {row['generated_at']} · {STATES[row['status']]}",
               help=f"任务编号 {row['task_id']}")
    st.caption('建议不能作为原文证据，请核对下方摘录。')
    try: st.info(w.describe(row))
    except ValueError: st.warning('目标标签或目录已经失效。')
    st.write('推荐理由：'+row['reason'])
    if not row['evidence_valid']: st.error('建议已过期：'+w.expiry_reason(row)+'不能据此执行接受。')
    from luojia.relation_candidates import CONTENT_KINDS
    if row['kind'] in CONTENT_KINDS and row['status'] in ('accepted','modified_accepted') and row['evidence_valid']:
        if st.button('基于此线索建立知识联系',key='aic_relation_'+sid):
            st.session_state.relations_suggestion_handoff=sid;st.session_state.page='discovery';st.rerun()
    if row['kind']=='folder':
        paths={f['id']:f['path'] for f in w.service.org.folder_tree()}
        current=w.service.org.document_state(row['document_id'])['folder_id']
        st.caption('当前归属：'+paths.get(current,'未归档'))
        target=json.loads(row['payload']).get('folder_id')
        related=w.db.query('''SELECT d.filename FROM documents d JOIN pkm_document_organization o ON o.document_id=d.id
            WHERE o.folder_id=? AND d.id<>? ORDER BY d.id LIMIT 5''',(target,row['document_id']))
        st.caption('目标目录内资料（最多5份，仅表示归属关系，不证明主题联系）：'+('、'.join(r['filename'] for r in related) or '暂无'))
    with st.container(key='aic_source'),st.expander('核对原文证据',expanded=True):
        evidence,warning=w.evidence(sid)
        if warning: st.warning(warning)
        for i,item in enumerate(evidence):
            st.caption(f"来源 {docs.get(row['document_id'],'')} · {item['locator'] or item['section'] or '未提供精确页码'}",
                       help=f"片段编号 {item['block_id']} · 字符范围 [{item['start']}, {item['end']})")
            st.code(item['text'],language=None,height=250)
    if row['status']=='pending':
        payload=json.loads(row['payload'])
        if row['kind']=='tag':
            mode=st.radio('标签方式',['已有标签','新标签候选'],index=1 if 'name' in payload else 0,key='aic_tag_mode_'+sid)
        with st.form('aic_edit_'+sid):
            edited=None
            if row['kind']=='tag':
                tags={t['id']:t['name'] for t in w.service.org.tags()}
                if mode=='已有标签' and tags:
                    target=st.selectbox('选择标签',list(tags),format_func=tags.get); edited={'tag_id':target}
                elif mode=='已有标签': st.caption('暂无已有标签，请选择新标签候选。')
                else: edited={'name':st.text_input('修改标签名称',value=payload.get('name',''))}
            elif row['kind']=='folder':
                folders={f['id']:f['path'] for f in w.service.org.folder_tree()}
                if folders: edited={'folder_id':st.selectbox('修改目标文件夹',list(folders),format_func=folders.get)}
            else: edited={'text':st.text_area('修改派生内容',value=payload['text'])}
            cols=st.columns(3)
            if cols[0].form_submit_button('预览接受',disabled=not row['evidence_valid']): _stage([{'suggestion_id':sid,'decision':'accept'}])
            if cols[1].form_submit_button('预览修改后接受',disabled=not row['evidence_valid'] or edited is None):
                _stage([{'suggestion_id':sid,'decision':'modify_accept','payload':edited}])
            if cols[2].form_submit_button('预览拒绝'): _stage([{'suggestion_id':sid,'decision':'reject'}])
    with st.expander('审核历史与组织操作'):
        st.caption('展示最近50条审核事件；历史不随撤销删除。')
        if row['organization_applied'] is not None:
            st.caption('当前组织变更：'+('仍在应用' if row['organization_applied'] else '已不再应用；历史审核保留'))
        events=w.history(sid)
        if not events: st.caption('尚无审核记录。')
        for event in events:
            st.caption(f"{event['created_at']} · {event['actor']} · {STATES.get(event['decision'],event['decision'])}")
            if event['edited_payload']: st.code(event['edited_payload'],language='json')
            for op in json.loads(event['operations']):
                st.caption('关联组织操作 '+op)
                if st.button('撤销该组织操作',key='aic_undo_'+sid+'_'+op):
                    try:
                        w.service.org.undo(op); st.session_state.aic_flash='已撤销组织操作，审核历史保留。'; st.rerun()
                    except (ValueError,sqlite3.Error) as exc: _error(exc)
    if info['origin']=='real_provider' and getattr(w.db,'s6_pilot',None) is not None:
        st.caption('本批次每份资料最多调用一次；不开放重新生成，已保存结果可反复查看。')
        return
    workflow=getattr(w.db,'s6_workflow',None)
    from luojia.organization_workflow import OrganizationWorkflow
    if type(workflow) is not OrganizationWorkflow:workflow=None
    if info['origin']=='http_fixture' and workflow is not None and st.button('重新生成 HTTP fixture 建议',key='s6_regen_'+sid):
        key=st.session_state.setdefault('s6_regen_key_'+sid,uuid4().hex)
        try:
            import asyncio
            ids=asyncio.run(workflow.regenerate(sid,request_key=key));st.session_state.pop('s6_regen_key_'+sid,None)
            st.session_state.aic_detail=ids[0];st.session_state.aic_flash='新一代HTTP fixture建议已保存，原审核历史保留。';st.rerun()
        except ValueError as exc:_error(exc)
    if info['origin']!='mock':
        return
    if st.button('重新生成模拟建议',disabled=not w.can_regenerate(),key='aic_regen_'+sid):
        key=st.session_state.setdefault('aic_regen_key_'+sid,uuid4().hex)
        try:
            new=w.regenerate_mock(sid,key); st.session_state.pop('aic_regen_key_'+sid,None)
            st.session_state.aic_detail=new[0]; st.session_state.aic_flash='已生成新的模拟建议，旧审核记录已保留。'; st.rerun()
        except (ValueError,sqlite3.Error) as exc: _error(exc)
    if not w.can_regenerate(): st.caption('仅在启用了模拟功能的演示资料库中可以重新生成。此操作不会调用真实模型。')


def _preview(w,docs):
    preview=st.session_state.get('aic_preview')
    if not preview: return
    st.divider(); st.markdown('### 审核操作预览')
    ready=True;needs_move=False
    for action in preview['actions']:
        row=w.service.get(action['suggestion_id'])
        st.write(docs.get(row['document_id'],'')+' · '+KINDS[row['kind']]+' · '+{'accept':'接受','modify_accept':'修改并接受','reject':'拒绝'}[action['decision']])
        try: st.write(w.describe(row,action.get('payload')))
        except ValueError: st.warning('目标已失效。')
        if row['kind']=='folder':
            paths={f['id']:f['path'] for f in w.service.org.folder_tree()}
            current=w.service.org.document_state(row['document_id'])['folder_id']
            if current is not None and current!=action.get('payload',json.loads(row['payload'])).get('folder_id') and action['decision']!='reject':needs_move=True
            st.caption('当前文件夹：'+paths.get(current,'未归档')+'；目标以上方预览为准。')
        if row['status']!='pending' or (action['decision']!='reject' and not row['evidence_valid']): ready=False
    st.caption('组织类接受将追加标签或调整预览中的归属；内容类接受仅保留审核结果，不写原文。任一项失败，整批回滚。')
    if not ready: st.warning('所选建议已审核或已失效，不能提交；请取消预览并重新选择。')
    confirmed=st.checkbox('我确认预览中所有从已有文件夹移动资料的操作',key='aic_confirm_move') if needs_move else False
    actor=st.text_input('操作者',value='本地用户',key='aic_actor')
    a,b=st.columns(2)
    if a.button('确认提交审核',disabled=not ready or not actor.strip(),type='primary'):
        actions=[{**action,'confirm_move':confirmed} for action in preview['actions']]
        try:
            w.service.review(request_key=preview['key'],actor=actor,actions=actions)
            st.session_state.pop('aic_preview',None)
            st.session_state.aic_selected=[]; st.session_state.aic_reset_picks=True
            st.session_state.aic_flash='审核已整批提交。'; st.rerun()
        except (ValueError,sqlite3.Error) as exc: _error(exc)
    if b.button('取消本次审核'):
        st.session_state.pop('aic_preview',None); st.rerun()
