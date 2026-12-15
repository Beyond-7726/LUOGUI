"""Literal source-anchored focused relations and bounded saved-relation graph."""
import streamlit as st
from uuid import uuid4
from luojia.knowledge_relations import KINDS,BASES
from luojia.relation_focus import FOCUS_KINDS,graph
from luojia.organization import OrganizationRepository
from luojia.saved_searches import canonical,digest


def render(repo):
    seed=st.session_state.get('relations_edit_seed')
    if seed and 'focus' in seed['payload']:
        st.session_state.pop('relations_edit_seed',None)
        for k in ('relations_edit_root','relations_expected','relations_catalogs','relations_preview'):st.session_state.pop(k,None)
        p=seed['payload'];st.session_state.focus_edit=seed
        st.session_state.focus_title=p['title'];st.session_state.focus_description=p['description'];st.session_state.focus_kind=p['relation_type'];st.session_state.focus_basis=p['basis']
        st.session_state.focus_query=''
        for n in range(2):
            st.session_state[f'focus_doc_{n}']=p['sides'][n]['document']['id']
            st.session_state[f'focus_type_{n}']=p['focus'][n]['kind'];st.session_state[f'focus_text_{n}']=p['focus'][n]['text']
        for k in ('focus_catalogs','focus_preview'):st.session_state.pop(k,None)
    elif seed:
        for k in ('focus_edit','focus_catalogs','focus_preview'):st.session_state.pop(k,None)
    editing=st.session_state.get('focus_edit')
    with st.expander('概念与知识点联系',expanded=bool(editing),key='focus_editor_panel'):
        st.caption('名称必须逐字出现在本侧摘录中；保留Unicode原文位置。同名概念按资料区分，不自动合并或判断同义。可在同一资料内联系不同概念。')
        if editing:
            st.caption('更新保留旧证据与历史。资料、端点名称和类型固定；需要改变端点时请取消更新后新建。')
            if st.button('取消概念联系更新',key='focus_cancel'):
                for k in ('focus_edit','focus_catalogs','focus_preview'):st.session_state.pop(k,None)
                st.rerun()
        query=st.text_input('查找概念来源资料',key='focus_query',disabled=bool(editing))
        docs,total=OrganizationRepository(repo.db).list_documents(query=query,limit=500)
        labels={d['id']:d['filename'] for d in docs}
        if editing:
            labels={}
            for s in editing['payload']['sides']:
                did=s['document']['id'];r=repo.db.query_one('SELECT filename FROM documents WHERE id=?',(did,))
                if r:labels[did]=r[0]
            if len(labels)!=len({s['document']['id'] for s in editing['payload']['sides']}):st.info('原资料已缺失，可保留历史或归档此联系。');return
        elif total>500:st.caption('显示前500份，请缩小文件名搜索。')
        if not labels:st.info('请先导入资料，或调整搜索。');return
        ids=[];queries=[];focus=[]
        for n,col in enumerate(st.columns(2)):
            with col:
                key=f'focus_doc_{n}'
                if st.session_state.get(key) not in labels:st.session_state.pop(key,None)
                did=st.selectbox('左侧来源资料' if n==0 else '右侧来源资料',list(labels),index=0 if n==0 or len(labels)==1 else 1,format_func=labels.get,key=key,disabled=bool(editing));ids.append(did)
                queries.append(st.text_input('左侧定位关键词' if n==0 else '右侧定位关键词',key=f'focus_search_{n}',max_chars=100))
                kind=st.selectbox('左侧端点类型' if n==0 else '右侧端点类型',list(FOCUS_KINDS),format_func=FOCUS_KINDS.get,key=f'focus_type_{n}',disabled=bool(editing))
                value=st.text_input('左侧原文概念/知识点' if n==0 else '右侧原文概念/知识点',key=f'focus_text_{n}',max_chars=300,disabled=bool(editing))
                st.caption('概念最多100字；知识点最多300字，必须逐字出现在摘录中。')
                focus.append(dict(kind=kind,text=value))
        context=[ids,queries]
        if context!=st.session_state.get('focus_context'):
            st.session_state.focus_context=context;st.session_state.pop('focus_catalogs',None);st.session_state.pop('focus_preview',None)
        if st.button('读取概念联系双方原文',key='focus_read'):
            st.session_state.focus_catalogs=[repo.catalog(d,q) for d,q in zip(ids,queries)]
            st.session_state.focus_nonce=uuid4().hex;st.session_state.pop('focus_preview',None)
        catalogs=st.session_state.get('focus_catalogs')
        if not catalogs:return
        specs=[]
        for n,(col,cat) in enumerate(zip(st.columns(2),catalogs)):
            with col:
                blocks={b['source_block_id']:b for b in cat['blocks']}
                if not blocks:st.info('没有匹配原文，请调整定位关键词后重新读取。');return
                if cat['truncated']:st.caption('显示前200个匹配段落。')
                bid=st.selectbox('左侧概念证据段落' if n==0 else '右侧概念证据段落',list(blocks),format_func=lambda k,bs=blocks:bs[k]['text_snapshot'][:70],key=f'focus_block_{n}_'+st.session_state.focus_nonce)
                quote=st.text_area('左侧概念证据摘录' if n==0 else '右侧概念证据摘录',value=blocks[bid]['text_snapshot'][:2000],max_chars=8000,key=f'focus_quote_{n}_'+bid+'_'+st.session_state.focus_nonce)
                specs.append(dict(document_id=ids[n],block_id=bid,quote=quote))
        kind=st.selectbox('概念联系类型',list(KINDS),format_func=KINDS.get,key='focus_kind',disabled=bool(editing))
        title=st.text_input('概念联系标题',key='focus_title',max_chars=160)
        description=st.text_area('概念联系说明',key='focus_description',max_chars=4000)
        basis=st.selectbox('概念联系判断依据',list(BASES),format_func=BASES.get,key='focus_basis')
        intent=digest(canonical([specs,focus,kind,title,description,basis]))
        if intent!=st.session_state.get('focus_intent'):
            st.session_state.focus_intent=intent;st.session_state.pop('focus_preview',None)
        if st.button('预览概念联系',key='focus_prepare',disabled=not title.strip()):
            st.session_state.focus_preview=repo.preview(*specs,kind=kind,title=title,description=description,basis=basis,focus=focus)
        preview=st.session_state.get('focus_preview')
        if not preview:return
        for n,f in enumerate(preview['payload']['focus']):
            st.write(('左侧：' if n==0 else '右侧：')+FOCUS_KINDS[f['kind']]+' · '+f['text'])
            st.caption(f"原文位置 [{f['span']['start_offset']}, {f['span']['end_offset']}) · Unicode码点")
        st.caption('确认名称出现于原文不等于证明双方关系。相同资料、端点类型、逐字名称与联系类型视为同一联系；其他判断请更新说明。')
        consent=st.checkbox('已核对双方概念定位，确认保存联系',key='focus_consent_'+preview['preview_hash'])
        if st.button('确认保存概念联系',key='focus_save',disabled=not consent):
            key=st.session_state.setdefault('focus_request_'+preview['preview_hash'],uuid4().hex)
            root=repo.save(preview,request_key=key,confirmed=consent,expected_revision_id=editing['revision_id'] if editing else None)
            st.session_state.relation_id=root
            for k in ('focus_edit','focus_preview'):st.session_state.pop(k,None)
            st.session_state.relations_flash='概念/知识点联系已保存，双方原文定位和历史已保留。';st.rerun()


