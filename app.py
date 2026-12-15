"""洛龟 LuoGui —— 应用入口。

启动： streamlit run app.py
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

# 让 src/ 可被导入（streamlit 从项目根目录运行时）
SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import streamlit as st  # noqa: E402

from luojia.config import APP_NAME, APP_NAME_EN, DISPLAY_VERSION  # noqa: E402
from luojia.db import get_db  # noqa: E402
from luojia.logging_config import setup_logging  # noqa: E402
from luojia.ui import inject_theme  # noqa: E402

setup_logging()
BRAND_ICON = base64.b64encode((Path(__file__).resolve().parent / "assets" / "brand.png").read_bytes()).decode("ascii")

st.set_page_config(
    page_title=f"{APP_NAME} · {APP_NAME_EN}",
    page_icon=str(Path(__file__).resolve().parent / "assets" / "brand.png"),
    layout="wide",
    initial_sidebar_state="expanded",
)

inject_theme()

# ---------------------------------------------------------------- 初始化
db = get_db()  # 首次调用会建表并写入默认 Embedding 配置


@st.cache_resource(show_spinner=False)
def _startup_maintenance() -> list[str]:
    """进程级一次性自检：仅核对 SQLite 中断状态，不打开向量客户端。

    用 ``cache_resource`` 保证整个进程只跑一次，页面重跑不会重复执行。
    清理失败不应阻止应用启动，因此整段用 try 包住。
    """
    try:
        from luojia.indexing import IndexingPipeline

        return IndexingPipeline().startup_cleanup()
    except Exception:  # noqa: BLE001 - 自检失败不影响使用
        return []


_startup_maintenance()


@st.cache_resource(show_spinner=False)
def _task_runtime_boot() -> dict:
    """Phase 5.2 G1.2：启动时恢复被中断的后台任务。

    三件事：把租约过期的任务重新排队（``requeue_expired``）、
    数一遍「还有多少活等着跑」（``pending``）、有活就拉起 worker。
    表没初始化时什么都不做——不静默建表。

    **判据是 ``pending`` 而不是 ``requeued``**：``requeued`` 只统计租约过期的
    ``running``/``retrying``，管不到「提交之后 worker 就没了」的 ``waiting``
    （那种任务从没设过租约，谈不上过期）。只看 ``requeued`` 会导致：
    关掉应用再打开，队列里的任务一条都不动，用户必须手动点「启动 Worker」。

    判定逻辑本身在 ``luojia.taskruntime.boot.revive``（可单测）；
    这里只负责「进程内只跑一次」和「失败不挡住应用」。

    用 ``cache_resource`` 保证进程内只跑一次：每次页面重跑都去扫一遍任务表
    既浪费又可能和 worker 抢写锁。
    """
    try:
        from luojia.taskruntime.boot import revive

        return revive(db)
    except Exception as exc:  # noqa: BLE001 - 启动恢复失败不能挡住应用
        return {"error": f"{type(exc).__name__}: {exc}"}


_task_runtime_boot()


# ---------------------------------------------------------------- 页面定义
from luojia.pages.spaces import NAV
PAGES = [*NAV,('settings','设置',':material/settings:')]

if "page" not in st.session_state:
    st.session_state.page = "kb"


def _goto(page_key: str) -> None:
    st.session_state.pop('related_origin',None)
    from luojia.workspace_navigation import _remember_library,return_to_library
    if st.session_state.get('page') in ('organization','kb'):_remember_library(st.session_state)
    if page_key=='discovery':
        from luojia.pages.spaces import new_discovery
        new_discovery()
    if page_key=='kb':
        st.session_state.pop('active_space',None)
        st.session_state.pop('kb_course_id',None)
    st.session_state.page = page_key


# ---------------------------------------------------------------- 侧边栏
with st.sidebar:
    st.markdown(
        f"""<div class="lj-brand">
              <img src="data:image/png;base64,{BRAND_ICON}" alt="" width="46" height="46">
              <div>
                <div class="lj-brand-name">{APP_NAME}</div>
                <div class="lj-brand-sub">LuoGui</div>
              </div>
            </div>""",
        unsafe_allow_html=True,
    )

    # 全局工作空间切换：放在导航上方，任何页面都能看到并切换，
    # 不必先回资料空间首页，也不用滚到侧边栏底部。
    from luojia.pages.spaces import space_switcher
    space_switcher(db)
    st.divider()

    for key, label, icon in PAGES:
        active_page='kb' if st.session_state.page in ('organization','reading','library_search') else st.session_state.page
        is_active = active_page == key or (active_page=='space_map' and key=='discovery')
        st.button(
            label,
            icon=icon,
            key=f"nav_{key}",
            use_container_width=True,
            type="primary" if is_active else "secondary",
            on_click=_goto,
            args=(key,),
        )


# ---------------------------------------------------------------- 路由
def _render(page_key: str) -> None:
    from luojia.pages import spaces
    if page_key in ('kb','home'):
        spaces.render(db);return
    if page_key=='space_import':spaces.render_import(db);return
    if page_key in ('organization','chat','discovery','space_map','space_notes','space_index'):
        # 资料库/对话/发现支持「全部空间」；图谱、笔记、索引必须有具体空间。
        # 资料库管理页自带 breadcrumb + 返回按钮，chrome=False 避免同一页出现两份导航。
        cid=spaces.require_current(db,allow_all=page_key in ('organization','chat','discovery'),
                                   chrome=page_key!='organization')
        if page_key in ('space_map','space_notes','space_index') and not cid:return
        if page_key=='space_index':
            from luojia.pages.knowledge_base import _render_course_detail
            from luojia.repositories import CourseRepository
            _render_course_detail(db,CourseRepository(db),CourseRepository(db).get(cid));return
        if page_key=='space_map':
            st.session_state.page='discovery'
            st.session_state.relations_tab='我的图谱'
            from luojia.pages.knowledge_relations import render as render_discovery
            render_discovery(db)
            return
        if page_key=='space_notes':
            from luojia.pages.space_assets import render
            render(db,cid);return
    if page_key=='settings':
        # Phase 5.1 方案 A：设置页单层 8 tab，不再有外层分区，也不再需要 settings_section。
        from luojia.pages.settings import render
        render();return
    if page_key=='task_center':
        # Phase 5.2 G1.2：全局任务中心。不属于任何空间，不传 db（自己取单例）。
        from luojia.pages.task_center import render
        render();return
    if page_key == 'batch_filing':
        from luojia.pages import batch_filing
        batch_filing.render()
        return
    if page_key == 'reading':
        from luojia.pages import reading
        reading.render()
        return
    if page_key == 'saved_searches':
        from luojia.pages import saved_searches
        saved_searches.render()
        return
    if page_key == 'library_search':
        from luojia.pages import library_search
        library_search.render()
        return
    if page_key == 'library_status':
        from luojia.pages import library_status
        library_status.render()
        return
    if page_key == "home":
        from luojia.pages import home

        home.render()
    elif page_key == "kb":
        from luojia.pages import knowledge_base

        knowledge_base.render()
    elif page_key == "organization":
        from luojia.pages import organization

        for old in ('pkm_import_open','kb_course_browser','kb_course_id'):st.session_state.pop(old,None)
        organization.render()
    elif page_key == "suggestions":
        from luojia.pages import suggestion_center

        suggestion_center.render()
    elif page_key == "duplicates":
        from luojia.pages import duplicate_center

        duplicate_center.render()
    elif page_key == "discovery":
        from luojia.pages import discovery

        discovery.render(db=db)
    elif page_key == "chat":
        from luojia.pages import chat

        chat.render()
    elif page_key == "study":
        from luojia.pages import study

        study.render()
    elif page_key == "models":
        from luojia.pages import models

        models.render()
    elif page_key == "settings":
        from luojia.pages import settings

        settings.render()
    else:
        st.error("页面不存在")


_render(st.session_state.page)

with st.sidebar:
    st.divider()
    st.caption(f'{DISPLAY_VERSION}')

