"""Build human-authored research packs from explicit fixed-version saved assets."""
import sqlite3
from uuid import uuid4
import streamlit as st
from luojia.research_packs import ResearchPacks,NOTICE
from luojia.research_notes import ResearchNotes
from luojia.saved_searches import canonical,digest


def queue(state,kind,identifier,revision_id):
    ref=dict(kind=kind,id=identifier,revision_id=revision_id);ResearchPacks._ref(ref)
    draft=list(state.get('pack_draft',[]))
    if ref not in draft:
        if len(draft)>=25:raise ValueError('资料包草稿最多25份成果，请先整理现有草稿。')
        draft.append(ref)
    state['pack_open_editor']=True
    state['pack_draft']=draft;state['saved_assets_target']='研究资料包';state['page']='saved_searches'


def render(db):
    service=ResearchPacks(db)
    st.caption('围绕一个研究问题组织个人结论、固定版本笔记与知识联系。不会调用模型或读取当前原文件。')
    if not service.available():
        st.info('首次启用先备份数据库。此前加入的草稿保留；打开页面不会自动升级。')
        if st.button('启用研究资料包',key='pack_enable'):service.enable(confirmed=True);st.rerun()
        return
    try:
        if st.session_state.pop('pack_open_editor',False) or st.session_state.get('pack_edit_seed'):
            st.session_state.pack_view='新建与编辑'
        elif st.session_state.get('pack_flash') or st.session_state.get('pack_open_revision'):
            st.session_state.pack_view='我的资料包'
        elif 'pack_view' not in st.session_state and st.session_state.get('pack_draft'):
            st.session_state.pack_view='新建与编辑'
        library,editor=st.tabs(['我的资料包','新建与编辑'],key='pack_view',on_change='rerun')
        with editor:_editor(service)
        with library:_library(service)
    except (ValueError,OSError,sqlite3.Error) as exc:st.error('资料包操作未完成，已有历史保留：'+str(exc))


