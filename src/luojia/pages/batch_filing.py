"""Simple two-stage shared-folder planning, followed by explicit local review."""
from datetime import datetime,timezone
import json,sqlite3
from uuid import uuid4
import streamlit as st
from luojia.batch_filing import BatchFiling
from luojia.batch_filing_review import BatchFilingReview,filing_busy
from luojia.daily_organization import DailyOrganization
from luojia.organization import OrganizationRepository
from luojia.s6_preflight import PriceSnapshot,decimal_value,https_url
from luojia.cloud_organization import public_cloud_endpoint


def _price_values(input_price,output_price,source):
    values=[v.strip() if isinstance(v,str) else '' for v in (input_price,output_price,source)]
    errors=[]
    for label,value in zip(('输入单价','输出单价'),values[:2]):
        if not value:errors.append('请填写'+label+'；免费模型请明确填 0。')
        else:
            try:decimal_value(value)
            except ValueError:errors.append(label+'请填写大于或等于 0 的数字。')
    if not values[2]:errors.append('请填写价格来源链接，便于核对这次使用的单价。')
    else:
        try:https_url(values[2]);public_cloud_endpoint(values[2])
        except ValueError:errors.append('价格来源请填写公开的 HTTPS 价格页面链接，不要附带问号参数。')
    return (*values,errors)


def _price_defaults(service,public):
    # Only reuse an explicitly authorized price for this exact configuration.
    for record in service.recent():
        try:
            group=service.get(record['group_id'])
            if group['snapshot']['config']!=public:continue
            settings=service.settings(record['group_id']);p=settings['price']
            if (p['provider'],p['model'])!=(public['provider'],public['model']):continue
            if not _price_values(p['input_per_million_cny'],p['output_per_million_cny'],p['source_url'])[-1]:return p
        except (ValueError,KeyError,TypeError,sqlite3.Error):continue
    return DailyOrganization(service.db).preferences(public,public['model']).get('price',{})


def _error_message(exc):
    return {'invalid_price_or_budget':'请检查输入单价、输出单价和整次费用上限；单价不能为空或小于 0。',
            'explicit_decimal_string_required':'请用数字填写单价和费用上限。',
            'unsafe_endpoint':'请检查模型地址和价格来源链接，需要使用有效的 HTTPS 地址。'}.get(str(exc),str(exc))


def service_for(db):
    if not hasattr(db,'batch_filer'):db.batch_filer=BatchFiling(db)
    return db.batch_filer


def render(db=None):
    if db is None:
        from luojia.db import get_db
        db=get_db()
    service=service_for(db)
    st.title('整批统一分类')
    st.caption('先一起规划目录，再分批分配文件，由你确认整理。')
    if st.button('返回AI整理',key='bf_return'):st.session_state.page='suggestions';st.rerun()
    handoff=st.session_state.pop('batch_filing_handoff',None)
    if handoff is not None:
        for k in list(st.session_state):
            if k.startswith('bf_'):st.session_state.pop(k,None)
        st.session_state.bf_documents=handoff
    with st.expander('继续以前的整理'):
        records=service.recent()
        if records:
            old=st.selectbox('选择一次整批整理',[r['group_id'] for r in records],format_func=lambda i:next(r['approved_at'][:16].replace('T',' ') for r in records if r['group_id']==i),key='bf_old_group')
            if st.button('打开这次整理',key='bf_open_old'):
                for key in list(st.session_state):
                    if key.startswith('bf_') and key not in ('bf_old_group',):st.session_state.pop(key,None)
                st.session_state.bf_group=old;st.rerun()
        else:st.caption('还没有整批整理记录。')
    gid=st.session_state.get('bf_group')
    if gid:
        if st.button('开始另一批资料',key='bf_new'):
            for key in list(st.session_state):
                if key.startswith('bf_'):st.session_state.pop(key,None)
            st.rerun()
        polling=service.running(gid)
        @st.fragment(run_every='2s' if polling else None)
        def body():
            if polling and not service.running(gid):st.rerun()
            try:_workflow(service,gid)
            except (ValueError,OSError,sqlite3.Error) as exc:st.warning(_error_message(exc))
        body()
        return
    try:_prepare(service)
    except (ValueError,OSError,sqlite3.Error) as exc:st.warning(_error_message(exc))