def show_graph(repo,rows):
    from luojia.knowledge_map import graph_data
    from luojia.pages.knowledge_map import render as render_map
    from luojia.workspace_navigation import show_original

    if not rows:
        st.info('暂无可绘制的联系。')
        return
    items=[]
    for row in rows:
        p=row['payload']
        concepts=[f['text'] for f in p.get('focus') or []]
        if not concepts and p['relation_type']=='prerequisite':
            concepts=['先学','后学']
        items.append(dict(id=row['relation_id'],revision=row['revision_id'],title=p['title'],sides=p['sides'],
                          relationship=p.get('relationship') or KINDS[p['relation_type']],concepts=concepts))
    identity=digest(canonical([(r['relation_id'],r['revision_id']) for r in rows]))
    root='已归档联系' if rows[0]['payload']['status']=='archived' else '已保存联系'
    clicked=render_map(graph_data(root,items),key='links_graph_'+identity).clicked
    for item in items:
        rid=item['id']
        if clicked in (rid,rid+':c0',rid+':c1'):
            st.session_state.relations_branch=rid
            st.rerun()
        for i,side in enumerate(item['sides']):
            doc=side['document']['id']
            if clicked==f'source:{doc}:{rid}':
                check=repo.check(rid,item['revision'])[i]
                if not check['valid']:
                    st.warning(check['reason'])
                    return
                show_original(st.session_state,doc)
                st.rerun()
    # Keep the original directed, document-scoped DOT export for external tools.
    saved=st.session_state.get('relations_graph')
    if not saved or saved['identity']!=identity:
        saved=dict(identity=identity,dot=graph(rows))
        st.session_state.relations_graph=saved
    st.download_button('导出本页联系图 DOT',saved['dot'],file_name='knowledge-relations.dot',
                       mime='text/vnd.graphviz',key='focus_graph_download')
