"""A simple folder workspace: prepare, find, read and ask with original sources."""
import json
import sqlite3
from pathlib import Path
import streamlit as st
from luojia.db import get_db
from luojia.library_search import LibrarySearch
from luojia.local_text import LocalText
from luojia.original_preview import read_original
from luojia.document_open import resolve_document
from luojia.reading_workspace import ReadingWorkspace,model_binding
from luojia.rag import RagError
from luojia.chat_store import ChatStore
from luojia.scoped_workspace import PREFIX,is_local_text_chat


def render(db=None,*,session_id=None):
    db=db if db is not None else get_db()
    st.title('阅读与提问')
    if session_id is not None and st.button('打开普通问答',key='reading_regular_chat'):
        st.session_state.pop('chat_session_id',None);st.session_state.pop('reading_chat_id',None);st.rerun()
    asset_return=st.session_state.get('reading_asset_return')
    if st.button('返回研究笔记' if asset_return else '返回资料库',key='reading_return'):
        if asset_return:
            from luojia.pages.related_assets import open_saved
            open_saved(st.session_state,db,'note',asset_return['id'],asset_return['revision_id'],remember=False)
        else:
            from luojia.workspace_navigation import return_to_library
            return_to_library(st.session_state)
        st.rerun()
    if session_id is not None:
        try:
            scope=ReadingWorkspace(db).scope(session_id)
            payload=json.loads(db.get_setting(PREFIX+str(session_id)))
            if type(payload) is not dict or type(payload.get('filters')) is not dict or type(payload.get('hashes')) is not dict:raise ValueError()
        except (ValueError,KeyError,TypeError,sqlite3.Error):
            st.warning('这条问答的资料范围记录无法读取，请返回资料库重新选择。')
            _readonly_history(db,session_id)
            return
        locked={**payload['filters'],'document_ids':list(scope.document_ids or [])}
        if st.session_state.get('reading_entry_session')!=session_id:
            from luojia.workspace_navigation import show_reading
            entry_page=st.session_state.get('page')
            show_reading(st.session_state,filters=locked)
            # History belongs to the chat route, which supplies its saved scope
            # again on subsequent reruns and when switching back to normal chat.
            if entry_page=='chat':st.session_state.page='chat'
            st.session_state.reading_chat_id=session_id
            st.session_state.reading_entry_session=session_id
        else:st.session_state.reading_filters=locked
    # Poll only while background text preparation is active. A ready reading
    # page must not repeatedly rerender the user's question or original.
    interval=None
    try:
        docs=LibrarySearch(db).documents(st.session_state.get('reading_filters',{}))
        if len(docs)<=50 and any(LocalText(db).status(d['id'])['state'] in ('waiting','preparing') for d in docs):interval='2s'
    except (ValueError,sqlite3.Error):pass
    @st.fragment(run_every=interval)
    def body():
        _workspace(db,refresh=interval is not None)
    body()


