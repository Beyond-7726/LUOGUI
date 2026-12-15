"""模型管理主页面：对话模型 + Embedding，两个独立 Tab。"""

from __future__ import annotations

import streamlit as st

from luojia.pages.models_embedding import render_embedding_section
from luojia.pages.models_llm import render_llm_section
from luojia.security import storage_backend_name
from luojia.ui.components import page_header


def render(*, chrome: bool = True) -> None:
    for kind, msg in st.session_state.pop("_flash", []):
        getattr(st, kind)(msg)

    if chrome:
        page_header(
            "模型管理",
            "对话模型负责回答问题。向量模型负责为资料建立索引、查找相关原文。",
        )
    else:
        # 嵌在设置页 tab 里：外层已经有页头，这里只给一句说明。
        st.caption("对话模型负责回答问题。向量模型负责为资料建立索引、查找相关原文。")

    st.caption(f"密钥存储：{storage_backend_name()}")
    tab_llm, tab_emb = st.tabs(["对话模型", "向量模型"])
    with tab_llm:
        render_llm_section()
    with tab_emb:
        render_embedding_section()
