"""Explicit reviewed-clue conversion, with no provider calls or silent saves."""
from uuid import uuid4
import json
import streamlit as st
from luojia.knowledge_relations import KINDS
from luojia.relation_candidates import RelationCandidates
from luojia.saved_searches import canonical,digest


def show_origin(origin):
    if origin.get('kind')=='ai_pair_analysis':
        label='实际云端分析' if origin['origin']=='real_provider' else 'HTTP模拟分析'
        st.caption(label+' · '+origin['provider']+' / '+origin['model']+' · 双资料分析候选，经用户确认建立')
        with st.container():
            st.write(origin['candidate']['title']);st.write(origin['candidate']['description'])
            st.caption('分析 '+origin['run_id']+' · 候选 '+str(origin['index']+1)+' · 授权时间 '+origin['approved_at'])
        return
    st.caption('历史 AI 内容线索：来自两份资料的已审核建议；联系结论由用户确认，未经过跨资料模型分析。')
    for clue in origin['clues']:
        label='实际模型' if clue['provenance']=='real_ai_suggestion' else '模拟生成'
        st.write(clue['text'])
        st.caption(f"{label} · {clue['provider']} / {clue['model']} · 审核人 {clue['review']['actor']}")
        with st.container():
            st.write('原始建议：'+clue['original_payload']['text']);st.write('推荐理由：'+clue['reason'])
            st.caption('任务 '+clue['task_id']+' · 建议 '+clue['suggestion_id']+' · 审核事件 '+clue['review']['event_id'])