def _workspace(db,*,refresh=False):
    filters=st.session_state.get('reading_filters',{})
    try:
        docs={d['id']:dict(d) for d in LibrarySearch(db).documents(filters)}
    except (ValueError,sqlite3.Error):
        st.warning('这个文件夹或筛选已变化，请返回资料库重新打开。');_readonly_history(db);return
    if not docs:
        st.info('这里没有当前可用的原资料，可以查看已保存的问答，或返回资料库重新选择。')
        _readonly_history(db);return
    if len(docs)>50:st.info('当前资料较多，请打开更小的文件夹，或在资料库中选择最多50份资料。');return
    folder=db.scalar('SELECT name FROM pkm_folders WHERE id=?',(filters['folder_id'],),'') if filters.get('folder_id') else ''
    st.caption((folder+' · ' if folder else '')+str(len(docs))+'份资料。搜索和阅读在本机完成。')
    engine=LocalText(db)
    try:engine.start(list(docs))
    except (ValueError,sqlite3.Error):st.warning('正文暂时无法准备，请稍后刷新重试。');return
    states={i:engine.status(i) for i in docs}
    ready=sum(s['state']=='ready' for s in states.values())
    busy=sum(s['state'] in ('waiting','preparing') for s in states.values())
    if refresh and not busy:st.rerun()
    st.caption('可使用 '+str(ready)+'份'+(' · 正在准备 '+str(busy)+'份' if busy else ''))
    attention=[i for i,s in states.items() if s['state']=='attention']
    if attention:
        with st.expander('需要处理的资料（'+str(len(attention))+'份）'):
            for i in attention:st.text(docs[i]['filename']+'：'+states[i]['reason'])
            if st.button('重试正文准备',key='reading_retry'):
                engine.start(attention,retry=True);st.rerun()
    choices=list(docs)
    if 'reading_documents' not in st.session_state:st.session_state.reading_documents=choices
    st.session_state.reading_documents=[i for i in st.session_state.reading_documents if i in docs]
    selected=st.multiselect('本次使用哪些资料',choices,format_func=lambda i:docs[i]['filename'],key='reading_documents')
    pending=st.session_state.pop('reading_pending_source',None)
    if pending and pending['document']['id'] in selected:
        st.session_state.reading_original=pending['document']['id'];st.session_state.reading_focus=pending
        st.session_state.pop('reading_original_cache',None)
    selected_filters={**filters,'document_ids':selected}
    signature=json.dumps(selected_filters,sort_keys=True)
    if signature!=st.session_state.get('reading_selection'):
        st.session_state.reading_selection=signature
        st.session_state.pop('reading_results',None)
        st.session_state.pop('reading_focus',None)
        if session_id:=st.session_state.get('reading_chat_id'):
            try:
                expected=ReadingWorkspace(db).scope(session_id).document_ids
                if sorted(expected or [])!=sorted(selected):st.session_state.pop('reading_chat_id',None)
            except ValueError:st.session_state.pop('reading_chat_id',None)
    available=bool(selected) and all(states[i]['state']=='ready' for i in selected)
    find,read,ask=st.tabs(['搜索正文','阅读原文','针对资料提问'],key='reading_tabs',on_change='rerun')
    with find:
        query=st.text_input('想找什么内容',key='reading_query',placeholder='例如：二叉树遍历')
        if st.button('查找正文',disabled=not available,key='reading_search'):
            try:st.session_state.reading_results=engine.search(query,filters=selected_filters)
            except (ValueError,sqlite3.Error) as exc:
                st.session_state.pop('reading_results',None);st.warning(str(exc))
        result=st.session_state.get('reading_results')
        if result:
            if not result['hits']:st.info('所选资料中没有关键词命中，可以换一种说法。')
            for n,hit in enumerate(result['hits']):
                with st.container(border=True):
                    st.text(hit['document']['filename']+' · '+hit['chunk']['locator'])
                    st.text(hit['chunk']['content'])
                    if st.button('阅读这段出处',key='reading_hit_'+str(n)):
                        try:
                            engine.validate(hit,filters=result['filters'])
                            st.session_state.reading_pending_source=hit
                            st.session_state.reading_source_notice=True;st.rerun()
                        except (ValueError,sqlite3.Error) as exc:st.warning(str(exc))
        if st.session_state.pop('reading_source_notice',False):st.info('出处已定位，请切换到“阅读原文”。')
    with read:
        if selected:
            if st.session_state.get('reading_original') not in selected:st.session_state.reading_original=selected[0]
            identifier=st.selectbox('阅读哪份资料',selected,format_func=lambda i:docs[i]['filename'],key='reading_original')
            from luojia.pages.related_assets import render as render_related
            render_related(db,[identifier],context='reading_'+str(identifier))
            try:
                target=resolve_document(identifier,db=db)
                if not target.ok:raise ValueError(target.message)
                stat=target.path.stat()
                cache_key=(identifier,docs[identifier]['file_hash'],stat.st_size,stat.st_mtime_ns)
                cache=st.session_state.get('reading_original_cache')
                if not cache or cache['key']!=cache_key:
                    cache=dict(key=cache_key,original=read_original(db,identifier))
                    st.session_state.reading_original_cache=cache
                original=cache['original']
                st.download_button('下载原文件',original.data,file_name=original.filename,key='reading_download_'+str(identifier))
                if original.warning:st.warning(original.warning)
                if original.parsed and original.parsed.sections:
                    sections=original.parsed.sections;stem=Path(original.parsed.filename).stem
                    def label(i):
                        s=sections[i]
                        return next((v for v in (s.locator,s.section) if v and v!=stem),'正文' if len(sections)==1 else '第'+str(i+1)+'段')
                    focus=st.session_state.get('reading_focus')
                    index=0
                    if focus and focus['document']['id']==identifier:
                        engine.validate(focus,filters=selected_filters)
                        chunk=focus['chunk']
                        index=next((i for i,s in enumerate(sections) if chunk['page_no'] is not None and s.page_no==chunk['page_no'] or chunk['section'] and s.section==chunk['section']),0)
                        st.caption('定位片段 · '+chunk['locator']);st.text(chunk['content'])
                    part=st.selectbox('原文位置',list(range(len(sections))),index=index,format_func=label,key='reading_part_'+str(identifier)+'_'+str(index))
                    st.caption('以下是原文件提取的文字；原始排版请下载查看。')
                    st.text(sections[part].text)
                    from luojia.pages.concept_selection import render as select_concept
                    select_concept(db,identifier,sections[part].text,key='reading_concept_'+str(identifier)+'_'+str(part))
            except (ValueError,OSError,sqlite3.Error) as exc:st.warning(str(exc))
    with ask:
        from luojia.model_configs import LLMConfigRepository
        config=LLMConfigRepository(db).get_active()
        if config is None:st.info('搜索和阅读可直接使用。提问需要先在模型管理中选择一个对话模型。')
        else:
            binding=model_binding(config)
            st.caption('当前模型：'+config.display_name+' · '+config.model_id)
            question=st.text_area('你想了解什么',key='reading_question',max_chars=4000)
            from luojia.embedding_workflow import remote_config
            vector_mode=False
            if remote_config(db) is not None:
                st.caption('默认在本机搜索正文，不发送向量请求。也可选择已建立索引的资料进行远程向量检索。')
                vector_mode=st.checkbox('本次使用云端向量检索（可选，需单独授权）',key='reading_remote_vector')
            if vector_mode:
                from luojia.scoped_workspace import scope_for
                from luojia.pages.embedding_consent import render_query_request
                if not selected:st.info('请明确选择本次使用的资料；不会自动扩大到整个知识库。')
                else:
                    render_query_request(db,question,scope_for(db,selected_filters),slot='reading_vector',filters=selected_filters,show_answer=True)
            else:
                _local_question(db,config,binding,question,selected_filters,available,signature)
        sid=st.session_state.get('reading_chat_id')
        if sid:_history(db,sid,selected_filters)
        with st.expander('以前的资料问答'):
            sessions=[s for s in ChatStore(db).sessions.list_recent(100) if is_local_text_chat(db,s.id)]
            if sessions:
                old=st.selectbox('选择问答记录',[s.id for s in sessions],format_func=lambda i:next(s.title+' · '+s.updated_label for s in sessions if s.id==i),key='reading_history')
                _history(db,old,None,prefix='old')
            else:st.caption('提问后会自动保存记录。')
        from luojia.embedding_workflow import remote_config
        if remote_config(db) is not None:
            from luojia.pages.embedding_consent import render_history
            render_history(db,key='reading_emb_history')