def _editor(service):
    if st.session_state.pop('pack_clear',False):
        for k in ('pack_draft','pack_edit','pack_title','pack_question','pack_conclusion','pack_preview'):st.session_state.pop(k,None)
    seed=st.session_state.pop('pack_edit_seed',None)
    if seed:
        p=seed['payload'];st.session_state.pack_edit=seed;st.session_state.pack_draft=[a['ref'] for a in p['assets']]
        st.session_state.pack_title=p['title'];st.session_state.pack_question=p['question'];st.session_state.pack_conclusion=p['conclusion']
        st.session_state.pop('pack_preview',None)
    editing=st.session_state.get('pack_edit');draft=st.session_state.get('pack_draft',[])
    with st.container(key='pack_editor_panel_'+(editing['revision_id'] if editing else 'new')):
        st.caption(NOTICE)
        if editing:st.caption('正在修改：'+editing['payload']['title']+'。保存会新增版本，保留旧版；归档的包会恢复使用。')
        if st.button('清空草稿并新建资料包',key='pack_new',disabled=not draft and not editing):
            st.session_state.pack_clear=True;st.rerun()
        kind=st.radio('选择成果类型',['note','relation'],format_func=lambda v:'研究笔记' if v=='note' else '知识联系（含归档）',horizontal=True,key='pack_source_kind')
        query=st.text_input('按成果标题搜索',key='pack_source_query',max_chars=100)
        context=[kind,query]
        if context!=st.session_state.get('pack_source_context'):
            st.session_state.pack_source_context=context;st.session_state.pack_source_before=0
        rows,more=service.catalog(kind,query=query,before=st.session_state.get('pack_source_before',0))
        options={r['id']:r['title']+' · v'+str(r['revision']) for r in rows}
        key='pack_choose_'+digest(canonical([kind,[(r['id'],r['revision_id']) for r in rows]]))[:16]
        selected=st.multiselect('选择本页成果加入草稿',list(options),format_func=options.get,key=key,placeholder='请选择，可多选')
        if st.button('加入所选成果草稿',key='pack_add',disabled=not selected):
            additions=[dict(kind=kind,id=r['id'],revision_id=r['revision_id']) for r in rows if r['id'] in selected]
            merged=list(draft)
            for ref in additions:
                if ref not in merged:merged.append(ref)
            if len(merged)>25:raise ValueError('草稿最多25份成果，请减少选择。')
            st.session_state.pack_draft=merged;st.session_state.pop('pack_preview',None);st.rerun()
        a,b=st.columns(2)
        if a.button('最新成果',key='pack_source_latest',disabled=not st.session_state.get('pack_source_before')):st.session_state.pack_source_before=0;st.rerun()
        if b.button('更早的成果',key='pack_source_older',disabled=not more):st.session_state.pack_source_before=rows[-1]['seq'];st.rerun()
        if not rows:st.info('没有匹配的已保存成果。可先从回答保存笔记，或建立知识联系。')
        previous={canonical(a['ref']):a['record'] for a in editing['payload']['assets']} if editing else {}
        st.write('草稿成果：'+str(len(draft))+'/25（固定版本，不自动更新）')
        for index,ref in enumerate(draft):
            record=previous.get(canonical(ref))
            if record is None:record=service.source_label(ref)
            label=(record['payload']['title']+' · v'+str(record['revision'])) if record else '原成果已不可用，请移除此项或从已有资料包保留快照'
            st.write(('笔记：' if ref['kind']=='note' else '联系：')+label)
            if st.button('移出草稿',key='pack_remove_'+str(index)+'_'+ref['revision_id']):
                st.session_state.pack_draft=[r for n,r in enumerate(draft) if n!=index];st.session_state.pop('pack_preview',None);st.rerun()
        st.caption('填写后提交预览。修改表单后请重新预览；下方确认保存只采用展示的预览内容。')
        with st.form('pack_metadata_'+(editing['revision_id'] if editing else 'new')):
            title=st.text_input('资料包标题',key='pack_title',max_chars=160)
            question=st.text_area('研究问题（可留空）',key='pack_question',max_chars=4000)
            conclusion=st.text_area('个人结论与下一步（用户撰写，与AI回答分开）',key='pack_conclusion',max_chars=12000)
            prepare=st.form_submit_button('预览研究资料包',key='pack_prepare',disabled=not draft)
        intent=digest(canonical([draft,title,question,conclusion,editing['revision_id'] if editing else None]))
        if intent!=st.session_state.get('pack_intent'):
            st.session_state.pack_intent=intent;st.session_state.pop('pack_preview',None)
        if prepare:
            st.session_state.pack_preview=service.preview(draft,title=title,question=question,conclusion=conclusion,
                pack_id=editing['pack_id'] if editing else None,expected_revision_id=editing['revision_id'] if editing else None)
        preview=st.session_state.get('pack_preview')
        if not preview:return
        st.write('待保存：'+preview['payload']['title']+' · '+str(len(preview['payload']['assets']))+'份固定版本成果')
        st.write('研究问题：'+(question or '未填写'));st.write('个人结论：'+(conclusion or '未填写'))
        consent=st.checkbox('已核对研究问题、个人结论和引用版本，确认保存资料包',key='pack_consent_'+preview['preview_hash'])
        if st.button('确认保存研究资料包',key='pack_save',disabled=not consent):
            request=st.session_state.setdefault('pack_request_'+preview['preview_hash'],uuid4().hex)
            st.session_state.pack_selected=service.save(preview,request_key=request,confirmed=consent)
            st.session_state.pack_clear=True;st.session_state.pack_flash='研究资料包已保存；原成果后续变化不会改写本包快照。';st.rerun()


def _library(service):
    if message:=st.session_state.pop('pack_flash',None):st.success(message)
    search,state=st.columns([4,1])
    query=search.text_input('搜索资料包标题、研究问题或个人结论',key='pack_query',max_chars=100,
        icon=':material/search:',label_visibility='collapsed',placeholder='搜索资料包、问题或结论')
    status=state.selectbox('资料包状态',['active','archived'],format_func=lambda v:'使用中' if v=='active' else '已归档',
        key='pack_status',label_visibility='collapsed')
    context=[query,status]
    if context!=st.session_state.get('pack_list_context'):st.session_state.pack_list_context=context;st.session_state.pack_before=0
    rows,more=service.page(query=query,status=status,before=st.session_state.get('pack_before',0))
    for r in rows:
        if st.button(r['payload']['title']+' · v'+str(r['revision']),key='pack_open_'+r['pack_id']):st.session_state.pack_selected=r['pack_id']
    if not rows:st.info('没有匹配的研究资料包。')
    if more or st.session_state.get('pack_before'):
        a,b=st.columns(2)
        if a.button('最新资料包',key='pack_latest',disabled=not st.session_state.get('pack_before')):st.session_state.pack_before=0;st.rerun()
        if b.button('更早的资料包',key='pack_older',disabled=not more):st.session_state.pack_before=rows[-1]['seq'];st.rerun()
    if identifier:=st.session_state.get('pack_selected'):_detail(service,identifier)