def render(repo):
    service=RelationCandidates(repo.db)
    cid=st.session_state.get('active_space')
    handoff=st.session_state.pop('relations_suggestion_handoff',None)
    if handoff:
        # Resolve only the selected metadata; never install or scan original files.
        row=repo.db.query_one('SELECT document_id FROM ai_org_suggestions WHERE suggestion_id=?',(handoff,)) if service.available() else None
        if row and cid is not None and repo.db.scalar('SELECT course_id FROM documents WHERE id=?',(row[0],),None)!=cid:
            st.warning('所选线索不在当前空间。')
            return
        if row:
            st.session_state.clue_doc=row[0];st.session_state.clue_left=handoff
            st.session_state.clue_pin=handoff
            st.session_state.clue_query='';st.session_state.clue_before=0
    with st.container():
        st.caption('先在「AI整理与审核」接受主题、知识点等内容建议，再选取两份资料的线索，核对原文后保存。此处不会调用模型。')
        if not service.available():st.info('尚未启用 AI 整理，仍可选择两份资料手动建立联系。');return
        query=st.text_input('搜索已审核线索或文件名',key='clue_query',max_chars=100)
        if st.button('显示全部资料线索',key='clue_all',disabled=not st.session_state.get('clue_doc')):
            st.session_state.pop('clue_doc',None);st.session_state.clue_before=0;st.rerun()
        context=(cid,query,st.session_state.get('clue_doc'))
        if context!=st.session_state.get('clue_list_context'):
            st.session_state.clue_list_context=context;st.session_state.clue_before=0
        rows,more=service.page(query,course_id=cid,document_id=st.session_state.get('clue_doc'),before=st.session_state.get('clue_before',0))
        # The handoff's own row remains selectable even beyond the first page.
        pinned=st.session_state.get('clue_pin') if not query and not st.session_state.get('clue_before') else None
        if pinned and all(r['suggestion_id']!=pinned for r in rows):
            item=repo.db.query_one('''SELECT s.suggestion_id,s.document_id,d.filename,json_extract(s.review_context,'$.payload.text') AS text
                FROM ai_org_suggestions s JOIN documents d ON d.id=s.document_id WHERE s.suggestion_id=?
                AND s.status IN ('accepted','modified_accepted') AND s.validity='current'
                AND s.kind IN ('overview','topic','keyword','knowledge_point','structure')''',(pinned,))
            if item and (cid is None or repo.db.scalar('SELECT course_id FROM documents WHERE id=?',(item['document_id'],),None)==cid):
                rows.insert(0,dict(item))
        labels={r['suggestion_id']:r['filename']+' · '+(r['text'] or '')[:100] for r in rows}
        if st.session_state.get('clue_left') not in labels:st.session_state.pop('clue_left',None)
        if not labels:st.info('没有匹配的已审核内容线索。可调整搜索或先审核 AI 建议。');return
        left=st.selectbox('左侧已审核线索',list(labels),format_func=labels.get,key='clue_left')
        a,b=st.columns(2)
        if a.button('最新线索',key='clue_latest',disabled=not st.session_state.get('clue_before')):
            st.session_state.clue_before=0;st.rerun()
        if b.button('更早的线索',key='clue_older',disabled=not more):
            st.session_state.clue_before=rows[-1]['cursor'];st.rerun()
        right_query=st.text_input('搜索另一份资料的已审核线索',key='clue_right_query',max_chars=100)
        others,right_more=service.page(right_query,course_id=cid,before=st.session_state.get('clue_right_before',0))
        if right_query!=st.session_state.get('clue_right_context'):
            st.session_state.clue_right_context=right_query;st.session_state.clue_right_before=0
            others,right_more=service.page(right_query,course_id=cid)
        did=next(r['document_id'] for r in rows if r['suggestion_id']==left)
        labels2={r['suggestion_id']:r['filename']+' · '+(r['text'] or '')[:100] for r in others if r['document_id']!=did}
        if st.session_state.get('clue_right') not in labels2:st.session_state.pop('clue_right',None)
        if labels2:right=st.selectbox('右侧已审核线索',list(labels2),format_func=labels2.get,key='clue_right')
        else:right=None;st.info('当前页没有另一份资料的已审核线索，请搜索或翻页。')
        a,b=st.columns(2)
        if a.button('另一侧最新线索',key='clue_right_latest',disabled=not st.session_state.get('clue_right_before')):
            st.session_state.clue_right_before=0;st.rerun()
        if b.button('另一侧更早线索',key='clue_right_older',disabled=not right_more):
            st.session_state.clue_right_before=others[-1]['cursor'];st.rerun()
        selection=[left,right]
        if selection!=st.session_state.get('clue_selection'):
            st.session_state.clue_selection=selection;st.session_state.pop('clue_loaded',None);st.session_state.pop('clue_preview',None)
        if st.button('核验并读取双方线索原文',key='clue_read',disabled=right is None):
            clues=[service.snapshot(i) for i in selection]
            st.session_state.clue_loaded=clues;st.session_state.clue_nonce=uuid4().hex;st.session_state.pop('clue_preview',None)
        clues=st.session_state.get('clue_loaded')
        if not clues:return
        indices=[]
        show_origin(dict(clues=clues))
        for side,clue in enumerate(clues):
            index=st.selectbox('左侧原文摘录' if side==0 else '右侧原文摘录',list(range(len(clue['evidence']))),
                format_func=lambda i,c=clue:c['evidence'][i]['quote'][:70],key=f'clue_quote_{side}_'+st.session_state.clue_nonce)
            st.code(clue['evidence'][index]['quote'],language=None);indices.append(index)
        kind=st.selectbox('确认的联系类型',list(KINDS),format_func=KINDS.get,key='clue_kind')
        title=st.text_input('联系名称',key='clue_title',max_chars=160)
        description=st.text_area('你确认的联系说明',key='clue_description',max_chars=4000)
        intent=digest(canonical([selection,indices,kind,title,description]))
        if intent!=st.session_state.get('clue_intent'):
            st.session_state.clue_intent=intent;st.session_state.pop('clue_preview',None)
        if st.button('预览转为长期联系',key='clue_preview_button',disabled=not title.strip()):
            prepared=service.prepare(repo,selection,indices)
            if prepared['origin']['clues']!=clues:raise ValueError('已审核线索发生变化，请重新读取双方线索。')
            st.session_state.clue_preview=repo.preview(*prepared['specs'],kind=kind,title=title,description=description,basis='synthesis',suggestion_ids=selection)
            row=repo.db.query_one('SELECT revision_id,payload_json FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 1',(st.session_state.clue_preview['relation_id'],))
            st.session_state.clue_expected=row['revision_id'] if row else None
            st.session_state.clue_existing_title=json.loads(row['payload_json'])['title'] if row else None
        preview=st.session_state.get('clue_preview')
        if not preview:return
        st.write('待保存：'+preview['payload']['title']+' · '+KINDS[kind])
        st.write(preview['payload']['description'])
        if st.session_state.get('clue_expected'):
            st.warning('已有同类联系：'+st.session_state.clue_existing_title+'。本次确认将保存新版本，保留旧内容；归档的联系会恢复为使用中。')
        st.caption('将保存上方双方连续原文、AI线索及审核快照。关系结论由你确认；单份资料的AI建议不证明跨资料联系。')
        consent=st.checkbox('已核对双方原文和 AI 线索，确认建立长期联系',key='clue_consent_'+preview['preview_hash'])
        if st.button('确认转为长期联系',key='clue_save',disabled=not consent):
            key=st.session_state.setdefault('clue_request_'+preview['preview_hash'],uuid4().hex)
            root=repo.save(preview,request_key=key,confirmed=consent,expected_revision_id=st.session_state.get('clue_expected'))
            st.session_state.relation_id=root;st.session_state.pop('clue_preview',None)
            st.session_state.relations_flash='长期联系已保存，双方AI线索与审核快照已保留。';st.rerun()
