"""数据位置：设置页常驻块 + 资料库页的旧数据承接提示。

设计要点
--------
* 只读扫描带 30 秒缓存：设置页每次 rerun 都扫 4 个目录会明显卡顿。
* 迁移是两步动作：先点「迁移」把源目录记进 session_state，下一轮才渲染确认卡。
  **不在控件实例化之后写它的 key**——这条在 Phase 5.0 撞过两次。
* 迁移前必须 ``db.close()`` 并释放 Chroma 客户端，否则 Windows 下目录 rename 报 WinError 32。
* ``current`` 参数只为测试可注入；生产调用不传，走 ``config.DATA_DIR``。
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from luojia import data_directory as dd
from luojia.config import DATA_DIR


@st.cache_data(ttl=30, show_spinner=False)
def _scan(here: str) -> list[dd.DataDirectory]:
    return dd.scan_candidates(Path(here))


def refresh() -> None:
    """迁移/还原之后调用，否则 30 秒内还会显示旧画像。"""
    _scan.clear()


def _status_text(profile: dd.DataDirectory) -> str:
    if not profile.has_db:
        return "没有数据库"
    if not profile.integrity_ok:
        return "数据库无法校验"
    if profile.has_records and profile.missing_uploads:
        return f"缺 {len(profile.missing_uploads)} 个原始文件"
    if not profile.has_records:
        return "空库"
    return "可迁移"


def _run_migration(db, source: str, here: Path) -> dict:
    """关连接 → 释放向量客户端 → 迁移。失败让调用方显示真实原因。"""
    db.close()
    try:
        from luojia.vector_store import release_clients

        release_clients()
    except Exception:  # noqa: BLE001 - 向量库没加载过就不用释放
        pass
    result = dd.migrate(Path(source), here, confirmed=True)
    refresh()
    return result


def _candidate_table(rows: list[dd.DataDirectory]) -> None:
    st.dataframe(
        [
            {
                "目录": profile.path.name,
                "资料": profile.docs if profile.docs is not None else "—",
                "空间": profile.courses if profile.courses is not None else "—",
                "笔记": profile.notes if profile.notes is not None else "—",
                "最后修改": profile.modified_text,
                "状态": _status_text(profile),
            }
            for profile in rows
        ],
        use_container_width=True,
        hide_index=True,
    )


def _render_confirm(db, *, prefix: str, here: Path) -> bool:
    """渲染确认卡。返回 True 表示这一轮已经处理完，调用方不要再往下画。"""
    key = f"{prefix}_pending_source"
    source = st.session_state.get(key)
    if not source:
        return False

    profile = dd.scan(Path(source), current=here)
    st.warning(
        f"即将把 **{profile.path.name}** 的 {profile.docs or 0} 份资料迁移到当前目录。\n\n"
        f"源目录会原样保留，迁移前自动在源目录 `backups/` 留一份快照。"
        f"目标目录已有资料时会直接拒绝，不会覆盖、也不会合并。"
    )
    yes, no = st.columns(2)
    if yes.button("确认迁移", key=f"{prefix}_confirm", type="primary", use_container_width=True):
        try:
            result = _run_migration(db, source, here)
        except Exception as exc:  # noqa: BLE001 - 迁移失败要原样告诉用户
            st.error(f"迁移没有完成：{exc}")
            st.caption("源目录与当前目录都保持原样，可以直接重试或先手动备份。")
        else:
            st.session_state.pop(key, None)
            st.success(
                f"已迁移 {result['docs']} 份资料、{result['uploads']} 个原始文件。"
                "请重启程序后使用新数据。"
            )
            st.caption(f"迁移前快照：{result['backup']}")
            st.rerun()
        return True
    if no.button("取消", key=f"{prefix}_cancel", use_container_width=True):
        st.session_state.pop(key, None)
        st.rerun()
        return True
    return True


def _render_migrate_buttons(db, candidates: list[dd.DataDirectory], *, prefix: str) -> None:
    usable = [c for c in candidates if c.has_data]
    for index, profile in enumerate(usable):
        label = f"把「{profile.path.name}」的 {profile.docs or 0} 份资料迁移过来"
        if st.button(label, key=f"{prefix}_migrate_{index}", use_container_width=True):
            st.session_state[f"{prefix}_pending_source"] = str(profile.path)
            st.rerun()


def render_data_location(db, *, prefix: str = "dd", current: Path | None = None) -> None:
    """设置页「本地数据」用的常驻块。"""
    here = Path(current or DATA_DIR)
    candidates = _scan(str(here))
    state = dd.decision(candidates)
    others = [c for c in candidates if not c.is_current]
    with_db = [c for c in others if c.has_db]

    st.markdown("### 其他数据目录")
    if state == dd.LEGACY_ONLY:
        st.warning(
            "当前目录还没有资料，但在别的位置找到了有资料的旧版本目录。"
            "旧资料不会被自动搬过来，也不会被自动合并——需要你确认。"
        )
    elif state == dd.MULTIPLE:
        st.warning(
            "发现多个目录都有资料。请选择要使用的那一个；"
            "程序不会自动合并，也不会替你挑。"
        )
    elif state == dd.CURRENT:
        st.caption("当前目录正在使用中，没有发现其他带资料的目录。")

    if _render_confirm(db, prefix=prefix, here=here):
        return

    current_profile = next((c for c in candidates if c.is_current), None)
    if current_profile is not None:
        st.caption(f"当前：{current_profile.path}（{current_profile.summary()}）")

    if not with_db:
        st.caption("没有发现其他数据目录。")
    else:
        _candidate_table(with_db)
        for profile in with_db:
            if not profile.has_data:
                st.caption(f"「{profile.path.name}」暂不可迁移：{_status_text(profile)}。")
        _render_migrate_buttons(db, with_db, prefix=prefix)

    _render_restore(db, prefix=prefix, here=here)


def _render_restore(db, *, prefix: str, here: Path) -> None:
    """从本目录 backups/ 里挑一份快照还原。"""
    folder = here / dd.BACKUP_NAME
    snapshots = sorted(folder.glob("data-migration-*.sqlite"), reverse=True) if folder.is_dir() else []
    if not snapshots:
        return

    with st.expander(f"从快照还原（{len(snapshots)} 份）", expanded=False):
        st.caption("还原只替换元数据库，不动 uploads/ 与 chroma/；现有库会改名保留，不删除。")
        names = [path.name for path in snapshots]
        picked = st.selectbox("选择快照", names, key=f"{prefix}_restore_pick")
        target = folder / picked
        st.caption(f"{target}")
        if st.button("还原这份快照", key=f"{prefix}_restore_go"):
            try:
                result = dd.restore(target, here, confirmed=True)
            except Exception as exc:  # noqa: BLE001
                st.error(f"还原失败：{exc}")
            else:
                refresh()
                st.success("已还原。请重启程序后查看。")
                if result.get("previous"):
                    st.caption(f"还原前的库：{result['previous']}")


def render_legacy_notice(db, *, prefix: str = "lib_dd", current: Path | None = None) -> None:
    """资料库页顶部的轻提示：只在场景 B/C 出现，不打断正常使用。"""
    here = Path(current or DATA_DIR)
    candidates = _scan(str(here))
    state = dd.decision(candidates)
    if state not in (dd.LEGACY_ONLY, dd.MULTIPLE):
        return

    pending = dd.pending(candidates)
    if not pending:
        return

    if _render_confirm(db, prefix=prefix, here=here):
        return

    total = sum((profile.docs or 0) for profile in pending)
    st.warning(
        f"这里看到的资料可能不完整：另一个数据目录里还有 {total} 份资料没有接过来。"
        "程序不会自动搬运或合并。"
    )
    with st.expander("查看其他数据目录", expanded=False):
        _candidate_table(pending)
        _render_migrate_buttons(db, pending, prefix=prefix)