def _prepare(service):
    try:cfg,public=DailyOrganization(service.db).configuration()
    except ValueError:
        st.info('先在模型管理选择一个对话模型，资料选择会保留。')
        if st.button('去选择模型',key='bf_models'):st.session_state.page='models';st.rerun()
        return
    org=service.org;folders={'all':'全部资料',**{str(f['id']):f['path'] for f in org.folder_tree()}}
    with st.expander('筛选待整理资料'):
        folder=st.selectbox('从哪里选择',list(folders),format_func=folders.get,key='bf_filter_folder')
        query=st.text_input('按文件名筛选',key='bf_filter_query')
    rows,total=org.list_documents(query=query,folder_id=None if folder=='all' else int(folder),include_descendants=True,limit=500)
    labels={r['id']:r['filename'] for r in rows}
    kept=[]
    for i in st.session_state.get('bf_documents',[]):
        row=service.db.query_one('SELECT filename FROM documents WHERE id=?',(i,))
        if row:labels[i]=row[0];kept.append(i)
    st.session_state.bf_documents=kept
    if total>500:st.caption('这里只展示前500份，请缩小筛选范围。')
    if st.button('加入筛选出的资料',key='bf_add_filtered',disabled=not rows):
        selected=list(dict.fromkeys([*kept,*[r['id'] for r in rows]]))
        if total>500 or len(selected)>200:st.warning('请选择更小的范围，每次最多200份；没有截断选择。')
        else:st.session_state.bf_documents=selected
    selected=st.multiselect('一起规划哪些资料（2至200份）',list(labels),format_func=labels.get,key='bf_documents',max_selections=200,placeholder='请选择，可多选')
    from luojia.automatic_ai import usage_only_price
    budget='1';checked=True;price_errors=[]
    price=usage_only_price(public)
    ceiling=min(8192,DailyOrganization.model_output_ceiling(public))
    controls=json.dumps([selected,public],sort_keys=True)
    if controls!=st.session_state.get('bf_controls'):
        st.session_state.bf_controls=controls;st.session_state.pop('bf_preview',None)
    st.caption('分类依据是每份资料首、中、尾的抽样正文，不会通读全文。首次使用会先备份资料库。')
    if st.button('预览目录规划',disabled=len(selected)<2 or not checked or bool(price_errors),key='bf_preview_catalog'):
        service.enable(confirmed=True)
        with st.spinner('正在本机核对资料与发送计划…'):
            st.session_state.bf_preview=service.prepare(selected,price=price,budget=str(budget),price_confirmed=True,ceiling=int(ceiling))
    preview=st.session_state.get('bf_preview')
    if preview:
        _send_preview([preview['first']],preview['snapshot']['config'])
        st.caption('本次只拟定统一目录，不移动文件；后续分配自动分批。')
        consent=st.checkbox('同意发送上述抽样正文和现有目录，先拟定统一分类',key='bf_catalog_consent_'+preview['hash'])
        if st.button('同意发送并拟定目录',disabled=not consent,key='bf_start_catalog'):
            gid=service.authorize(preview,request_key='catalog-'+preview['hash'][:48],confirmed=consent)
            service.start(gid);st.session_state.bf_group=gid;st.session_state.pop('bf_preview',None);st.rerun()


def _send_preview(plans,config):
    st.write('本次 '+str(len(plans))+' 次调用 · 模型 '+config['model'])
    st.caption('接收地址：'+config['endpoint'])
    from decimal import Decimal
    with st.expander('查看实际发送的内容和额度'):
        for n,p in enumerate(plans):
            st.caption('第'+str(n+1)+'批 · '+str(len(p['document_ids']))+'份 · 最多输出'+str(p['payload']['max_tokens'])+' Token')
            st.json(p['payload']['messages'])


def _edit_targets(categories,folders,prefix):
    paths={f['id']:f['path'] for f in folders};keys=[c['key'] for c in categories];labels={c['key']:c.get('name') or paths.get(c['target'].get('folder_id')) or c['target'].get('name','分类') for c in categories};targets={};merges={}
    for cat in categories:
        key=cat['key'];original=cat['target']
        with st.container(border=True):
            st.write(labels[key])
            mode=st.selectbox('如何放置',['新建文件夹','使用已有文件夹','合并到其他分类'],index=1 if 'folder_id' in original else 0,key=prefix+'_mode_'+key)
            if mode=='新建文件夹':
                name=st.text_input('文件夹名称',value=original.get('name',labels[key]),max_chars=100,key=prefix+'_name_'+key)
                parents=[None,*paths];default=original.get('parent_id')
                parent=st.selectbox('放在哪个文件夹里面',parents,index=parents.index(default) if default in parents else 0,format_func=lambda i:'最外层' if i is None else paths[i],placeholder='最外层',key=prefix+'_parent_'+key)
                targets[key]=dict(name=name,parent_id=parent)
            elif mode=='使用已有文件夹':
                if not paths:raise ValueError('还没有已有文件夹，请选择新建。')
                options=list(paths);old=original.get('folder_id')
                fid=st.selectbox('选择已有位置',options,index=options.index(old) if old in options else 0,format_func=paths.get,key=prefix+'_existing_'+key)
                targets[key]=dict(folder_id=fid)
            else:
                options=[i for i in keys if i!=key]
                if not options:raise ValueError('只有一个分类，无需再合并。')
                merges[key]=st.selectbox('合并到',options,format_func=labels.get,key=prefix+'_merge_'+key)
    def resolve(key,seen):
        if key in seen:raise ValueError('分类不能互相循环合并，请调整合并方向。')
        return resolve(merges[key],seen|{key}) if key in merges else targets[key]
    return {key:resolve(key,set()) for key in keys}


