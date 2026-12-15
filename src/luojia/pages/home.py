"""首页：学习入口和课程概览。"""

from __future__ import annotations

import streamlit as st

from luojia.db import get_db
from luojia.repositories import CourseRepository, DocumentRepository
from luojia.ui.components import course_item, empty_state, human_size, page_header


def _open_page(page: str) -> None:
    if page=='kb':
        from luojia.workspace_navigation import return_to_library
        return_to_library(st.session_state)
        for key in ('pkm_view','pkm_preview'):st.session_state.pop(key,None)
    st.session_state.page = page


def render() -> None:
    db = get_db()
    courses = CourseRepository(db).list_all()
    document_count, total_bytes = DocumentRepository(db).total_counts()

    page_header("学习工作台", "整理课程资料，提问并查看原文出处。")
    ask, library, settings = st.columns(3)
    with ask:
        st.button("开始问答", icon=":material/chat:", type="primary", use_container_width=True,
                  on_click=_open_page, args=("chat",))
    with library:
        st.button("我的知识库", icon=":material/folder_open:", use_container_width=True,
                  on_click=_open_page, args=("kb",))
    with settings:
        st.button("模型管理", icon=":material/tune:", use_container_width=True,
                  on_click=_open_page, args=("models",))

    st.subheader("当前知识库")
    if not courses:
        empty_state("📚", "打开「我的知识库」，创建知识库并上传资料。")
    for course in courses[:5]:
        metadata = f"{course.document_count} 份资料 · {course.chunk_count} 条片段"
        st.markdown(
            course_item(course.icon, course.name, course.description, metadata),
            unsafe_allow_html=True,
        )

    st.caption(f"{len(courses)} 门课程 · {document_count} 份资料 · 本地占用 {human_size(total_bytes)}")

    with st.expander("首次使用"):
        st.markdown(
            "1. 在「我的知识库」新建或打开一个知识库，再上传资料。\n"
            "2. 在「模型管理」配置对话模型并测试连接。\n"
            "3. 打开「AI 智能问答」，选择检索范围后提问。"
        )
