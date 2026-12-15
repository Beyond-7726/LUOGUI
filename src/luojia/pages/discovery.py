"""S4-B gated isolated-index UI. Does not create indexes or load a remote provider."""
import streamlit as st
from luojia.ui.components import page_header


def render(engine=None,db=None):
    if engine is None and db is not None:
        from luojia.pages.knowledge_relations import render as render_relations
        render_relations(db)
        return
    page_header('知识关联发现','以语义候选寻找线索，用双方原文核查关系。')
    st.markdown('<style>div[data-testid="stExpander"] details summary {background:#e7ddcd!important;color:#30261d!important} div[data-testid="stExpander"] details summary p {color:#30261d!important}</style>',unsafe_allow_html=True)
    st.info('分数仅用于候选排序，不是正确率、观点一致概率或证据强度。不会写入永久关系。')
    if engine is None:
        st.warning('当前入口尚未连接可证明版本与空间的只读生产索引。本阶段仅在显式隔离索引验证；不会自动重建普通索引或切换云端。')
        return
    documents={r['id']:r['filename']+' · '+r['course_name'] for r in engine.files.documents()}
    if not documents:st.info('隔离索引中没有资料。');return
    source=st.selectbox('源资料',list(documents),format_func=documents.get)
    mode=st.radio('候选层级',['document','chunk'],format_func=lambda k:'文档级' if k=='document' else '文本块级',horizontal=True)
    segment_id=None
    if st.checkbox('选择源文本块（长文档建议使用）',value=mode=='chunk'):
        try:
            segments=dict(engine.source_segments(source))
            segment_id=st.selectbox('源文本块',list(segments),format_func=lambda k:k+' · '+segments[k][:60])
        except ValueError as exc:st.error('源资料不可检索：'+str(exc));return
    top=st.number_input('Top-K',min_value=1,max_value=50,value=5)
    threshold=st.slider('余弦评分阈值',min_value=-1.0,max_value=1.0,value=.4,step=.05)
    st.caption('本地索引空间：'+engine.space.model+' · '+engine.space.model_revision+' · '+engine.space.fingerprint())
    if st.button('检索 / 重新检索',type='primary'):
        try:
            with st.spinner('核验索引与原文件，检索候选…'):
                st.session_state.discovery_result=engine.search(source,top_k=int(top),threshold=threshold,mode=mode,segment_id=segment_id)
        except ValueError as exc:st.error('检索未完成：'+str(exc));st.session_state.pop('discovery_result',None)
    result=st.session_state.get('discovery_result')
    if not result:return
    st.caption('文档得分取最高匹配块对；长文档可能更容易获得高分。没有自动重试。')
    with st.expander('未覆盖或排除的资料'):
        for row in result['skipped']:st.caption(str(row['document_id'])+' · '+row['reason'])
    if not result['candidates']:st.info('当前条件没有有效候选；不代表未覆盖资料中没有关联。')
    for i,hit in enumerate(result['candidates']):
        with st.expander(documents.get(hit['document_id'],'未知资料')+f" · 评分 {hit['score']:.4f}",expanded=True):
            try: analysis=engine.literal_analysis(hit)
            except ValueError:st.error('旧候选的原文件、来源或索引版本已失效，请重新检索。');continue
            st.caption('待审核关联候选 · 双方来源已复验 · 非AI事实结论')
            st.write('共同主题线索（仅字面）：'+('、'.join(analysis['shared_literal_terms']) or '没有可靠字面共同项；未自动推断主题。'))
            st.write('内容差异线索：左侧 '+str(analysis['left_only_literal_terms'])+'；右侧 '+str(analysis['right_only_literal_terms']))
            st.caption(analysis['interpretation']+' 互补信息：'+analysis['complementarity'])
            for side in analysis['sides']:
                d=side['document'];st.markdown('**'+d['filename']+'**')
                st.caption(f"文档 #{d['id']} · {d['course_name']} · {d['folder_path']} · 原文件Hash {d['actual_hash']} · Build {side['build_id']}")
                st.code(side['text'],language=None,height=180)
                for span in side['spans']:st.caption(f"SourceSpan {span['source_block_id']} [{span['start_offset']}, {span['end_offset']})")
                if st.button('查看原始资料',key=f"discover_open_{i}_{d['id']}"):
                    st.session_state.page='organization';st.session_state.pkm_view=d['id'];st.session_state.pkm_preview=d['id'];st.rerun()
