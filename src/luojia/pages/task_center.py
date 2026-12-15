"""全局任务中心（任务书 §8.4）。

从任何页面都能看到：任务 / 空间 / 模块 / 阶段 / 真实进度 / Token / 失败原因 / 重试取消。

两条界面原则：

1. **不伪造百分比**。``step_total`` 为 NULL 时只显示阶段文字，不画进度条
   （任务书 §9.4）。
2. **初始化不静默**。表没建时给一个按钮，点了先做全量备份再建表，
   把「改了数据库结构」这件事摆在用户面前。
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter

from luojia.ai_task_store import TaskError
from luojia.pages.background import Job, session_jobs, open_job
from luojia.research_notes import ResearchNotes
from html import escape
from uuid import uuid4

import streamlit as st

from luojia.config import DATA_DIR, task_ingest_mode
from luojia.db import get_db
from luojia.taskruntime import manager
from luojia.taskruntime.labels import KIND_LABEL, STATE_LABEL, STATE_TONE
from luojia.taskruntime.schema import ensure_schema, is_initialized
from luojia.taskruntime.store import TaskStore, TaskNotFound, default_db_path
from luojia.ui.components import page_header

# 状态/类型的文案统一来自 ``taskruntime.labels``：Agent 工具（get_task_status）
# 与这里用同一份字典，避免「界面说已完成、模型说已结束」这种漂移。
_MODE_LABEL = {
    "auto": "自动（条件齐就走后台）",
    "background": "始终后台执行",
    "sync": "始终同步执行",
}


_EVENTS = {
    "created":"任务已创建", "leased":"开始处理", "finish":"处理结束", "state":"状态更新",
    "cancel_requested":"已请求取消", "cancel":"已取消", "retry":"已重新排队",
    "failed":"执行失败", "recovered":"中断后已恢复", "step_running":"步骤开始",
    "step_completed":"步骤完成", "step_failed":"步骤失败", "step_skipped":"步骤已跳过",
    "step_cancelled":"步骤已取消",
}


def _store() -> TaskStore:
    return TaskStore(default_db_path())


# --------------------------------------------------------------------------- 初始化


def _render_init(db) -> bool:
    """未初始化时给按钮。返回是否已就绪。"""
    st.warning(
        "后台任务系统尚未初始化。可以切换页面，任务完成前请保持应用开启。"
        "启用后可保存后台任务记录。将先尝试备份，再添加三张任务表。"
    )
    if st.button("初始化后台任务系统", type="primary", key="tr_init"):
        backup_note = ""
        try:
            from luojia.full_backup import create_full_backup

            summary = create_full_backup(DATA_DIR)
            backup_note = f"已备份到 `{summary.path.name}`（{summary.size_text}）。"
        except Exception as exc:  # noqa: BLE001 - 备份失败不能挡住初始化，但要说清
            backup_note = f"备份未完成（{type(exc).__name__}），已跳过。"
        try:
            ensure_schema(db, confirmed=True)
            st.success(f"{backup_note} 任务系统已就绪。")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"初始化失败：{type(exc).__name__}: {exc}")
            return False
    return False


# --------------------------------------------------------------------------- 卡片


_ACTIVE = {"running", "waiting", "retrying"}
_STATES = {**STATE_LABEL, "check":"待核对"}
_COLORS = {"ok":"success", "bad":"error", "warn":"warning", "live":"focus", "muted":"muted"}
_ICONS = {
    "AI 出卷": "M5 3h14v18H5z M9 8h6M9 12h6M9 16h3",
    "主观题批改": "M5 3h14v18H5z M8 12l3 3 5-6",
    "AI 导师": "M2 9l10-5 10 5-10 5z M6 11v6q6 4 12 0v-6 M22 9v7",
    "整理知识点": "M4 4h16v16H4z M8 8h8M8 12h8M8 16h5",
    "资料索引": "M4 4h13v5 M4 4v16h6 M8 8h5 M19 15a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M18 18l3 3",
    "知识发现": "M10 7L6 16M14 7l4 9M8 18h8 M15 5a3 3 0 1 1-6 0 3 3 0 1 1 6 0 M8 18a3 3 0 1 1-6 0 3 3 0 1 1 6 0 M22 18a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
}
_STYLE = """
<style>
.st-key-tr_counts [data-testid="stMetric"] {padding:.55rem 1rem;border-radius:12px}
.st-key-tr_counts [data-testid="stMetricValue"] {font-size:1.55rem;font-weight:650}
[class*="st-key-tr_item_"] {background:var(--lj-surface);border-radius:14px!important}
.st-key-tr_feed [data-testid="stMarkdownContainer"]:has(.lg-job) {margin:0!important}
.st-key-tr_counts [data-testid="stColumn"]:nth-child(2) [data-testid="stMetricValue"] {color:var(--lj-warning)}
.st-key-tr_counts [data-testid="stColumn"]:nth-child(3) [data-testid="stMetricValue"] {color:var(--lj-error)}
.st-key-tr_counts [data-testid="stColumn"]:nth-child(4) [data-testid="stMetricValue"] {color:var(--lj-success)}
.lg-job {padding-block:.18rem;display:flex;align-items:center;gap:.85rem;color:var(--lj-ink);line-height:1.45}
.lg-job-icon {background:var(--lj-selected);color:var(--lj-focus);padding:.65rem;border-radius:12px;flex:none}
.lg-job-main {min-width:0;flex:1;overflow-wrap:anywhere}
.lg-job-top {display:flex;align-items:center;gap:.55rem;flex-wrap:wrap;font-weight:650}
.lg-job-status {border-radius:20px;padding:.15rem .6rem;font-size:.78rem;white-space:nowrap;
  color:var(--job-color);background:color-mix(in srgb,var(--job-color) 11%,transparent)}