def _detail(service,identifier):
    current=service.get(identifier);history=service.history(identifier)
    pending=st.session_state.pop('pack_open_revision',None)
    if pending and pending.get('id')==identifier:
        if pending.get('revision_id') not in [r['revision_id'] for r in history]:history.append(service.get(identifier,pending['revision_id']))
        st.session_state['pack_history_'+identifier+'_'+current['revision_id']]=pending['revision_id']
    rid=st.selectbox('资料包历史（最近100版）',[r['revision_id'] for r in history],format_func=lambda v:next('v'+str(r['revision'])+' · '+ResearchNotes.display_time(r['payload']['created_at']) for r in history if r['revision_id']==v),key='pack_history_'+identifier+'_'+current['revision_id'])
    if rid is None:return
    record=service.get(identifier,rid);p=record['payload']
    st.subheader(p['title']);st.warning(NOTICE)
    from luojia.pages.related_assets import source_notice
    source_notice(service.db,'pack',identifier,rid)
    st.markdown('**研究问题**');st.write(p['question'] or '未填写')
    st.markdown('**个人结论（用户撰写）**');st.write(p['conclusion'] or '未填写')
    content,updates,manage=st.tabs(['收录内容','检查更新','导出与管理'])
    with content,st.container(height=510 if len(p['assets'])>3 else 'content',border=False):
        for n,asset in enumerate(p['assets']):
            r=asset['record'];ref=asset['ref']
            with st.container(border=True):
                st.markdown(('研究笔记：' if ref['kind']=='note' else '知识联系：')+r['payload']['title']+' · v'+str(r['revision']))
                st.caption(service.asset_state(asset))
                if ref['kind']=='note':
                    s=r['payload']['snapshot'] or dict(question='',answer='',citations=[])
                    from luojia.research_notes import study_text
                    body=r['payload'].get('body',s['answer'])
                    report=study_text(dict(payload=r['payload'],body=body))
                    if report:st.text(report)
                    else:st.markdown(body)
                    if r['payload']['snapshot'] is None:st.caption('智能学习成果' if report else '手动笔记，没有 AI 来源。')
                    else:st.write('原始问题：'+s['question']);st.code(s['answer'][:12000],language=None)
                    st.write('个人备注：'+r['payload']['note'])
                    if len(s['answer'])>12000:st.caption('页面显示前12000字，完整回答保留在导出包中。')
                    st.caption('模型：'+str(s.get('model') or '未记录')+' · 历史引用数量：'+str(len(s['citations'])))
                else:
                    st.write(r['payload']['description'])
                    for side in r['payload']['sides']:st.write(side['document']['filename']);st.code(side['quote'],language=None)
                if st.button('打开原成果的固定版本',key='pack_original_'+rid+'_'+str(n)):
                    service._source(ref)
                    if ref['kind']=='note':
                        st.session_state.research_note_id=ref['id'];st.session_state['research_version_'+ref['id']]=ref['revision_id'];st.session_state.saved_assets_target='研究笔记';st.session_state.page='saved_searches'
                    else:
                        latest=service.db.query_one('SELECT revision_id FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 1',(ref['id'],))
                        st.session_state['relations_history_'+ref['id']+'_'+latest[0]]=ref['revision_id'];st.session_state.relations_target=ref['id'];st.session_state.page='discovery'
                    st.rerun()
    with updates:
        if rid==current['revision_id'] and p['status']=='active':_updates(service,current)
        else:st.caption('请选择使用中的最新版本检查更新。')
    with manage:
        if st.button('生成研究资料包ZIP',key='pack_export_prepare'):
            st.session_state.pack_export=dict(pack_id=identifier,revision_id=rid,data=service.bundle(identifier,rid))
        exported=st.session_state.get('pack_export')
        if exported and (exported['pack_id'],exported['revision_id'])==(identifier,rid):
            st.download_button('下载研究资料包ZIP',exported['data'],file_name='research-pack-'+identifier[:8]+'-v'+str(record['revision'])+'.zip',mime='application/zip',key='pack_export_download')
        if rid!=current['revision_id']:st.info('正在查看旧版，选择最新版本后才能修改或归档。');return
        if st.button('修改资料包内容或引用版本',key='pack_edit_button'):
            st.session_state.pack_edit_seed=current
            st.session_state.saved_assets_target='研究资料包'
            st.session_state.page='saved_searches'
            st.rerun()
        restore=p['status']=='archived'
        consent=st.checkbox('确认恢复资料包（不代表来源已核验）' if restore else '确认归档资料包并保留历史',key='pack_archive_consent_'+rid)
        if st.button('恢复资料包' if restore else '归档资料包',key='pack_archive',disabled=not consent):
            request=st.session_state.setdefault('pack_archive_request_'+rid,uuid4().hex)
            service.archive(identifier,expected_revision_id=rid,request_key=request,restore=restore,confirmed=consent);st.rerun()


