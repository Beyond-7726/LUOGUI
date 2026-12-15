"""设置页「本地数据」里的全量备份面板。

只挂**真的能做成**的动作：立即备份、校验、查看列表、还原。

还原在应用内执行有真实约束：Windows 下被占住的 ``luojia.db`` 会让目录改名报
``WinError 32``。所以执行前先关掉本线程的数据库连接与向量客户端；仍失败就如实报
「请关闭程序后重试」，而不是假装成功——也不许把数据留在半还原状态（还原本身
先整份校验、再复制到暂存目录复验、最后原子改名，失败自动回滚）。
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from luojia import full_backup as fb
from luojia.config import APP_VERSION, DATA_DIR


def _backup_now(here: Path, note: str, prefix: str) -> None:
    with st.spinner("正在备份（元数据库 + 原始资料 + 向量索引）…"):
        try:
            summary = fb.create_full_backup(here, note=note, app_version=APP_VERSION)
        except Exception as exc:  # noqa: BLE001
            st.error(f"备份失败：{exc}")
            return
    st.success(f"已备份：{summary.path.name}（{summary.summary()}）")
    if summary.missing_uploads:
        st.warning(
            f"这份备份自身缺 {summary.missing_uploads} 个原文件（源目录即缺）。"
            "备份照做了，但恢复后这些资料没有原文。"
        )
    st.session_state[f"{prefix}_last"] = str(summary.path)


def _restore(item: fb.BackupSummary, db, prefix: str) -> None:
    with st.spinner("正在校验并还原…"):
        try:
            report = fb.verify_full_backup(item.path)
            if not report.ok:
                st.error("这份备份没有通过完整性校验，已中止还原：" + "；".join(report.problems[:5]))
                return
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                from luojia.vector_store import release_clients

                release_clients()
            except Exception:  # noqa: BLE001
                pass
            result = fb.restore_full_backup(item.path, DATA_DIR, confirmed=True)
        except PermissionError as exc:
            st.error(
                "数据文件仍被占用，无法还原："
                f"{exc}。请完全关闭程序后再打开设置页还原；当前数据未被改动。"
            )
            return
        except OSError as exc:
            st.error(f"还原失败（当前数据未被改动）：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            st.error(f"还原失败：{exc}")
            return

    st.success("已还原。请重启程序，让界面读到新数据。")
    if result.get("previous"):
        st.caption(f"还原前的数据已改名保留（未删除）：{result['previous']}")
    unmatched = (result.get("paths") or {}).get("unmatched") or 0
    if unmatched:
        samples = (result.get("paths") or {}).get("samples") or []
        st.warning(
            f"有 {unmatched} 份资料的原始路径不在备份根下，未改写（可能被手工搬动过）"
            + (f"：{'、'.join(samples[:3])}" if samples else "")
        )
    st.session_state[f"{prefix}_last"] = str(item.path)


def render_backup_panel(*, db=None, prefix: str = "fb", current: Path | None = None) -> None:
    """全量备份与还原面板。"""
    here = Path(current or DATA_DIR)
    st.markdown("### 全量备份")
    st.caption(
        "备份包含元数据库、原始资料与向量索引，三者成组一致。还原前会整份校验；"
        "还原时现有内容只改名保留、不删除，失败自动回滚。"
    )

    left, right = st.columns([1, 3])
    with left:
        go = st.button("立即备份", key=f"{prefix}_create", type="primary")
    with right:
        note = st.text_input(
            "备注（可选）", key=f"{prefix}_note", placeholder="例如：升级前、写论文前"
        )
    if go:
        _backup_now(here, note.strip(), prefix)

    items = fb.list_full_backups(here)
    if not items:
        st.caption("当前还没有备份。建议在导入大批资料或升级前点一次「立即备份」。")
        return

    st.markdown(f"**已有 {len(items)} 份备份**（新的在前）")
    for item in items[:8]:
        note_text = f" · 备注：{item.note}" if item.note else ""
        st.markdown(
            f"- {item.created_text} · {item.summary()}{note_text}  \n"
            f"  `{item.path.name}`"
        )

    labels = [f"{item.created_text} · {item.path.name}" for item in items]
    picked = st.selectbox("选择一份备份", labels, key=f"{prefix}_pick")
    item = items[labels.index(picked)]

    if st.button("校验这份备份", key=f"{prefix}_verify"):
        report = fb.verify_full_backup(item.path)
        if report.ok:
            st.success(report.text())
            for warning in report.warnings[:5]:
                st.warning(warning)
        else:
            st.error(report.text())
            for problem in report.problems[:8]:
                st.markdown(f"- {problem}")

    with st.expander("用这份备份还原当前数据", expanded=False):
        st.warning(
            "还原会用备份内容替换当前数据目录。现有内容会改名保留（不删除），"
            "整份备份校验不通过时不会执行。"
        )
        confirmed = st.checkbox(
            "我确认要用这份备份覆盖当前数据", key=f"{prefix}_confirm"
        )
        if st.button("执行还原", key=f"{prefix}_restore", disabled=not confirmed,
                     type="secondary"):
            _restore(item, db, prefix)