def _workflow(service,gid):
    group=service.get(gid);p=service.progress(gid);calls=service.calls(gid)
    review=BatchFilingReview(service);history=review.history(gid)
    if history and history[0]['state'] in ('completed','no_changes','partial','unavailable'):
        _finished_receipt(service,review,history[0]);return
    settings=service.settings(gid)
    if p['processed']<p['total'] or p['failed'] or p['unknown']:_continue_settings(service,gid,settings)
    if service.running(gid):
        st.info('正在处理，请稍候。已分配 '+str(p['processed'])+' / '+str(p['total'])+'份。')
        if st.button('停止后续发送',key='bf_stop'):
            service.stop(gid);st.rerun()
    elif p['pending'] or p['running']:
        st.info('有尚未发送或中断的任务。继续只处理尚未发送的部分，不会重复发送已派发请求。')
        if p['running'] and st.button('核对上次中断的状态',key='bf_recover_interrupted'):
            service.recover_interrupted(gid,confirmed=True);st.rerun()
        initial=settings['previous']==group['snapshot_hash']
        old_settings=any(c['state']=='authorized' and c['plan'].get('settings_hash',settings['hash'] if initial else None)!=settings['hash'] for c in calls)
        if old_settings:
            st.caption('继续设置已更新，请重新预览未发送部分；原发送记录和已完成结果会保留。')
            if st.button('按新设置预览未发送任务',key='bf_repreview_pending'):
                st.session_state.bf_assignment_preview=service.prepare_continuation(gid)
            _assignment_preview(service,gid,kind='pending')
        elif st.button('继续尚未发送的任务',key='bf_resume'):
            service.resume(gid,confirmed=True);st.rerun()
        if p['pending'] and st.button('取消尚未发送的任务',key='bf_cancel_pending'):
            service.cancel_pending(gid,confirmed=True);st.rerun()
    _recovery(service,gid,calls)
    categories=service.categories(gid)
    if not categories:
        if any(c['stage']=='catalog' and c['state']=='completed' for c in calls):st.info('抽样内容不足以拟定合适目录。可以核对原文，或在资料库中手动整理。')
        return
    if history and history[0]['state']=='undone':st.info('这次整理已撤销。')
    assignment_calls=[c for c in calls if c['stage']=='assign']
    if not assignment_calls:
        st.subheader('先确认这套目录')
        st.caption('可以改名、选已有文件夹或合并分类；同一目标会合并成一类。')
        draft=_restore_draft(service,gid,'catalog',categories)
        try:targets=_edit_targets(categories,group['snapshot']['folders'],'bf_catalog_'+gid)
        finally:draft.save(gid,'catalog',categories,dict(st.session_state))
        st.caption('目录调整已自动保存在本机。')
        signature=json.dumps(targets,sort_keys=True)
        if signature!=st.session_state.get('bf_target_signature'):
            st.session_state.bf_target_signature=signature;st.session_state.pop('bf_assignment_preview',None)
        if st.button('下一步：预览文件分配',key='bf_prepare_assignments'):
            st.session_state.bf_assignment_preview=service.prepare_assignments(gid,targets)
        _assignment_preview(service,gid)
    else:
        st.subheader('确认文件放置位置')
        st.caption('已处理 '+str(p['processed'])+' / '+str(p['total'])+'份 · 尚不确定 '+str(p['uncertain'])+'份；未完成的资料不会移动。')
        rows,categories=service.latest_assignments(gid)
        draft=_restore_draft(service,gid,'review',categories)
        try:_review(service,gid,review)
        finally:draft.save(gid,'review',categories,dict(st.session_state))
        st.caption('草稿已保存 · 本次选中'+str(st.session_state.get('bf_draft_selected_count',0))+'份资料')