def _updates(service, record):
    from luojia.pack_updates import PackUpdates
    identifier=record['pack_id'];rid=record['revision_id'];key='pack_updates_'+rid
    reviewer=PackUpdates(service.db)
    if st.button('检查是否有更新',key=key+'_check'):
        st.session_state[key]=reviewer.review(identifier,expected_revision_id=rid)
        st.session_state.pop(key+'_preview',None)
        for name in list(st.session_state):
            if name.startswith(key+'_pick_'):del st.session_state[name]
    review=st.session_state.get(key)
    if not review:return
    changed=[i for i in review['items'] if i['status']=='update']
    unavailable=[i for i in review['items'] if i['status']=='unavailable']
    if not changed and not unavailable:st.success('保存的内容已是当前最新版本。')
    elif changed:st.write('有 '+str(len(changed))+' 份内容可以更新。选择后先看变化，再确认保存。')
    if unavailable:
        st.warning(str(len(unavailable))+' 份原成果暂时无法读取，资料包中保存的内容仍保留。')
        for item in unavailable:st.caption(item['title'])
    st.caption('这项检查对比已保存的成果版本；原文是否仍有效，需要另行核对。')
    selected={}
    for item in changed:
        index=item['index']
        if st.checkbox('更新：'+item['title']+'（v'+str(item['old_revision'])+' → v'+str(item['new_revision'])+'）',key=key+'_pick_'+str(index)):
            selected[index]=item['new_ref']['revision_id']
        st.caption('变化：'+'、'.join(c['field'] for c in item['changes']))
    if changed and st.button('预览所选更新',key=key+'_prepare',disabled=not selected):
        try:
            preview=reviewer.preview(identifier,expected_revision_id=rid,selected=selected)
            st.session_state[key+'_preview']=dict(preview=preview,selected=dict(selected))
        except ValueError as exc:
            st.session_state.pop(key+'_preview',None);st.error(str(exc))
    saved=st.session_state.get(key+'_preview')
    if saved and saved['selected']!=selected:
        st.session_state.pop(key+'_preview',None);return
    if not saved:return
    st.markdown('**确认这些更新**')
    for item in changed:
        if item['index'] not in selected:continue
        st.write(item['title']+'：v'+str(item['old_revision'])+' → v'+str(item['new_revision']))
        for change in item['changes']:
            st.write(change['field'])
            left,right=st.columns(2)
            with left:st.caption('现在保存的内容');st.code(change['before'][:4000] or '未填写',language=None)
            with right:st.caption('准备换成的内容');st.code(change['after'][:4000] or '未填写',language=None)
            if max(len(change['before']),len(change['after']))>4000:st.caption('较长内容显示前4000字；完整内容将随新版本保存，可在成果详情中查看。')
    st.caption('资料包标题、研究问题和个人结论保留，旧版仍可从历史中查看。')
    preview=saved['preview'];suffix=preview['preview_hash']
    consent=st.checkbox('我已核对，确认更新所选内容',key=key+'_confirm_'+suffix)
    if st.button('保存更新后的资料包',key=key+'_save',disabled=not consent):
        request=st.session_state.setdefault(key+'_request_'+suffix,uuid4().hex)
        service.save(preview,request_key=request,confirmed=consent)
        st.session_state.pop(key+'_preview',None)
        st.session_state.pack_flash='资料包已更新，个人结论与旧版本均已保留。'
        st.rerun()
