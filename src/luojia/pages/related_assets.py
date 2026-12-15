"""One collapsed entry shared by course folders and original reading."""
from copy import deepcopy
import hashlib,json,sqlite3
import streamlit as st
from luojia.related_assets import RelatedAssets

_CONTEXT=('page','kb_course_id','kb_selected_folders','pkm_course','pkm_scope','pkm_query','pkm_filter_tags',
          'pkm_type','pkm_descendants','pkm_page','pkm_view','pkm_preview','reading_filters','reading_documents','reading_original','reading_tabs')


def open_saved(state, db, kind, identifier, revision_id, *, remember=True):
    RelatedAssets(db).load(kind,identifier,revision_id)
    if remember and state.get('page') in ('kb','organization','reading'):
        state['related_origin']={k:deepcopy(state[k]) for k in _CONTEXT if k in state}
    state['page']='saved_searches'
    if kind=='note':
        state['saved_assets_target']='研究笔记';state['research_note_id']=identifier
        state['research_version_'+identifier]=revision_id
    else:
        state['saved_assets_target']='研究资料包';state['pack_selected']=identifier
        state['pack_open_revision']=dict(id=identifier,revision_id=revision_id)


def return_to_source(state):
    origin=state.pop('related_origin',None)
    if not isinstance(origin,dict) or origin.get('page') not in ('kb','organization','reading'):raise ValueError('请从我的知识库重新打开资料。')
    for key in _CONTEXT:
        state.pop(key,None)
        if key in origin:state[key]=deepcopy(origin[key])
    state.pop('reading_original_cache',None)


def continue_note(state,db,identifier,revision_id):
    result=RelatedAssets(db).continue_note(identifier,revision_id)
    from luojia.workspace_navigation import show_reading
    show_reading(state,document_ids=result['document_ids'])
    state['reading_chat_id']=result['session_id'];state['reading_question']=result['question'][:4000]
    state['reading_tabs']='针对资料提问'
    state['reading_asset_return']=dict(id=identifier,revision_id=revision_id)


def render(db,document_ids,*,context):
    with st.expander('相关笔记和资料包'):
        fingerprint=hashlib.sha256(json.dumps(sorted(set(document_ids))).encode()).hexdigest()[:12]
        key='related_'+context+'_'+fingerprint
        try:
            service=RelatedAssets(db);result=service.page(document_ids,before=st.session_state.get(key+'_before'))
            if not result['items']:st.caption('还没有找到引用这些资料的笔记或资料包。保存问答为笔记后，可以在这里找到。')
            else:st.caption('按历史引用关联。打开原文或继续提问时，会再次核对来源。')
            for item in result['items']:
                label=('笔记：' if item['kind']=='note' else '资料包：')+str(item['title'])+' · v'+str(item['revision'])
                if st.button(label,key=key+'_'+item['kind']+'_'+item['id']):
                    open_saved(st.session_state,db,item['kind'],item['id'],item['revision_id']);st.rerun()
            if result['more'] or st.session_state.get(key+'_before'):
                a,b=st.columns(2)
                if a.button('返回最新成果',key=key+'_latest',disabled=not st.session_state.get(key+'_before')):st.session_state.pop(key+'_before',None);st.rerun()
                if b.button('查看更多相关成果',key=key+'_more',disabled=not result['more']):st.session_state[key+'_before']=result['cursor'];st.rerun()
        except (ValueError,sqlite3.Error,OSError):st.warning('相关成果暂时无法读取，已有笔记和资料包仍保留。')


def source_notice(db,kind,identifier,revision_id):
    try:
        states=RelatedAssets(db).source_status(kind,identifier,revision_id)
        issues={s['reason'] for s in states if s['status'] in ('changed','missing')}
        for reason in sorted(issues):st.warning(reason)
        if any(s['status']=='unverified' for s in states):st.caption('部分来源尚未核对，请在使用引用前检查原文。')
    except (ValueError,sqlite3.Error,OSError):st.caption('当前来源暂时无法核对，保存的历史内容仍可查看。')