def _local_question(db,config,binding,question,selected_filters,available,signature):
    st.caption('每次仅根据所选资料的相关原文回答；旧问答不会发送给模型。')
    consent=st.checkbox('同意将本次问题和所选资料中的相关片段发送给当前模型（可能产生费用）',key='reading_consent_'+binding+'_'+signature)
    if st.button('根据所选资料回答',disabled=not config or not available or not question.strip() or not consent,key='reading_ask'):
        try:
            service=ReadingWorkspace(db)
            if not st.session_state.get('reading_chat_id'):
                st.session_state.reading_chat_id=service.new_chat(selected_filters)
                if st.session_state.get('reading_entry_session'):st.session_state.chat_session_id=st.session_state.reading_chat_id
            with st.spinner('正在从所选资料中查找答案…'):
                service.ask(st.session_state.reading_chat_id,question,confirmed=consent,expected_model=binding)
        except (ValueError,RagError,sqlite3.Error):st.warning('本次未能完成，请检查资料正文和模型配置；问答记录已保留。')


def _readonly_history(db,sid=None):
    sid=sid or st.session_state.get('reading_chat_id') or st.session_state.get('reading_entry_session')
    if sid and is_local_text_chat(db,sid) and ChatStore(db).sessions.get(sid):
        st.caption('以下是已保存的问答记录；不会使用失效资料继续提问。')
        _history(db,sid,None,prefix='archived')


def _history(db,sid,filters,*,prefix='current'):
    for message in ChatStore(db).history(sid):
        with st.chat_message(message.role):
            if message.is_failed:st.warning('这次回答未完成，请检查资料或模型后重新提问。')
            else:st.markdown(message.content)
            if message.role=='assistant' and not message.is_failed:
                from luojia.pages.research_notes import render_save
                render_save(db,message.id,slot='reading_'+prefix)
            citations=message.citations
            if type(citations) is not list:
                st.caption('有一条出处记录无法读取，回答正文仍然保留。');citations=[]
            for n,cite in enumerate(citations):
                if type(cite) is not dict or type(cite.get('filename')) is not str or 'index' not in cite or type(cite.get('excerpt','')) is not str:
                    st.caption('有一条出处记录不完整，回答正文仍然保留。');continue
                locator=cite.get('locator') or ''
                if type(locator) is not str:locator='来源位置无法读取'
                with st.expander('出处 '+str(cite['index'])+' · '+cite['filename']+' · '+locator):
                    st.caption('回答时的原文片段');st.text(cite.get('excerpt',''))
                    can_open=type(cite.get('document_id')) is int and cite['document_id']>0 and type(cite.get('chunk_uid')) is str and bool(cite['chunk_uid'])
                    if filters is not None and can_open and st.button('在原文中核对',key='reading_cite_'+prefix+str(message.id)+'_'+str(n)):
                        try:
                            engine=LocalText(db)
                            row=db.query_one('SELECT * FROM reading_chunks WHERE chunk_uid=?',(cite['chunk_uid'],))
                            doc=next((dict(d) for d in LibrarySearch(db).documents(filters) if d['id']==cite['document_id']),None)
                            if row is None or doc is None or not cite.get('excerpt') or not row['content'].startswith(cite['excerpt']):raise ValueError('原文版本已变化，请重新查找。')
                            hit=dict(chunk=dict(row),document=doc,score=cite.get('score',0));engine.validate(hit,filters=filters)
                            st.session_state.reading_pending_source=hit;st.session_state.reading_source_notice=True;st.rerun()
                        except (ValueError,sqlite3.Error) as exc:st.warning(str(exc))
