"""设置与关于页面：环境自检、数据目录、版本信息。"""

from __future__ import annotations

import os
import platform
import sys

import streamlit as st

from luojia.config import (
    APP_NAME,
    APP_NAME_EN,
    DISPLAY_VERSION,
    CHROMA_DIR,
    DATA_DIR,
    DB_PATH,
    UPLOAD_DIR,
    UPLOAD_EXTENSIONS,
)
from luojia.db import get_db
from luojia.security import storage_backend_name
from luojia.ui.components import human_size, page_header
from luojia.ui.theme import render_appearance


def _check(label: str, ok: bool, detail: str = "") -> None:
    icon = "✅" if ok else "❌"
    st.markdown(
        f'<div class="lj-course" style="padding:.55rem .85rem;margin-bottom:.4rem;">'
        f'<div style="flex:1;font-size:.84rem;color:var(--lj-ink);">{icon} &nbsp;{label}</div>'
        f'<div style="font-size:.75rem;color:var(--lj-muted);">{detail}</div></div>',
        unsafe_allow_html=True,
    )


def _is_desktop_mode() -> bool:
    """桌面启动器会设置该环境变量，用于区分「窗口内运行」与「浏览器运行」。"""
    return os.getenv("LUOJIA_DESKTOP", "").strip() == "1"


def _open_folder(path) -> bool:
    """在系统文件管理器里打开目录。

    用户问得最多的是「我的资料到底存在哪」，比打印一串路径更直接。
    """
    import subprocess

    try:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True
    except Exception:  # noqa: BLE001
        return False


def _render_hybrid_block(db) -> None:
    """混合检索开关。

    默认关闭：向量检索已经够用。这里把"打开后能带来什么、不能带来什么"
    写清楚，避免用户以为打开就一定更准。
    """
    try:
        from luojia import lexical
    except Exception:  # noqa: BLE001
        st.caption("当前环境不支持词法检索（缺 FTS5）。")
        return

    ready = lexical.is_ready(db)
    current = lexical.enabled(db)

    c1, c2 = st.columns([3, 2])
    with c1:
        value = st.toggle(
            "启用 BM25 混合检索",
            value=current,
            key="hybrid_toggle",
            help=(
                "在向量检索之外再挂一份关键词索引（SQLite FTS5），"
                "两路结果用 RRF 融合后重排。"
            ),
        )
        if value != current:
            lexical.set_enabled(db, value)
            st.toast("已保存，下一次提问即生效")
    with c2:
        st.markdown(
            f"""<div class="lj-card" style="padding:.7rem .9rem;">
                  <div style="font-size:.78rem;color:var(--lj-muted);">词法索引</div>
                  <div style="font-size:.95rem;color:{'var(--lj-success)' if ready else 'var(--lj-warning)'};">
                    {'已就绪' if ready else '未建立'}
                  </div>
                </div>""",
            unsafe_allow_html=True,
        )

    st.caption(
        "**打开后不会改变相关度阈值**：0.50 仍然是对向量相似度的要求，"
        "BM25 只在已过阈值的片段里调整顺序，不会把不相关的片段放进上下文。"
    )
    st.caption(
        "中文按 4 字滑窗做三元组匹配，**少于 3 个字的词查不到**（如「栈」「图」）；"
        "实测在 6 门课 106 片段的语料上，混合与纯向量的 precision@5、MRR 完全持平"
        "（平均每题只有 3.78 条片段过阈值，重排空间不足），因此默认关闭。"
    )

    if not ready:
        if st.button("建立词法索引", key="build_lexical"):
            if lexical.rebuild(db):
                st.toast("词法索引已建立")
                st.rerun()
            else:
                st.error("建立失败：当前 SQLite 可能不支持 FTS5 trigram 分词器。")
    else:
        if st.button("重建词法索引", key="rebuild_lexical"):
            if lexical.rebuild(db):
                st.toast("词法索引已重建")
            else:
                st.error("重建失败。")


