"""Space-owned notes and relation maintenance; preserve legacy research packs."""
import sqlite3
import streamlit as st


def render(db,cid):
    from luojia.pages.research_notes import render_library
    notes,links,packs=st.tabs(['知识笔记','知识联系','研究资料包'],key='research_section',on_change='rerun')
    if notes.open:
        with notes:render_library(db,course_id=cid)
        return
    if links.open:
        with links:_links(db)
        return
    with packs:_packs(db,cid)


def _links(db):
    from luojia.knowledge_relations import KnowledgeRelations
    from luojia.pages.knowledge_relations import _library
    repo=KnowledgeRelations(db)
    if not repo.available():
        st.info('当前空间还没有启用知识联系。')
        return
    try:_library(repo)
    except (ValueError,OSError,sqlite3.Error) as exc:st.error('联系操作未完成：'+str(exc))


def _packs(db,cid):
    from luojia.research_packs import ResearchPacks
    from luojia.pages.research_packs import _detail
    service=ResearchPacks(db)
    if not service.available():st.info('还没有研究资料包。可从笔记或知识联系加入资料包草稿。');return
    # Resolve frozen asset references against current ownership, before LIMIT.
    rows=db.query('''SELECT r.pack_id,json_extract(r.payload_json,'$.title') AS title FROM research_pack_versions r
        WHERE r.revision=(SELECT MAX(x.revision) FROM research_pack_versions x WHERE x.pack_id=r.pack_id)
        AND NOT EXISTS(SELECT 1 FROM json_each(r.payload_json,'$.assets') a WHERE
            (json_extract(a.value,'$.ref.kind')='note' AND NOT EXISTS(
                SELECT 1 FROM research_note_catalog n WHERE n.note_id=json_extract(a.value,'$.ref.id') AND n.course_id=?))
            OR (json_extract(a.value,'$.ref.kind')='relation' AND (
                NOT EXISTS(SELECT 1 FROM documents d WHERE d.id=json_extract(a.value,'$.record.payload.sides[0].document.id') AND d.course_id=?)
                OR NOT EXISTS(SELECT 1 FROM documents d WHERE d.id=json_extract(a.value,'$.record.payload.sides[1].document.id') AND d.course_id=?))))
        ORDER BY r.seq DESC LIMIT 100''',(cid,cid,cid))
    if not rows:st.info('当前空间还没有研究资料包；历史混合空间资料包保留在原成果管理中。');return
    labels={r['pack_id']:r['title'] for r in rows}
    selected=st.selectbox('当前空间资料包（最近100份）',list(labels),format_func=labels.get)
    _detail(service,selected)