def _finished_receipt(service,review,record):
    if record['state']=='partial':st.warning('部分调整已经单独撤销，请到资料库核对。');return
    if record['state']=='unavailable':st.warning('这条整理记录需要核对，请到资料库检查操作记录。');return
    if record['state']=='no_changes':st.success('所选资料已经在目标文件夹，本次无需移动。')
    else:st.success('已按确认的目录整理。未选中的资料保留原位。')
    plan=json.loads(record['preview_json'])
    folder_ids={service.org.document_state(i['document_id'])['folder_id'] for i in plan['items'] if service.db.scalar('SELECT 1 FROM documents WHERE id=?',(i['document_id'],),None)}
    for folder in service.org.folder_tree():
        if folder['id'] in folder_ids and st.button('查看文件夹：'+folder['path'],key='bf_open_folder_'+str(folder['id'])):
            from luojia.workspace_navigation import show_library_folder
            show_library_folder(st.session_state,service.db,folder['id'],document_ids=[i['document_id'] for i in plan['items']]);st.rerun()
    if record['state']=='completed':
        undo=st.checkbox('恢复这次整理前的文件夹归属',key='bf_undo_consent_'+record['request_key'])
        if st.button('撤销这次整理',disabled=not undo,key='bf_undo'):
            review.undo(record['request_key'],confirmed=undo);st.session_state.pop('bf_apply_preview',None);st.rerun()


def _restore_draft(service,gid,phase,categories):
    from luojia.batch_filing_drafts import FilingDrafts
    draft=FilingDrafts(service);basis,controls=draft.load(gid,phase,categories)
    marker='bf_draft_loaded_'+phase+'_'+gid
    if st.session_state.get(marker)!=basis:
        for k,v in controls.items():st.session_state[k]=v
        st.session_state[marker]=basis
    return draft


def _continue_settings(service,gid,settings):
    if service.running(gid) or any(c['state']=='dispatched' for c in service.calls(gid)):return
    from luojia.batch_filing_settings import FilingSettings
    from luojia.automatic_ai import usage_only_price,usage_only
    if usage_only(settings['price']):return
    st.caption('旧任务保留原结果，可重新预览后按自动用量模式接续。')
    if st.button('更新旧任务的继续设置',key='bf_auto_continue_'+gid):
        public=service.get(gid)['snapshot']['config']
        planner=FilingSettings(service)
        preview=planner.prepare(gid,budget=settings['budget'],price=usage_only_price(public),ceiling=settings['ceiling'],price_confirmed=True)
        st.session_state.bf_continue_preview=preview
    preview=st.session_state.get('bf_continue_preview')
    if preview and st.button('确认新的处理设置（不自动发送）',key='bf_auto_settings_'+gid):
        FilingSettings(service).authorize(preview,confirmed=True,request_key='auto-settings-'+preview['hash'][:40])
        st.session_state.pop('bf_continue_preview',None);st.rerun()


def _assignment_preview(service,gid,*,kind='normal'):
    preview=st.session_state.get('bf_assignment_preview')
    if not preview or preview['group_id']!=gid:return
    if bool(preview.get('replace_pending'))!=(kind=='pending'):return
    _send_preview(preview['plans'],service.get(gid)['snapshot']['config'])
    st.caption('所有批次使用同一套确认目录；系统自动分批，调用用量分别记录。')
    consent=st.checkbox('同意按以上目录向当前模型发送所选资料摘录',key='bf_assign_consent_'+preview['hash'])
    if st.button('同意发送并分配文件',disabled=not consent,key='bf_start_assignments'):
        service.authorize_assignments(preview,request_key='assign-'+preview['hash'][:48],confirmed=consent);service.start(gid)
        st.session_state.pop('bf_assignment_preview',None);st.rerun()


def _recovery(service,gid,calls):
    latest={}
    for call in calls:latest[(call['stage'],call['ordinal'])]=call
    failed=[c for c in latest.values() if c['state'] in ('failed','unknown','cancelled')]
    if service.running(gid) or not failed:return
    with st.expander('继续未完成的任务',expanded=True):
        labels={c['call_id']:('目录规划' if c['stage']=='catalog' else '资料分配')+' · '+c['state'] for c in failed}
        selected=st.multiselect('只重试这些任务',list(labels),format_func=labels.get,key='bf_retry_calls',placeholder='请选择，可多选')
        uncertain=any(c['state']=='unknown' and c['call_id'] in selected for c in failed)
        risk=st.checkbox('结果未知，我确认再次发送可能重复收费',key='bf_retry_risk') if uncertain else False
        if st.button('预览所选任务重试',disabled=not selected or uncertain and not risk,key='bf_prepare_retry'):
            st.session_state.bf_assignment_preview=service.prepare_retry(gid,selected,unknown_confirmed=risk)
        _assignment_preview(service,gid)


