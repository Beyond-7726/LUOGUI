"""Local search workspace; scope is visible and never implies scoped AI Q&A."""
import sqlite3
import streamlit as st
from luojia.db import get_db
from luojia.library_search import LibrarySearch
from luojia.ui.components import page_header
from luojia.workspace_navigation import show_original


def render(db=None):
    db=db if db is not None else get_db()
    page_header('资料内容检索','在统一资料范围内检索，不调用对话模型。')
    st.markdown('<style>div[data-testid="stExpander"] details summary,div[data-testid="stExpander"] details summary p{background:var(--lj-surface)!important;color:var(--lj-ink)!important}</style>',unsafe_allow_html=True)
    if st.button('返回资料库',key='ls_return'):
        from luojia.workspace_navigation import return_to_library
        return_to_library(st.session_state);st.rerun()
    filters=st.session_state.get('library_search_filters',{})
    descriptions=[]
    if filters.get('query'):descriptions.append('文件名包含「'+filters['query']+'」')
    if filters.get('unfiled'):descriptions.append('未归档')
    if filters.get('folder_id'):descriptions.append('选定文件夹'+('及子文件夹' if filters.get('include_descendants') else ''))
    if filters.get('tag_ids'):descriptions.append('同时含选定的 '+str(len(filters['tag_ids']))+' 个标签')
    if filters.get('course_id'):descriptions.append('选定课程')
    if filters.get('file_type'):descriptions.append(filters['file_type']+' 文件')
    if 'document_ids' in filters:descriptions.append('限定 '+str(len(filters['document_ids']))+' 份文档')
    st.caption('检索范围：'+(' · '.join(descriptions) or '全部资料')+'；关键词评分是BM25排序分，不是语义相似度或正确率。')
    st.info('普通分块快照可能经过解析清理。关键词至少3个连续字符。语义/混合仅在显式连接的本地索引中运行；受限问答入口锁定本页资料范围，资料详情中的旧问答入口仍按课程。')
    if st.button('清除检索范围',key='ls_clear'):
        st.session_state.library_search_filters={}
        st.session_state.pop('library_search_result',None)
        st.session_state.pop('ls_restrict_documents',None);st.session_state.pop('ls_document_ids',None)
        st.rerun()
    query=st.text_input('查找资料正文',key='ls_query')
    top=st.number_input('最多显示片段数',min_value=1,max_value=50,value=10)
    engine=LibrarySearch(db)
    try:documents={d['id']:d['filename'] for d in engine.documents({k:v for k,v in filters.items() if k!='document_ids'})}
    except (ValueError,sqlite3.Error):st.error('资料范围无法读取，请返回资料库重新筛选。');return
    if 'ls_restrict_documents' not in st.session_state:st.session_state.ls_restrict_documents='document_ids' in filters
    if 'ls_document_ids' not in st.session_state:st.session_state.ls_document_ids=filters.get('document_ids',[])
    if st.checkbox('进一步限定具体文档',key='ls_restrict_documents'):
        st.session_state.ls_document_ids=[i for i in st.session_state.get('ls_document_ids',[]) if i in documents]
        selected=st.multiselect('本次检索文档（空选择不检索）',list(documents),format_func=documents.get,key='ls_document_ids')
        filters={**filters,'document_ids':selected}
    else:filters={k:v for k,v in filters.items() if k!='document_ids'}
    st.session_state.library_search_filters=filters
    backend=getattr(db,'s5_retriever',None)
    mode=st.radio('检索方式',['keyword','semantic','hybrid'],format_func=lambda v:{'keyword':'关键词','semantic':'语义（本地）','hybrid':'混合（本地）'}[v],key='ls_mode')
    if mode!='keyword' and backend is None:st.warning('本地向量入口尚未受控启用，不会打开旧索引或切云端。')
    if st.button('检索正文',key='ls_search'):
        try:
            with st.spinner('检索本地内容…'):
                if mode=='keyword':result=engine.search(query,filters=filters,top_k=int(top))
                elif backend is not None:result=backend.search(query,filters=filters,mode=mode,top_k=int(top))
                else:raise ValueError('受控向量入口未启用。')
                st.session_state.library_search_result=result
        except (ValueError,sqlite3.Error):
            st.session_state.pop('library_search_result',None)
            st.error('检索未完成：范围可能失效、查询过短或词法索引不可读。请检查后重试；没有扩大范围。')
    result=st.session_state.get('library_search_result')
    if not result:return
    for warning in result.get('warnings',[]):st.warning(warning)
    st.caption('本次结果：'+{'keyword':'关键词','semantic':'语义','hybrid':'混合'}[result.get('mode','keyword')]+'；切换选项后需重新检索才会更新结果。')
    if st.button('仅用这批筛选资料问答',key='ls_scoped_chat'):
        from luojia.scoped_workspace import new_scoped_chat
        try:
            st.session_state.chat_session_id=new_scoped_chat(db,result['filters']);st.session_state.page='chat';st.rerun()
        except (ValueError,sqlite3.Error) as exc:st.error(str(exc))
    from luojia.saved_searches import SavedSearches,canonical,digest,snapshot_binding
    from uuid import uuid4
    saved=SavedSearches(db)
    if saved.available() and result['hits'] and result.get('mode','keyword')=='keyword':
        with st.expander('保存这次检索的片段与备注'):
            ids=[h['chunk']['chunk_uid'] for h in result['hits']]
            labels={h['chunk']['chunk_uid']:h['document']['filename']+' · '+str(h['chunk'].get('locator') or '文本片段') for h in result['hits']}
            picked=st.multiselect('选择保存片段（最多10条）',ids,format_func=labels.get,key='ls_save_picked')
            title=st.text_input('结果标题',key='ls_save_title',max_chars=160)
            note=st.text_area('你的备注（与原文分开保存）',key='ls_save_note',max_chars=4000)
            if st.button('保存选中结果',key='ls_save',disabled=not 1<=len(picked)<=10 or not title.strip()):
                expected={h['chunk']['chunk_uid']:snapshot_binding(h) for h in result['hits'] if h['chunk']['chunk_uid'] in picked}
                intent=digest(canonical(dict(title=title,note=note,query=result['query'],filters=result['filters'],chunk_uids=picked,expected_snapshots=expected)))
                attempt=st.session_state.get('ls_save_attempt')
                if not attempt or attempt['intent']!=intent:
                    attempt=dict(intent=intent,key=uuid4().hex);st.session_state.ls_save_attempt=attempt
                try:
                    identifier=saved.save(request_key=attempt['key'],title=title,note=note,query=result['query'],filters=result['filters'],chunk_uids=picked,expected_snapshots=expected)
                    st.session_state.saved_result_id=identifier
                    st.session_state.saved_assets_view='检索片段'
                    st.session_state.page='saved_searches';st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:st.error('保存失败，选择与备注保留：'+str(exc))
    elif not saved.available():
        st.caption('结果保存扩展尚未启用；不会自动升级数据库。')
        if st.button('启用片段与笔记保存',key='ls_enable_assets'):
            from luojia.research_notes import ResearchNotes
            ResearchNotes(db).enable(confirmed=True);st.rerun()

    st.caption(f"本次范围 {result['document_count']} 份资料 · 查询：{result['query']}")
    if not result['hits']:st.info('当前范围没有关键词命中；不代表没有语义相关资料。')
    for i,hit in enumerate(result['hits']):
        doc,chunk=hit['document'],hit['chunk']
        with st.expander(doc['filename']+' · '+doc['course_name'],expanded=True):
            st.caption('普通分块快照 · '+('BM25 ' if result.get('mode','keyword')=='keyword' else '余弦评分（混合按RRF重排） ')+str(hit['score'])+' · '+str(chunk.get('locator') or '无精确定位'))
            st.code(chunk['content'],language=None)
            if st.button('核实并查看原文',key=f'ls_open_{i}'):
                try:
                    identifier=engine.validate(hit,filters=result['filters'])
                    show_original(st.session_state,identifier);st.rerun()
                except (ValueError,sqlite3.Error,OSError) as exc:
                    st.error('原文核验失败，请重新检索：'+str(exc))