def render() -> None:
    db = get_db()

    page_header("设置", "外观、检索、模型、数据与诊断都在这一页。")

    # 方案 A：单层 8 个 tab，取消外层「外观与设置 / 模型管理 / 资料诊断」分区。
    appearance, retrieval, usage, models, files, diagnostics, environment, about = st.tabs(
        ["外观", "检索", "AI 使用统计", "模型管理", "本地数据", "资料诊断", "环境自检", "关于"]
    )
    with appearance:
        st.subheader("外观")
        render_appearance()

    with retrieval:
        st.subheader("检索设置")
        _render_hybrid_block(db)

    with usage:
        from luojia.pages.ai_usage import render as render_usage
        render_usage(db)

    with models:
        from luojia.pages.models import render as render_models
        render_models(chrome=False)

    with diagnostics:
        from luojia.pages.library_status import render as render_diagnostics
        render_diagnostics(db, chrome=False)

    with files:
        # ---------------------------------------------------------- 数据位置
        st.markdown("### 本地数据位置")
        c1, c2 = st.columns(2)
        with c1:
            st.markdown(
                f"""<div class="lj-card">
                      <div style="font-size:.78rem;color:var(--lj-muted);">数据根目录</div>
                      <code style="font-size:.75rem;word-break:break-all;">{DATA_DIR}</code>
                      <div style="font-size:.78rem;color:var(--lj-muted);margin-top:.8rem;">元数据库</div>
                      <code style="font-size:.75rem;word-break:break-all;">{DB_PATH.name}</code>
                    </div>""",
                unsafe_allow_html=True,
            )
        with c2:
            st.markdown(
                f"""<div class="lj-card">
                      <div style="font-size:.78rem;color:var(--lj-muted);">原始资料目录</div>
                      <code style="font-size:.75rem;word-break:break-all;">{UPLOAD_DIR}</code>
                      <div style="font-size:.78rem;color:var(--lj-muted);margin-top:.8rem;">密钥存储后端</div>
                      <div style="font-size:.85rem;color:var(--lj-success);">{storage_backend_name()}</div>
                    </div>""",
                unsafe_allow_html=True,
            )

        st.caption(f"向量索引目录：{CHROMA_DIR}")

        c1, c2 = st.columns([1, 3])
        with c1:
            if st.button("打开数据目录", key="open_data_dir", use_container_width=True):
                if _open_folder(DATA_DIR):
                    st.toast("已在文件管理器中打开")
                else:
                    st.warning(f"无法自动打开，请手动访问：{DATA_DIR}")
        with c2:
            st.caption(
                "这是**当前系统账户**的用户目录。换一台电脑、或同一台电脑换一个 Windows 账户，"
                "程序都会各自建一份 LuojiaStudy 目录，互不影响；"
                "整个目录复制走就等于迁移了全部资料、对话与向量索引。"
            )

        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

        # ---------------------------------------------------------- 全量备份
        from luojia.ui.backup_ui import render_backup_panel
        render_backup_panel(db=db, current=DATA_DIR)
        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

        # ---------------------------------------------------------- 其他数据目录
        from luojia.ui.data_location_ui import render_data_location
        render_data_location(db)
        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

        # ---------------------------------------------------------- 可选功能
        st.markdown("### 可选功能")
        from luojia.space_folders import SpaceFolders
        _folders = SpaceFolders(db).status()
        if _folders["available"]:
            st.success(
                f"空间目录：已启用 · {_folders['folders']} 个文件夹"
                + (f"（其中 {_folders['shared_folders']} 个历史共享目录）" if _folders["shared_folders"] else "")
            )
            if _folders["backup"]:
                st.caption(f"启用前备份：{_folders['backup']}")
        else:
            st.caption("空间目录：未启用。启用后每个资料空间拥有自己的文件夹树，不同空间可以有同名文件夹，资料归属不变。")
            if _notice := st.session_state.pop("pkm_notice", None):
                st.info(_notice)
            if st.session_state.get("space_folder_approval_open"):
                from luojia.ui.space_folder_ui import approval_card

                approval_card(db, prefix="set_")
            elif st.button("启用空间目录功能", key="settings_space_folder_open"):
                st.session_state["space_folder_approval_open"] = True
                st.rerun()

        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

    with environment:
        # ---------------------------------------------------------- 运行模式
        desktop_mode = _is_desktop_mode()
        mode_label = "桌面应用窗口" if desktop_mode else "浏览器访问"
        mode_hint = (
            "独立窗口中运行，关闭窗口即退出后台服务。"
            if desktop_mode
            else "通过浏览器访问本地服务，可用 desktop.py 以桌面窗口方式启动。"
        )
        st.markdown(
            f"""<div class="lj-note info">
                  当前运行方式：<b>{mode_label}</b> · {mode_hint}
                </div>""",
            unsafe_allow_html=True,
        )
        st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)

        # ---------------------------------------------------------- 自检
        st.markdown("### 环境自检")

        def _has(module: str) -> tuple[bool, str]:
            try:
                mod = __import__(module)
                return True, getattr(mod, "__version__", "已安装")
            except Exception as exc:  # noqa: BLE001
                return False, type(exc).__name__

        checks = [
            ("Python 运行时", True, f"{platform.python_version()} ({platform.system()})"),
            ("Streamlit", *_has("streamlit")),
            ("OpenAI SDK", *_has("openai")),
            ("Chroma 向量库", *_has("chromadb")),
            ("PyMuPDF（PDF 解析）", *_has("pymupdf")),
            ("python-pptx（PPT 解析）", *_has("pptx")),
            ("python-docx（Word 解析）", *_has("docx")),
            ("keyring（凭据存储）", *_has("keyring")),
            ("SQLite 元数据库", db.ping(), str(DB_PATH.name)),
        ]
        for item in checks:
            _check(*item)

        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

    with about:
        stats = db.stats()
        st.markdown(
            f"""<div class="lj-card">
                  <div style="font-weight:650;color:var(--lj-ink);">{APP_NAME} · {APP_NAME_EN}</div>
                  <div style="font-size:.8rem;color:var(--lj-muted);margin-top:.4rem;line-height:1.8;">
                    版本 {DISPLAY_VERSION} · 武汉大学数智教育马拉松参赛作品<br>
                    课程 {stats['courses']} · 资料 {stats['documents']} ·
                    片段 {stats['chunks']} · 存储占用 {human_size(db.storage_size())}<br>
                    支持格式：{" / ".join(e.lstrip(".").upper() for e in UPLOAD_EXTENSIONS)}
                  </div>
                </div>""",
            unsafe_allow_html=True,
        )