def _review(service,gid,review):
    rows,categories=service.latest_assignments(gid)
    if not rows:return
    st.caption('文件选择和目录调整会自动保存在本机；确认前不会移动资料。')
    labels={c['key']:c['name'] for c in categories};docs={d['id']:d for d in service.get(gid)['snapshot']['documents']}
    choices={r['document_id']:r['category'] for r in rows}
    overrides=st.session_state.get('bf_file_overrides',{})
    with st.expander('单独调整某份资料'):
        did=st.selectbox('选择文件',list(choices),format_func=lambda i:docs[i]['filename'],key='bf_adjust_document')
        opts=[None,*labels];default=overrides.get(str(did),choices[did])
        target=st.selectbox('这份资料放到',[None,*labels],index=opts.index(default),format_func=lambda k:'暂不移动' if k is None else labels[k],key='bf_adjust_target_'+str(did))
        overrides[str(did)]=target;st.session_state.bf_file_overrides=overrides
    for k,v in overrides.items():
        if int(k) in choices:choices[int(k)]=v
    with st.expander('再改一下文件夹名称、位置或合并方式'):
        targets=_edit_targets(categories,service.get(gid)['snapshot']['folders'],'bf_review_'+gid)
    selected={}
    for key,label in labels.items():
        members=[i for i,k in choices.items() if k==key]
        if not members:continue
        with st.expander(label+' · '+str(len(members))+'份'):
            state_key='bf_members_'+gid+'_'+key
            old=st.session_state.get(state_key,members)
            prior=st.session_state.get(state_key+'_context',members)
            st.session_state[state_key]=[i for i in old if i in members]+[i for i in members if i not in prior]
            st.session_state[state_key+'_context']=members
            picked=st.multiselect('本组需要移动的文件',members,format_func=lambda i:docs[i]['filename'],key=state_key,placeholder='请选择，可多选')
            selected.update({i:key for i in picked})
            with st.expander('查看AI理由和原文依据'):
                for r in rows:
                    if r['document_id'] in members:st.text(docs[r['document_id']]['filename']+'：'+r['reason']);st.text(r['evidence'])
    if any(k is None for k in choices.values()):st.caption('暂不移动：'+'、'.join(docs[i]['filename'] for i,k in choices.items() if k is None))
    st.session_state.bf_draft_selected_count=len(selected)
    signature=json.dumps([selected,targets],sort_keys=True)
    if signature!=st.session_state.get('bf_apply_signature'):
        st.session_state.bf_apply_signature=signature;st.session_state.pop('bf_apply_preview',None);st.session_state.pop('bf_apply_attempt',None)
    pending=service.db.scalar("SELECT 1 FROM batch_filing_calls WHERE group_id=? AND state='authorized'",(gid,),None)
    busy=filing_busy(service.db) or bool(pending)
    if pending:st.caption('请先继续处理或取消尚未发送的任务，再整理已完成部分。')
    elif busy:st.caption('请等待分析结束，再确认文件夹调整。')
    if st.button('预览资料调整',disabled=not selected or busy,key='bf_preview_apply'):
        st.session_state.bf_apply_preview=review.preview(gid,selected,targets)
        st.session_state.bf_apply_attempt=dict(hash=st.session_state.bf_apply_preview['hash'],key='filing-'+uuid4().hex)
    preview=st.session_state.get('bf_apply_preview')
    if preview and preview['group_id']==gid:
        st.subheader('将执行这些调整')
        paths={f['id']:f['path'] for f in preview['folders']};grouped={}
        for item in preview['items']:
            t=item['target'];label=paths.get(t.get('folder_id')) or t.get('name')
            grouped.setdefault(label,[]).append(item['filename'])
        for label,names in grouped.items():
            st.write(label+' · '+str(len(names))+'份')
            with st.expander('查看文件列表 · '+label):st.text('、'.join(names))
        st.caption('共移动'+str(len(preview['items']))+'份，其余资料保留原位。原文件内容和标签不会改写。')
        confirmed=st.checkbox('我确认以上文件夹和资料归属调整',key='bf_apply_consent_'+preview['hash'])
        if st.button('确认整理',disabled=not confirmed or busy,key='bf_apply'):
            attempt=st.session_state.get('bf_apply_attempt')
            if not attempt or attempt['hash']!=preview['hash']:raise ValueError('请重新预览本次调整。')
            review.apply(preview,request_key=attempt['key'],confirmed=confirmed);st.session_state.pop('bf_apply_preview',None);st.rerun()
