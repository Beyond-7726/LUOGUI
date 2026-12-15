"""Saved keyword snapshots, with explicit current-source checks on demand."""
import sqlite3
import streamlit as st
from luojia.db import get_db
from luojia.saved_searches import SavedSearches
from luojia.library_search import LibrarySearch
from luojia.ui.components import back_button, breadcrumb, page_header
from luojia.workspace_navigation import show_original


def _render_keywords(db=None):
    db=db if db is not None else get_db();repo=SavedSearches(db)
    if not repo.available():
        st.info('当前数据库尚未启用结果保存扩展。本页面不会自动升级真实数据库。')
        if st.button('启用片段与笔记保存',key='saved_enable_assets'):
            from luojia.research_notes import ResearchNotes
            ResearchNotes(db).enable(confirmed=True);st.rerun()
        return
    try:
        before=st.session_state.get('saved_before',0)
        rows,more=repo.page(before=before)
        for row in rows:
            p=row['payload']
            if st.button(p['title']+' · '+p['created_at'][:10],key='saved_view_'+row['result_id']):
                st.session_state.saved_result_id=row['result_id']
        left,right=st.columns(2)
        # 「返回最新一页」是分页语义，和「返回上一级」混在一起会被误认为离开本页。
        if left.button('回到第 1 页',disabled=not before,key='saved_page_first'):
            st.session_state.saved_before=0;st.rerun()
        if right.button('更早的结果',disabled=not more):
            st.session_state.saved_before=rows[-1]['seq'];st.rerun()
        if not rows:st.info('还没有保存的检索结果。请从资料内容检索选择片段保存。')
        identifier=st.session_state.get('saved_result_id')
        if not identifier:return
        record=repo.get(identifier);payload=record['payload']
        st.subheader(payload['title'])
        st.warning('历史检索快照 · 当前来源尚未核验。原文或整理归属可能已变化。')
        st.caption('当时查询：'+payload['query']+' · 保存时间：'+payload['created_at'])
        st.markdown('**你的备注（不是原文）**');st.write(payload['note'] or '未填写备注')
        if st.button('核验当前引用',key='saved_check'):
            with st.spinner('核验当前资料…'):checks=repo.check(identifier)
            for check in checks:
                (st.success if check['valid'] else st.warning)(check['reason'])
        for i,hit in enumerate(payload['hits']):
            st.markdown('**'+hit['document']['filename']+'**')
            st.caption('保存时的普通分块快照 · '+str(hit['chunk'].get('locator') or '无精确定位'))
            st.code(hit['chunk']['content'],language=None)
            if st.button('核实并打开当前原文',key=f'saved_open_{i}'):
                LibrarySearch(db).validate(hit,filters=payload['filters'])
                show_original(st.session_state,hit['document']['id']);st.rerun()
    except (ValueError,sqlite3.Error,OSError) as exc:
        st.error('未完成操作；已保存历史不会被覆盖：'+str(exc))


def render(db=None):
    db=db if db is not None else get_db()
    if st.session_state.get('related_origin') and st.button('返回刚才的资料',key='related_return'):
        from luojia.pages.related_assets import return_to_source
        return_to_source(st.session_state);st.rerun()
    target=st.session_state.pop('saved_assets_target',None)
    if target in ('检索片段','研究笔记','研究资料包','练习试卷'):st.session_state.saved_assets_view=target
    # 二级页：从「资料内容检索 / 研究笔记 / 资料包」进来，返回上一级回到资料库。
    breadcrumb('资料库','已保存成果')
    if back_button('← 返回资料库','kb',key='saved_back'):return
    page_header('成果库','查看已保存的试卷、片段、笔记和资料包。')
    view=st.radio('查看内容',['检索片段','研究笔记','研究资料包','练习试卷'],horizontal=True,key='saved_assets_view')
    if view=='练习试卷':
        from luojia.pages.exam import library
        library(db,st.session_state.get('active_space'))
    elif view=='检索片段':_render_keywords(db)
    elif view=='研究笔记':
        from luojia.pages.research_notes import render_library
        render_library(db)
    else:
        from luojia.pages.research_packs import render as render_packs
        render_packs(db)