.lg-job-info {color:var(--lj-muted);font-size:.82rem;margin-top:.24rem}
.lg-job-note {font-size:.86rem;margin-top:.32rem;color:var(--job-color)}
.lg-job-bar {height:4px;background:var(--lj-subtle);max-width:26rem;margin-top:.55rem;border-radius:6px}
.lg-job-bar div {height:100%;background:var(--lj-focus);border-radius:6px}
@media(max-width:680px){.lg-job-icon {display:none}}
</style>
"""


def _clock(value):
    if not value:
        return ""
    try:
        return ResearchNotes.display_time(value)
    except (ValueError, TypeError):
        return ""


def _task_card(item, row=None):
    state = item.state
    color = _COLORS[STATE_TONE.get(state, "warn")]
    status = item.status or _STATES.get(state, "待核对")
    path = _ICONS.get(item.kind, "M3 12h4l3-7 4 14 3-7h4")
    meta = [item.space, item.kind if item.title != item.kind else "", _clock(item.at)[:16]]
    bar = ""
    if row:
        total = row["step_total"]
        if total and total > 0:
            done = int(row["step_done"] or 0)
            meta.append(f"{done}/{total} 步")
            if state in _ACTIVE and done > 0:
                percent = max(0, min(100, done * 100 / total))
                bar = f'<div class="lg-job-bar"><div style="width:{percent:.2f}%"></div></div>'
    note = f'<div class="lg-job-note">{escape(item.note)}</div>' if item.note else ""
    info = escape(" · ".join(v for v in meta if v))
    st.markdown(
        f'<div class="lg-job" style="--job-color:var(--lj-{color})">'
        f'<svg aria-hidden="true" class="lg-job-icon" width="44" height="44" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{path}"/></svg><div class="lg-job-main">'
        f'<div class="lg-job-top">{escape(item.title)}<span class="lg-job-status">{escape(status)}</span></div>'
        f'<div class="lg-job-info">{info}</div>{note}{bar}</div></div>', unsafe_allow_html=True)


def _token_usage(task_id: str) -> int | None:
    """关联 ai_usage_calls。表不存在或没记录时返回 None，不显示 0。"""
    db = get_db()
    try:
        value = db.scalar(
            "SELECT SUM(total_tokens) FROM ai_usage_calls WHERE task_id=?",
            (task_id,),
            default=None,
        )
    except Exception:  # noqa: BLE001 - 用量表可能还没建
        return None
    return None if value is None else int(value)


# --------------------------------------------------------------------------- 主渲染


def render():
    _live()


@st.fragment(run_every="3s")
def _live():
    db = get_db()
    ready = is_initialized(db)
    st.markdown(_STYLE, unsafe_allow_html=True)
    head, actions = st.columns([3, 2], vertical_alignment="center")
    with head:
        page_header("任务中心", "进行中的任务置顶，每 3 秒自动更新。")
    with actions.container(horizontal=True, horizontal_alignment="right"):
        if st.button("刷新", icon=":material/refresh:", key="tr_refresh"):
            st.rerun()
        if ready:
            _services()
    if not ready:
        _render_init(db)
        _body(db, None)
        return
    store = _store()
    try:
        store.start()
        _body(db, store)
    finally:
        store.close()


def _open_task(db, row):
    from luojia.pages.spaces import enter
    payload = json.loads(row['payload_json'])
    cid = row['course_id']
    if not isinstance(payload, dict) or type(cid) is not int or not db.scalar(
            'SELECT 1 FROM courses WHERE id=?', (cid,)):
        raise ValueError
    has_lifecycle = db.scalar("SELECT 1 FROM sqlite_master WHERE name='document_lifecycle' AND type='table'")

    def belongs(did):
        return type(did) is int and db.scalar(
            'SELECT course_id FROM documents WHERE id=?', (did,)) == cid and not (
                has_lifecycle and db.scalar('SELECT 1 FROM document_lifecycle WHERE document_id=?', (did,)))

    if row['kind'] == 'ingest':
        did = payload['document_id']
        if not belongs(did):
            raise ValueError
        enter(cid, 'organization')
        st.session_state.pop('pkm_import_open', None)
        st.session_state.pkm_view = st.session_state.pkm_preview = did
    elif row['kind'] == 'discovery':
        from luojia.pages.knowledge_discovery import service_for
        gid = payload['group_id']
        plan = service_for(db).get(gid)['plan']
        if not plan['document_ids'] or not all(map(belongs, plan['document_ids'])):
            raise ValueError
        enter(cid, 'discovery')
        st.session_state.discovery_seed = dict(course_id=cid, text=plan['theme'],
                                               group_id=gid, task_id=row['task_id'])


def _jump(row, container):
    label = {'ingest': '打开索引资料', 'discovery': '查看发现任务'}.get(row['kind'])
    if label and container.button(label, key='tr_jump_' + row['task_id']):
        try:
            _open_task(get_db(), row)
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            st.warning('无法打开原任务，请检查资料是否已移动、删除或空间是否可用。')
        else:
            st.rerun()


def _services():
    tools=st.popover("后台服务",icon=":material/settings:")
    with tools:
        if st.button("启动后台服务", use_container_width=True, key="tr_start"):
            if manager.ensure_worker():
                st.toast("后台服务已就绪")
            else:
                # 旧版这里无论成败都提示「已启动/已在运行」，起不来时界面看不出异常，
                # 用户只会看到任务一直「等待中」。
                st.error("后台服务未能启动，后台任务不会被执行。请稍后重试，或检查数据目录是否可写。")
        if st.button("系统自检", use_container_width=True, key="tr_selftest",
                     help="提交一个三步自检任务，用来确认后台执行链路通畅"):
            try:
                manager.submit(
                    kind="selftest",
                    title="系统自检",
                    payload={"sleep": 0.2},
                    request_key=f"selftest-{uuid4().hex}",
                )
            except manager.WorkerUnavailable as exc:
                st.error(f"无法提交自检任务：{exc}")
            else:
                st.rerun()
        st.caption(f"上传索引：{_MODE_LABEL.get(task_ingest_mode(), task_ingest_mode())}")


def _queue_actions(store, row):
    task_id = row["task_id"]
    state = str(row["state"])
    _jump(row, st)
    if state in ("failed", "partial", "cancelled"):
        if st.button("重试", key=f"tr_retry_{task_id}"):
            # 走 store.retry 而不是在这里拼 UPDATE：状态条件、epoch 失效、
            # 清掉上一次运行的残留字段（finished_at / progress_note /
            # result_json）都在那一处保证，界面上不会漏一项。
            if not store.retry(task_id):
                st.toast("任务状态已变化，未重试")
            elif not manager.ensure_worker():
                st.warning("任务已重新排队，但后台服务未能启动，请在「后台服务」里重新启动。")
            st.rerun()
    if state in ("waiting", "running", "retrying", "paused"):
        if st.button("取消", key=f"tr_cancel_{task_id}"):
            store.cancel(task_id)
            st.rerun()

    with st.popover("详情", icon=":material/list_alt:", key="tr_details_" + task_id):
        token = _token_usage(task_id)
        if token is not None:
            st.caption(f"模型用量 {token} 词元")
        steps = store.steps(task_id)
        st.markdown("**步骤**")
        for step in steps:
            mark = {
                "completed": "✅",
                "skipped": "⏭️",
                "running": "🔄",
                "failed": "❌",
                "cancelled": "⛔",
            }.get(str(step["state"]), "·")
            tail = ""
            if step["state"] == "failed" and step["error_text"]:
                tail = f" — {step['error_text']}"
            st.markdown(f"- {mark} {step['ordinal']}. {step['name']}{tail}")
        events = store.events(task_id, limit=8)
        if events:
            st.markdown("**最近事件**")
            for event in events:
                label = _EVENTS.get(event['event'], '状态更新')
                st.caption(f"{event['at']} · {label}")
        if row.get("result_json"):
            try:
                pretty = json.dumps(json.loads(row["result_json"]), ensure_ascii=False, indent=2)
            except (ValueError, TypeError):
                pretty = str(row["result_json"])
            if st.toggle("显示技术记录", key="tr_raw_"+task_id):
                st.code(pretty, language="json")


def _items(db, ready):
    spaces = {r["id"]: r["name"] for r in db.query("SELECT id, name FROM courses")}
    jobs = list(session_jobs(db, spaces))
    if ready:
        # Keep payloads, full results, step histories and token queries off the other pages.
        for r in db.query("""SELECT task_id,kind,title,course_id,state,created_at,
                    substr(error_text,1,140) AS error, progress_note
                FROM task_runtime_tasks ORDER BY rowid DESC"""):
            cid = r["course_id"]
            kind = KIND_LABEL.get(r["kind"], "后台任务")
            space = spaces.get(cid, "原空间不可用" if cid else "")
            note = r["error"] or r["progress_note"] or ""
            jobs.append(Job("queue", r["task_id"], kind, r["title"], space, r["state"],
                            r["created_at"], note=note, cid=cid))
    return sorted(jobs, key=lambda j: (j.state in _ACTIVE, _clock(j.at)), reverse=True)


def _clear():
    st.session_state.update(tr_search="", tr_state_filter=[], tr_kind="全部类型", tr_page=0)


def _body(db, store):
    jobs = _items(db, store is not None)
    counts = Counter(item.state for item in jobs)
    with st.container(key="tr_counts"):
        cols = st.columns(4)
        cols[0].metric("进行中", sum(counts[k] for k in _ACTIVE))
        cols[1].metric("待核对", counts["check"] + counts["partial"] + counts["paused"],
                       help="包含待核对、部分完成和已暂停的任务")
        cols[2].metric("失败", counts["failed"])
        cols[3].metric("已完成", counts["completed"])
    if not jobs:
        st.info("这里还没有任务。建立资料索引、生成试卷或开始学习后，可在这里查看进度和结果。")
        return

    left, middle, right = st.columns([2, 1, 1.25])
    search = left.text_input("搜索任务或空间", key="tr_search", placeholder="搜索任务名称、资料或空间",
                             icon=":material/search:", label_visibility="collapsed").strip().casefold()
    types = list(dict.fromkeys([*_ICONS, "系统自检", *(j.kind for j in jobs)]))
    kind = middle.selectbox("按类型筛选", ["全部类型", *types], key="tr_kind", label_visibility="collapsed")
    filters = {"active":"进行中", "attention":"待核对（含部分完成和暂停）", **_STATES}
    states = right.multiselect("按状态筛选", options=list(filters), format_func=filters.get,
                               key="tr_state_filter", placeholder="全部状态", label_visibility="collapsed")
    context = (search, kind, tuple(sorted(states)))
    if st.session_state.get("tr_filter_context") != context:
        st.session_state.update(tr_filter_context=context, tr_page=0)
    selected = set(states)
    if "active" in selected:
        selected.update(_ACTIVE)
    if "attention" in selected:
        selected.update(("check", "partial", "paused"))
    visible = [j for j in jobs if (not selected or j.state in selected)
               and (kind == "全部类型" or j.kind == kind)
               and search in " ".join([j.title, j.space, j.kind]).casefold()]
    size = 20
    last = max(0, (len(visible)-1)//size)
    page = min(st.session_state.get("tr_page", 0), last)
    st.session_state.tr_page = page
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption(f"共 {len(visible)} 项" + (f"　·　第 {page+1} / {last+1} 页" if last else ""))
        if search or states or kind != "全部类型":
            st.button("清空筛选", key="tr_reset", type="tertiary", on_click=_clear)
        if last:
            if st.button("上一页", key="tr_prev", disabled=page == 0):
                st.session_state.tr_page = page - 1
                st.rerun()
            if st.button("下一页", key="tr_next", disabled=page == last):
                st.session_state.tr_page = page + 1
                st.rerun()
    if not visible:
        st.info("没找到匹配的任务，请更换关键词或清空筛选。")
    with st.container(key="tr_feed", gap="small"):
        for item in visible[page*size:(page+1)*size]:
            try:
                row = store.get(item.key) if item.source == "queue" else None
            except TaskNotFound:
                continue
            if row and row["state"] != item.state:
                st.rerun()
            with st.container(border=True, key=f"tr_item_{item.source}_{item.key}"):
                main, actions = st.columns([2, 1] if row else [4, 1], vertical_alignment="center")
                with main:
                    _task_card(item, row)
                with actions.container(horizontal=True, horizontal_alignment="right"):
                    if row:
                        _queue_actions(store, row)
                    elif item.action and st.button(item.action, key=item.source+"_job_"+item.key):
                        try:
                            open_job(db, item)
                        except (ValueError, KeyError, TypeError, sqlite3.Error, TaskError):
                            st.warning("原任务或资料已变化，请返回资料空间查看。")
                        else:
                            st.rerun()


__all__ = ["render"]
