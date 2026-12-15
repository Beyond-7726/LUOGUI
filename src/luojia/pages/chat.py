"""AI 智能问答：基于个人知识库的 RAG 问答（Phase 4.1 + 4.2）。

链路：问题 → 全库/指定课程向量检索 → 阈值过滤 → 拼上下文 → 对话模型 → 带引用回答

Phase 4.2 的两处变化
--------------------
**对话持久化**：消息不再存在 ``session_state`` 里，而是每次从 SQLite 读。
所以"刷新/重启后对话还在"是自然结果。只有当前会话 ID 存在 session_state，
它是一个指针，不是数据。

**课程范围**：范围跟着会话走（存在 ``sessions.course_ids_json``），
切换会话时自动换成那次对话用的范围，追问时不会串到别的课程去。

三种结果状态分别对应三种界面：
* 检索不到相关内容：直接说明原因与建议，不调模型（省钱且不编造）；
* 模型判定资料不足：如实转达，不展示未被引用的"来源"；
* 正常回答：正文 + 可展开核对的引用卡片。

Phase 4.3.3-B 的增加：模式开关
------------------------------
同一个页面、同一套会话与范围，多一条**互不干扰**的执行链：

* 普通问答（默认）：下面 ``RagPipeline`` 那条链路，一行没改；
* Agent 学习：调 :func:`luojia.agent_run.run_agent_task`（4.3.2 的门面），
  工具调用过程靠 ``trace_json.agent`` 在**任务结束后**展示 —— runner 是
  同步阻塞的，没有实时事件回调，所以执行中只有一个诚实的通用状态，
  不伪造"正在检索"之类的假进度。
"""

from __future__ import annotations

import html

import streamlit as st

from luojia.agent_run import AgentTaskError, run_agent_task
from luojia.chat_store import (
    STATUS_FAILED,
    ChatSession,
    ChatStore,
    StoredMessage,
)
from luojia.config import (
    RAG_ANCHOR_BAND_HIGH,
    RAG_ANCHOR_BAND_LOW,
    RAG_ANCHOR_MIN_COVERAGE,
    RAG_MAX_TOP_K,
    RAG_MIN_SCORE,
    RAG_TOP_K,
)
from luojia.db import get_db
from luojia.document_open import (
    OpenDocumentError,
    open_document,
    resolve_document,
    reveal_in_folder,
)
from luojia.model_configs import EmbeddingConfigRepository, LLMConfigRepository
from luojia.providers import PROTOCOL_OPENAI
from luojia.rag import RagAnswer, RagError, RagPipeline, build_history, used_citation_indexes
from luojia.retrieval import SCOPE_ALL, SCOPE_INVALID, SCOPE_SUBSET, CourseScope
from luojia.ui.agent_trace import render_timeline
from luojia.ui.components import empty_state, page_header

_EXAMPLES = (
    "总结重点并列出出处。",
    "哪些概念容易混淆？请对比说明。",
    "根据资料举一个具体的例子。",
)

SESSION_KEY = "chat_session_id"
RENAME_KEY = "chat_renaming_id"
DELETE_PENDING = "chat_delete_pending"   # 待确认删除的会话 ID

#: 问答模式（Phase 4.3.3-B / B3）。存在 session_state 里，不进数据库：
#: 它是「这一会儿用什么方式回答」，不是对话内容的一部分。
MODE_KEY = "chat_mode"
MODE_RAG = "rag"
MODE_AGENT = "agent"
MODE_LABELS = {MODE_RAG: "普通问答", MODE_AGENT: "Agent 学习"}


# ---------------------------------------------------------------- 状态检查
def _readiness(db) -> tuple[bool, bool, str]:
    """返回 (对话模型就绪, Embedding 就绪, 提示语)。"""
    llm = LLMConfigRepository(db).get_active()
    emb = EmbeddingConfigRepository(db).get_active()
    hints = []
    if llm is None:
        hints.append("未配置对话模型（设置 → 模型管理 → 对话模型）")
    elif not llm.has_key and (llm.provider_key or "") not in ("ollama",):
        hints.append("请在设置的模型管理中填写对话模型的接口密钥")
    if emb is None:
        hints.append("请到设置的模型管理中选择向量模型")
    return llm is not None, emb is not None, "；".join(hints)


def _normalize_mode(value: object) -> str:
    """只认 ``agent``，其余一律回落到普通问答。

    「新会话默认普通问答」这条要求就落在这里：默认值不是猜的，而是
    **认不出就是 RAG** —— 任何异常/残留在 session_state 里的旧值都不会
    把用户的请求意外送进 Agent。
    """
    return MODE_AGENT if value == MODE_AGENT else MODE_RAG


def _agent_availability(db) -> tuple[bool, str]:
    """当前对话模型能否跑 Agent：只看激活模型的 ``protocol``。

    4.3.1-A 起 ``llm.client.chat`` 遇到非 OpenAI 兼容协议 + tools 会直接抛
    ``ToolCallingNotSupported``（``llm/client.py:322-326``）。与其让用户等
    一轮网络再看到失败，不如在入口就把这条路径标成不可用；但**不静默降级**
    成普通 RAG —— 那会让用户以为自己正在用 Agent。
    """
    config = LLMConfigRepository(db).get_active()
    if config is None:
        return False, "未配置对话模型，Agent 学习模式不可用"
    protocol = (config.protocol or "").strip()
    if protocol != PROTOCOL_OPENAI:
        return False, (
            f"当前模型使用「{protocol or '未知'}」协议，尚未实现工具调用，"
            "Agent 学习模式不可用。可继续使用普通问答，或到「设置 → 模型管理 → 对话模型」"
            "改用 OpenAI 兼容协议的模型。"
        )
    return True, ""


def _input_placeholder(ready: bool, mode: str, agent_ok: bool) -> str:
    if not ready:
        return "请先完成模型配置，再开始提问"
    if mode == MODE_AGENT:
        if not agent_ok:
            return "Agent 模式不可用：当前模型不支持工具调用"
        return "让 Agent 帮你在资料里查证并作答…"
    return "向你的知识库提问…"


def _input_disabled(ready: bool, mode: str, agent_ok: bool) -> bool:
    """输入框是否禁用。**普通问答不受 ``agent_ok`` 影响** —— 模型不支持工具
    调用时只是 Agent 那一路不可用，RAG 照旧能问（任务书 §五-7 的底线）。
    """
    return (not ready) or (_normalize_mode(mode) == MODE_AGENT and not agent_ok)


def _mode_key(session_id: int) -> str:
    """模式状态的 session_state 键：**按会话隔离**。

    一个全局键会让「上一个会话刚用过 Agent」变成「新会话一开门就是 Agent」，
    与任务书「新会话默认使用普通问答」相悖。按会话发键之后：新会话没有历史
    状态 → 控件取 ``default`` → 普通问答；用户在同一会话里选过 Agent，切走再
    切回来还记着（这是他自己的选择，不该被抹掉）。
    """
    return f"{MODE_KEY}_{int(session_id)}"


def _render_mode_switch(session_id: int, agent_ok: bool, agent_hint: str) -> str:
    """渲染模式开关，返回归一化后的当前模式。

    用 ``st.segmented_control`` 而不是另造一排卡片：Streamlit 原生单选控件，
    深浅色主题自带样式；项目里检索范围用的也是同族控件，视觉体系不变。
    """
    picked = st.segmented_control(
        "问答模式",
        options=[MODE_RAG, MODE_AGENT],
        format_func=lambda key: MODE_LABELS.get(key, str(key)),
        default=MODE_RAG,
        key=_mode_key(session_id),
        label_visibility="collapsed",
    )
    mode = _normalize_mode(picked)
    if mode == MODE_AGENT:
        if agent_ok:
            st.caption(
                "Agent 会调用只读工具在你的资料里检索，再组织答案；"
                "执行过程可在回答下方展开查看。"
            )
        else:
            st.markdown(
                '<div class="lj-note warn" style="margin:.2rem 0 .5rem;">'
                f"⚠️ {html.escape(agent_hint)}</div>",
                unsafe_allow_html=True,
            )
    return mode


def _index_guidance(db, options):
    """只查本地记录，不能由空间名称推断资料已建立索引。"""
    cid = st.session_state.get('active_space')
    if not cid:
        if not options:
            st.info('暂无可用的问答索引。请在左侧选择资料空间，导入资料并建立问答索引。')
            if st.button('选择资料空间', key='chat_open_index'):
                st.session_state.page='kb'
                st.rerun()
        return bool(options)
    row=db.query_one("""SELECT COUNT(*) AS total,
            SUM(CASE WHEN status='indexed' AND chunk_count>0 THEN 1 ELSE 0 END) AS indexed,
            SUM(CASE WHEN status IN ('parsing','embedding') THEN 1 ELSE 0 END) AS busy
            FROM documents WHERE course_id=?""",(cid,))
    if row['indexed']:
        return True
    if not row['total']:
        st.info('当前空间还没有资料。导入时可选择建立问答索引。')
        if st.button('导入资料', key='chat_open_import'):
            from luojia.pages.spaces import open_import
            open_import(cid)
            st.rerun()
        return
    if row['busy']:
        st.info('正在建立问答索引。处理完成后再提问，也可以先查看进度。')
    else:
        st.info('当前空间尚无可用的问答索引。请选择需要用于问答的资料并建立索引。')
    if st.button('查看索引进度' if row['busy'] else '去建立问答索引',key='chat_open_index'):
        st.session_state.page='space_index'
        st.rerun()


def _course_options(db) -> list[tuple[int, str]]:
    """可选的课程：只列真正建了索引的（选了没索引的课等于检索不到）。"""
    if cid:=st.session_state.get('active_space'):
        return [(r['id'],r['name']) for r in db.query('SELECT id,name FROM courses WHERE id=?',(cid,))]
    from luojia.vector_store import get_vector_store

    try:
        indexed = set(get_vector_store().list_course_ids())
    except Exception:  # noqa: BLE001
        return []
    if not indexed:
        return []
    rows = db.query("SELECT id, name FROM courses ORDER BY id")
    return [(int(r["id"]), r["name"]) for r in rows if int(r["id"]) in indexed]


def _scope_label(session: ChatSession, names: dict[int, str]) -> str:
    """一句话说清这次检索覆盖了哪些课程（会话列表里的短标签用）。

    注意：这里不做"失效就回退全库"的处理——`session.course_scope` 才是权威。
    """
    if session.course_scope != "custom":
        return "全部课程"
    if not session.course_ids:
        return "指定课程（已失效）"
    picked = [names.get(cid, f"已删除 #{cid}") for cid in session.course_ids]
    if len(picked) == 1:
        return picked[0]
    if len(picked) <= 2:
        return "、".join(picked)
    return f"{picked[0]} 等 {len(picked)} 门"


# ---------------------------------------------------------------- 引用展示
def _citation_actions(cite, message_id: int) -> None:
    """引用卡片的跳转操作：打开原文 / 在文件夹中显示。

    路径只从 ``documents.stored_path`` 取（经安全检查），不拼文件名。
    """
    target = resolve_document(cite.document_id)

    if not target.ok:
        # 原文不在了也要说清楚原因，并保留上面的原文片段可读
        st.caption(f"⚠️ {target.message}")
        return

    page_hint = ""
    if target.is_pdf and cite.page_no:
        page_hint = f"（第 {cite.page_no} 页）"

    c1, c2, c3 = st.columns([2, 2, 1])
    with c1:
        if st.button(
            f"打开原文{page_hint}",
            key=f"open_doc_{message_id}_{cite.index}_{cite.document_id}",
            use_container_width=True,
        ):
            try:
                open_document(target, page_no=cite.page_no)
                st.toast(f"已用系统默认程序打开：{target.filename}")
            except OpenDocumentError as exc:
                st.error(str(exc))
    with c2:
        if st.button(
            "在文件夹中显示",
            key=f"reveal_doc_{message_id}_{cite.index}_{cite.document_id}",
            use_container_width=True,
        ):
            try:
                reveal_in_folder(target)
            except OpenDocumentError as exc:
                st.error(str(exc))
    with c3:
        bits = [target.file_type or "文件"]
        if cite.page_no:
            bits.append(f"第 {cite.page_no} 页")
        elif cite.locator:
            bits.append(cite.locator)
        if getattr(cite, "source_label", ""):
            bits.append(cite.source_label)
        st.caption(" · ".join(bits))


def _display_locator(cite) -> str:
    """引用标题里的位置文案。

    G2.2 给识别页写的位置是「第 3 页（OCR）」，G2.3 又加了独立的来源标签；
    两个都显示会变成「第 3 页（OCR） · OCR 识别」。位置归位置、来源归来源，
    所以这里把位置里那个括号去掉——**只在有来源标签时**去，避免历史会话
    （老引用没有 source_label）丢掉唯一的 OCR 提示。
    """
    locator = cite.locator or ""
    label = getattr(cite, "source_label", "") or ""
    if label and locator.endswith("（OCR）"):
        return locator[: -len("（OCR）")]
    return locator


def _render_citations(citations, answer_text: str, message_id: int) -> None:
    if not citations:
        return
    used = set(used_citation_indexes(answer_text))
    used_count = len([c for c in citations if c.index in used]) if used else len(citations)
    ocr_count = sum(1 for c in citations if getattr(c, "from_ocr", False))

    st.markdown(
        f'<div style="margin:.9rem 0 .5rem;font-size:.8rem;color:var(--lj-muted);">'
        f"引用来源 · 共 {len(citations)} 条"
        + (f"（正文引用 {used_count} 条）" if used else "")
        + (f" · 其中 {ocr_count} 条来自 OCR 识别" if ocr_count else "")
        + "</div>",
        unsafe_allow_html=True,
    )
    if ocr_count:
        # 明确说清「识别文本不是原原本本的资料」，否则用户会把错字当成教材原文。
        st.caption(
            "标有「OCR 识别」的来源，正文是从扫描页的图片里认出来的，"
            "可能有错字或漏行；引用前请打开原文件核对对应页。"
        )
    for cite in citations:
        metadata = [f"S{cite.index}", cite.filename]
        if cite.course_name:
            metadata.append(cite.course_name)
        locator = _display_locator(cite)
        if locator:
            metadata.append(locator)
        source_label = getattr(cite, "source_label", "") or ""
        if source_label:
            metadata.append(source_label)
        if used and cite.index not in used:
            metadata.append("未被正文引用")
        title = " · ".join(str(part).replace("\n", " ") for part in metadata)
        with st.expander(title, expanded=False):
            st.caption(f"相似度 {cite.score:.3f}")
            st.markdown(
                f'<div class="lj-source-excerpt">{html.escape(cite.excerpt)}</div>',
                unsafe_allow_html=True,
            )
            _citation_actions(cite, message_id)


def _render_retrieval_detail(answer: RagAnswer) -> None:
    """把检索过程摊开，方便用户判断"没找到"是不是检索的问题。"""
    retrieval = answer.retrieval
    if retrieval is None:
        return
    with st.expander("检索详情", expanded=False):
        anchor_on = bool(getattr(retrieval, "anchor_enabled", False))
        anchor_blocked = int(getattr(retrieval, "anchor_blocked", 0) or 0)
        ocr_chunks = int(getattr(retrieval, "ocr_chunks", 0) or 0)
        st.markdown(
            f"""<div class="lj-ragbar">
                  <span>检索课程 <b>{retrieval.courses_searched}</b> 门</span>
                  <span>候选片段 <b>{retrieval.total_candidates}</b> 条</span>
                  <span>进入上下文 <b>{retrieval.used_chunks}</b> 条</span>
                  <span>相关阈值 <b>{retrieval.min_score:.2f}</b></span>
                  <span>最高相似度 <b>{retrieval.ceiling:.3f}</b></span>
                  <span>检索方式 <b>{'BM25 混合' if getattr(retrieval, 'hybrid', False) else '向量'}</b></span>
                  <span>灰区校验 <b>{('拦截 %d 条' % anchor_blocked) if anchor_on else '未启用'}</b></span>
                  <span>正文来源 <b>{('OCR %d 条 / 原生 %d 条' % (ocr_chunks, max(0, retrieval.used_chunks - ocr_chunks))) if ocr_chunks else '全部原生文本'}</b></span>
                  <span>向量模型 <b>{html.escape(retrieval.embedding_model or '—')}</b></span>
                </div>""",
            unsafe_allow_html=True,
        )

        # ---- 按课程摊开：哪门课给了候选、几条过阈值、用了几条
        stats = getattr(retrieval, "course_stats", None) or {}
        if stats:
            used: dict[str, int] = {}
            for chunk in retrieval.chunks:
                used[chunk.course_name] = used.get(chunk.course_name, 0) + 1
            ordered = sorted(
                stats.items(), key=lambda kv: (-kv[1].get("passed", 0),
                                              -kv[1].get("best", 0.0))
            )
            st.markdown("**这次检索到的东西都来自哪**")
            table = ["| 课程 | 候选片段 | 过阈值 | 最高分 | 进入上下文 |",
                     "| --- | --- | --- | --- | --- |"]
            for name, info in ordered:
                table.append(
                    f"| {html.escape(str(name))} | {info.get('raw', 0)} | "
                    f"{info.get('passed', 0)} | {info.get('best', 0.0):.3f} | "
                    f"{used.get(name, 0)} |"
                )
            st.markdown("\n".join(table))
            st.caption(
                f"「过阈值」= 相似度 ≥ {retrieval.min_score:.2f} 的片段数；"
                "只有过阈值的片段才可能进入上下文。"
            )

        # ---- 最终用上的片段，带名次与分数
        if retrieval.chunks:
            st.markdown("**进入上下文的片段**")
            for index, chunk in enumerate(retrieval.chunks, start=1):
                st.markdown(
                    f"- **S{index}** · {html.escape(chunk.citation_label)} · "
                    f"相似度 {chunk.score:.3f}"
                )
        elif retrieval.used_chunks:
            # 历史会话只存了条数，原文在引用卡片里
            st.caption(
                f"这一轮用了 {retrieval.used_chunks} 条片段；"
                "历史记录只保留条数，片段原文见上方引用。"
            )
        elif retrieval.total_candidates:
            # 历史回放时 course_stats 是空的（不落库），只能靠 trace 里的
            # best_score。若这里直接 max(..., default=0.0)，会显示「最相关
            # 的一条只有 0.000」，让用户误以为完全不沾边——实际可能是 0.55。
            closest = max(
                (s.get("best", 0.0) for s in stats.values()),
                default=retrieval.ceiling,
            )
            st.caption(
                f"最相关的一条只有 {closest:.3f}，低于阈值 "
                f"{retrieval.min_score:.2f}，所以没有调用模型。"
            )
        else:
            st.caption("没有片段达到阈值，因此未调用对话模型。")

        # ---- 灰区校验：解释"分数够但没进来"的那几条
        decisions = getattr(retrieval, "anchor_decisions", None) or []
        blocked = [d for d in decisions if not d.passed]
        if blocked:
            st.markdown("**被灰区校验挡掉的片段**")
            st.caption(
                f"这几条的相似度在 {RAG_ANCHOR_BAND_LOW:.2f}~{RAG_ANCHOR_BAND_HIGH:.2f} "
                "之间，按阈值本该进入上下文，但问题里的关键词没有在原文中出现，"
                f"锚定覆盖率低于 {RAG_ANCHOR_MIN_COVERAGE:.2f}。"
                "这种情况多为「语义碰巧接近」而非真正讲到了这个知识点。"
            )
            table = ["| 相似度 | 锚定覆盖率 | 判定 |", "| --- | --- | --- |"]
            for d in sorted(blocked, key=lambda x: -x.score):
                table.append(
                    f"| {d.score:.3f} | {d.coverage:.2f} | 已排除 |"
                )
            st.markdown("\n".join(table))
        elif decisions:
            st.caption(
                f"有 {len(decisions)} 条候选落在灰区，"
                "问题关键词在原文中均有出现，全部通过校验。"
            )

        if answer.latency_ms:
            st.caption(
                f"模型 {answer.model or '—'} · 耗时 {answer.latency_ms} 毫秒 · "
                f"输入 {answer.prompt_tokens} 词元 · "
                f"输出 {answer.completion_tokens} 词元"
            )


# ---------------------------------------------------------------- 单条回答
def _render_agent_trace(payload: dict) -> None:
    """Agent 执行时间线。普通 RAG 消息没有 ``agent_trace``，这里什么都不画。"""
    render_timeline(payload.get("agent_trace"))


def _render_assistant(payload: dict) -> None:
    answer: RagAnswer | None = payload.get("answer")
    error = payload.get("error")

    if error:
        st.error(f"**生成失败**：{error}")
        st.caption("这一轮失败没有保存为回答，可以重新提问。")
        if payload.get("detail"):
            with st.expander("技术细节"):
                st.code(payload["detail"])
        # 失败也留时间线：Agent 挂掉时，用户最需要知道它当时做到哪一步
        _render_agent_trace(payload)
        return

    if answer is None:
        return

    # --- 情况 1：检索不到相关内容（没调模型）
    if not answer.found:
        st.markdown(
            '<div class="lj-note warn" style="margin-bottom:.7rem;">'
            "已停止生成：资料里没有足够相关的依据，因此没有让模型凭空作答"
            "</div>",
            unsafe_allow_html=True,
        )
        st.markdown(answer.no_result_message)
        for w in answer.warnings:
            st.caption(f"· {w}")
        _render_agent_trace(payload)
        _render_retrieval_detail(answer)
        return

    # --- 情况 2：模型判定资料不足
    if answer.refused:
        st.markdown(
            '<div class="lj-note warn" style="margin-bottom:.7rem;">'
            "已检索到片段，但模型判断它们不足以回答这个问题</div>",
            unsafe_allow_html=True,
        )
        st.markdown(answer.answer)
        for w in answer.warnings:
            st.caption(f"· {w}")
        _render_agent_trace(payload)
        count = answer.retrieval.total_candidates if answer.retrieval else len(answer.candidate_sources)
        st.info(f'已找到 {count} 条候选资料；AI 尚未确认这些资料足以支持当前回答。')
        if answer.candidate_sources:
            with st.expander('查看候选资料（不是已确认引用）'):
                st.caption('检索候选，尚未确认支持当前回答')
                for candidate in answer.candidate_sources:
                    source_label = getattr(candidate, "source_label", "") or ""
                    st.write(
                        f"{candidate.label} · {source_label}" if source_label else candidate.label
                    )
                    st.caption(candidate.excerpt)
                    _citation_actions(candidate, payload['message_id'])
        else:
            st.caption('这条历史回答未保存候选来源快照；重新提问后可查看，不会自动重发。')
        _render_retrieval_detail(answer)
        return

    # --- 情况 3：正常回答
    if answer.answer_state == 'partial':
        st.caption('部分回答：资料仅支持回答中的一部分，请结合来源核对。')
    st.markdown(answer.answer)
    for w in answer.warnings:
        st.caption(f"· {w}")
    _render_citations(answer.citations, answer.answer, payload["message_id"])
    _render_agent_trace(payload)
    _render_retrieval_detail(answer)


# ---------------------------------------------------------------- 待确认操作
def _pending_confirmations(payload: dict) -> list[dict]:
    """从 trace 里取出因 CONFIRM 被拒的调用。

    trace 是落库的（``trace_json``），所以刷新页面后卡片还在——
    这对不可逆操作是必要的：用户关掉页面再回来，仍然能看见「有一件事
    在等你确认」，而不是悄无声息地消失。
    """
    trace = payload.get("agent_trace")
    if not isinstance(trace, dict):
        return []
    items = trace.get("pending_confirmations")
    if not isinstance(items, list):
        return []
    return [
        item
        for item in items
        if isinstance(item, dict) and item.get("tool") and item.get("fingerprint")
    ]


def _document_filenames(db, scope, ids: list[int]) -> list[str]:
    """把资料 ID 换成文件名。取不到就如实说取不到，不显示假名字。"""
    from luojia.domains.km.service import KMError, KMService

    if not ids:
        return []
    course_ids = list(scope.course_ids) if scope is not None else []
    try:
        payload = KMService(db).describe_documents(course_ids=course_ids, document_ids=ids)
    except KMError:
        return ["（无法读取，可能已不在当前课程范围）"] * len(ids)
    by_id = {int(item["document_id"]): str(item["filename"]) for item in payload["documents"]}
    return [by_id.get(i, "（已不存在）") for i in ids]


def _confirmation_summary(db, scope, item: dict) -> str:
    tool = str(item.get("tool") or "")
    arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
    if tool == "delete_documents":
        ids = [int(i) for i in (arguments.get("document_ids") or []) if isinstance(i, int)]
        names = _document_filenames(db, scope, ids)
        listing = "、".join(f"《{name}》#{i}" for i, name in zip(ids, names)) or "（没有资料）"
        return (
            f"将**永久删除** {len(ids)} 份资料：{listing}。"
            "原文件、索引与片段都会一并删除，**无法恢复**。"
        )
    return f"将执行「{tool}」，参数：{arguments}。这一步会改动你的资料。"


def _execute_confirmation(db, scope, item: dict) -> str:
    """按用户确认执行**那一次**调用，返回给人看的结果摘要。

    凭据是 ``工具名#参数指纹``：只放行这一份参数。用户确认了「删 3、5」，
    就算这里被重放成「删 7、9」也会因指纹不同而被拒。
    """
    from luojia.agent.registry import ToolContext
    from luojia.agent.tools import REGISTRY

    tool = str(item.get("tool") or "")
    arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
    fingerprint = str(item.get("fingerprint") or "")
    context = ToolContext(
        scope=scope, confirmed_tools=frozenset({f"{tool}#{fingerprint}"})
    )
    result = REGISTRY.dispatch(tool, arguments, context=context)
    if result.get("ok") is False:
        return f"未能执行：{result.get('message') or result.get('error_code') or '未知原因'}"

    if tool == "delete_documents":
        blocked = result.get("blocked") or []
        if blocked:
            reasons = "；".join(
                f"《{b.get('filename')}》：{b.get('reason')}" for b in blocked[:5]
            )
            return f"**没有删除任何资料**：{reasons}"
        deleted = result.get("deleted") or []
        names = "、".join(f"《{d.get('filename')}》" for d in deleted[:20])
        return f"已永久删除 {len(deleted)} 份资料：{names}"
    return f"已执行「{tool}」。"


def _render_confirmation(payload: dict, db, scope) -> None:
    """CONFIRM 级工具被拒时的确认卡片。

    刻意不自动执行、不自动重试：把「要不要删」这件事还给用户。
    也刻意不在确认后继续让 Agent 自主跑——一次确认只换取一次动作，
    这是最简单也最容易讲清楚的边界。
    """
    items = _pending_confirmations(payload)
    if not items:
        return

    message_id = payload.get("message_id")
    state_key = f"tr_confirm_done_{message_id}"
    done = st.session_state.get(state_key)
    if done:
        st.caption(str(done))
        return

    for index, item in enumerate(items):
        with st.container(border=True):
            st.markdown("**需要你确认后才会执行**")
            st.markdown(_confirmation_summary(db, scope, item))
            if item.get("message"):
                st.caption(str(item["message"]))
            yes, no = st.columns(2)
            if yes.button(
                "确认执行",
                key=f"{state_key}_yes_{index}",
                type="primary",
                use_container_width=True,
            ):
                st.session_state[state_key] = _execute_confirmation(db, scope, item)
                st.rerun()
            if no.button("取消", key=f"{state_key}_no_{index}", use_container_width=True):
                st.session_state[state_key] = "已取消，未做任何改动。"
                st.rerun()


# ---------------------------------------------------------------- 历史会话
def _switch_session(session_id: int) -> None:
    st.session_state[SESSION_KEY] = session_id
    st.session_state.pop(RENAME_KEY, None)
    st.rerun()


def _dismiss_delete_dialog() -> None:
    st.session_state.pop(DELETE_PENDING, None)


@st.dialog("删除对话", width="small", on_dismiss=_dismiss_delete_dialog)
def _delete_dialog(store: ChatStore, sess: ChatSession) -> None:
    st.markdown("确定删除这个对话吗？")
    st.markdown(
        f'<div class="lj-delete-title">{html.escape(sess.title or "新对话")}</div>',
        unsafe_allow_html=True,
    )
    st.caption(f"{sess.message_count} 条消息将被删除，删除后无法恢复。")
    cancel, confirm = st.columns(2)
    with cancel:
        if st.button("取消", key=f"del_no_{sess.id}", use_container_width=True):
            _dismiss_delete_dialog()
            st.rerun()
    with confirm:
        if st.button(
            "确认删除", key=f"del_yes_{sess.id}", type="primary",
            use_container_width=True,
        ):
            store.delete_session(sess.id)
            _dismiss_delete_dialog()
            if st.session_state.get(SESSION_KEY) == sess.id:
                st.session_state[SESSION_KEY] = None
            st.rerun()


def _render_delete_button(sess: ChatSession) -> None:
    """侧栏只显示删除入口，确认弹窗在主页面渲染。"""
    if st.button("🗑", key=f"del_{sess.id}", help="删除这个对话"):
        st.session_state[DELETE_PENDING] = sess.id
        st.rerun()


def _render_session_list(store: ChatStore, current_id: int, names: dict[int, str]) -> None:
    """会话列表：点击切换、🗑 打开删除确认。"""
    cid=st.session_state.get('active_space')
    sessions = store.sessions.list_recent(limit=200,course_id=cid) if cid else store.list_sessions(limit=200)
    if not sessions:
        st.caption("还没有历史对话。")
        return

    for sess in sessions:
        active = sess.id == current_id
        label = sess.title or "新对话"
        scope = _scope_label(sess, names)
        c1, c2 = st.columns([5, 1])
        with c1:
            if st.button(
                f"{'▸ ' if active else ''}{label}",
                key=f"sess_{sess.id}",
                use_container_width=True,
                type="primary" if active else "secondary",
                help=f"{scope} · {sess.message_count} 条消息 · {sess.updated_label}",
            ):
                _switch_session(sess.id)
        with c2:
            _render_delete_button(sess)


def _render_history_search(store: ChatStore, current_id: int) -> None:
    """按关键词搜索历史问答，点开直接跳到对应会话。

    语义是"找我说过/看过的那句话"，所以搜的是消息正文而不是会话标题——
    标题是自动截取的，搜到标题却看不到正文反而更困惑。
    """
    from luojia import history_search

    query = st.text_input(
        "搜索历史对话",
        key="history_query",
        placeholder="关键词，如「霍夫曼」「进程调度」",
        label_visibility="collapsed",
    )
    query = (query or "").strip()
    if len(query) < history_search.MIN_QUERY_CHARS:
        return

    if not history_search.is_ready(store.db):
        st.caption("这台机器的 SQLite 不支持全文索引，历史搜索不可用。")
        return

    hits = history_search.search(store.db, query, limit=20)
    if not hits:
        st.caption(f"没有找到包含「{query}」的问答。")
        return

    # 按会话聚合，避免同一个对话刷屏
    grouped: dict[int, list] = {}
    for hit in hits:
        grouped.setdefault(hit.session_id, []).append(hit)

    st.caption(f"找到 {len(hits)} 条，来自 {len(grouped)} 个对话")
    for session_id, items in list(grouped.items())[:8]:
        title = items[0].session_title or "新对话"
        mark = "（当前）" if session_id == current_id else ""
        with st.expander(f"{title}{mark} · {len(items)} 条"):
            for hit in items[:5]:
                who = "我" if hit.role == "user" else "助手"
                snippet = history_search.excerpt(hit.content, query)
                st.markdown(f"- **{who}**：{html.escape(snippet)}")
            if session_id != current_id and st.button(
                "打开这个对话", key=f"open_hist_{session_id}"
            ):
                _switch_session(session_id)


def _render_session_sidebar(
    store: ChatStore, current: ChatSession, names: dict[int, str]
) -> None:
    st.markdown(
        '<div style="font-size:.74rem;color:var(--lj-muted);letter-spacing:.06em;'
        'text-transform:uppercase;margin-bottom:.45rem;">对话记录</div>',
        unsafe_allow_html=True,
    )

    if not st.session_state.get('active_space'):_render_history_search(store, current.id)

    st.markdown("<div style='height:.5rem'></div>", unsafe_allow_html=True)
    _render_session_list(store, current.id, names)

    st.markdown("<div style='height:.5rem'></div>", unsafe_allow_html=True)
    if st.session_state.get(RENAME_KEY) == current.id:
        new_title = st.text_input(
            "重命名当前对话",
            value=current.title,
            key=f"rename_input_{current.id}",
            label_visibility="collapsed",
        )
        c1, c2 = st.columns(2)
        with c1:
            if st.button("保存", key="rename_save", use_container_width=True):
                store.rename_session(current.id, new_title)
                st.session_state.pop(RENAME_KEY, None)
                st.rerun()
        with c2:
            if st.button("取消", key="rename_cancel", use_container_width=True):
                st.session_state.pop(RENAME_KEY, None)
                st.rerun()
    else:
        if st.button("✎ 重命名当前对话", key="rename_open", use_container_width=True):
            st.session_state[RENAME_KEY] = current.id
            st.rerun()


# ---------------------------------------------------------------- 课程范围
def _render_scope_picker(
    store: ChatStore, session: ChatSession, options: list[tuple[int, str]]
) -> CourseScope:
    """渲染范围选择器，返回**显式的** CourseScope（不只是课程 ID 列表）。

    三种状态严格区分：

    * 「全部课程」→ ``SCOPE_ALL``；
    * 指定了课程且有可用的 → ``SCOPE_SUBSET``（失效的单独列出）；
    * 指定了课程但全部失效 → ``SCOPE_INVALID``，**不自动切回全库**，
      否则历史会话限定的范围会被悄悄放大到用户没授权过的资料。

    改了就立刻写回会话，这样"历史会话重新打开时恢复原范围"不需要额外逻辑。
    """
    if cid:=st.session_state.get('active_space'):
        return CourseScope(mode=SCOPE_SUBSET,course_ids=[cid],requested=[cid])
    if not options:
        return CourseScope(mode=SCOPE_ALL, course_ids=[])

    name_of = dict(options)
    all_ids = [cid for cid, _ in options]

    labels = {"all": f"全部课程（{len(all_ids)} 门）"}
    for cid, nm in options:
        labels[cid] = nm

    # 会话里存的可能是已删除的课程。分成"还能用的"和"没了的"两类，
    # 关键：saved 为空且 requested 不为空 → 说明用户当初指定过课程，
    # 现在全失效了，这是 INVALID，不是 ALL。
    requested = list(session.course_ids)
    saved = [cid for cid in requested if cid in name_of]
    gone = [cid for cid in requested if cid not in name_of]
    wants_custom = session.course_scope == "custom"

    if wants_custom and requested and not saved:
        st.markdown(
            '<div class="lj-note warn" style="margin-bottom:.6rem;">'
            f"这个对话原来指定的 {len(requested)} 门课程都已不存在"
            f"（ID {', '.join(str(i) for i in requested)}），"
            "已停止检索。请重新选择课程，或主动改为「全部课程」。</div>",
            unsafe_allow_html=True,
        )

    c1, c2 = st.columns([2, 3])
    with c1:
        mode = st.radio(
            "检索范围",
            options=["all", "custom"],
            format_func=lambda k: labels["all"] if k == "all" else "指定课程",
            # 全失效时停在 custom，而不是悄悄弹回 all
            index=1 if wants_custom else 0,
            horizontal=True,
            key=f"scope_mode_{session.id}",
        )
    with c2:
        picked: list[int] = []
        if mode == "custom":
            picked = st.multiselect(
                "选择课程（可多选）",
                options=all_ids,
                default=saved,
                format_func=lambda cid: name_of.get(cid, str(cid)),
                key=f"scope_ids_{session.id}",
                label_visibility="collapsed",
                placeholder="请选择课程",
            )
            if not picked:
                st.caption(
                    "还没有选中任何课程。选定之前不会检索，"
                    "也不会替你扩大到全部课程。"
                )

    if mode == "all":
        scope = CourseScope(mode=SCOPE_ALL, course_ids=list(all_ids))
    elif picked:
        scope = CourseScope(
            mode=SCOPE_SUBSET,
            requested=list(requested) or list(picked),
            course_ids=list(picked),
            invalid=[i for i in gone if i not in picked],
        )
    else:
        # 停在「指定课程」但一门都没选 / 全都失效
        scope = CourseScope(
            mode=SCOPE_INVALID,
            requested=list(requested),
            course_ids=[],
            invalid=list(requested),
        )

    # 范围变了就写回会话（比较后再写，避免每次重跑都 UPDATE）
    new_ids = list(scope.course_ids) if not scope.is_all else []
    new_scope = "auto" if scope.is_all else "custom"
    if new_ids != list(session.course_ids) or new_scope != session.course_scope:
        store.set_scope(session.id, new_ids if new_scope == "custom" else [])
        session.course_ids = new_ids
        session.course_scope = new_scope

    return scope


# ---------------------------------------------------------------- 主渲染
def render() -> None:
    db = get_db()
    if cid:=st.session_state.get('active_space'):
        prior=ChatStore(db).sessions.get(st.session_state.get(SESSION_KEY)) if st.session_state.get(SESSION_KEY) else None
        if prior and (prior.course_scope!='custom' or prior.course_ids!=[cid]):st.session_state.pop(SESSION_KEY,None)
    from luojia.scoped_workspace import is_local_text_chat
    if is_local_text_chat(db,st.session_state.get(SESSION_KEY)):
        from luojia.pages import reading
        reading.render(db,session_id=st.session_state[SESSION_KEY])
        return
    store = ChatStore(db)

    page_header(
        "AI 智能问答",
        "根据所选资料回答问题，可随时查看原文。",
    )

    llm_ok, emb_ok, hint = _readiness(db)
    ready = llm_ok and emb_ok
    options = _course_options(db)
    names = dict(options)
    agent_ok, agent_hint = _agent_availability(db)

    # 会话指针：没有就建一个。刷新页面时它还在，因为只是指针；
    # 真正的对话内容在数据库里，重启也在。
    session = store.ensure_session(st.session_state.get(SESSION_KEY),course_id=st.session_state.get('active_space'))
    st.session_state[SESSION_KEY] = session.id
    from luojia.workspace_navigation import chat_origin, show_original
    origin=chat_origin(st.session_state,db,session.id)
    if origin:
        st.caption('从资料「'+origin['filename']+'」进入；问答按课程检索，不是只检索这一份资料。当前范围以下方选择为准。')
        if st.button('返回来源资料与原文',key='chat_library_return'):
            st.session_state.library_return_context=origin['return_context']
            show_original(st.session_state,origin['id']);st.rerun()
    messages = store.ui_messages(session.id)

    if hint:
        st.markdown(
            f'<div class="lj-note warn" style="margin-bottom:.9rem;">'
            f"⚠️ {html.escape(hint)}，问答可能无法使用。</div>",
            unsafe_allow_html=True,
        )
    has_index = _index_guidance(db,options)

    with st.sidebar:
        _render_session_sidebar(store, session, names)

    with st.container(key="chat_workspace"):
        # ---------- 模式（Phase 4.3.3-B / B3）：默认普通问答，两种模式共用本页
        switches, settings, fresh = st.columns([3,1.5,1.5], vertical_alignment="top")
        with switches:
            mode = _render_mode_switch(session.id, agent_ok, agent_hint)
        if fresh.button("新对话", icon=":material/add:", width="stretch", key="new_session"):
            if messages:
                cid = st.session_state.get('active_space')
                _switch_session(store.new_session([cid] if cid else None).id)
            else:
                st.toast("可以直接输入第一个问题")

        # ---------- 检索设置
        with settings.popover("检索", icon=":material/tune:", width="stretch"):
            c1, c2 = st.columns(2)
            with c1:
                top_k = st.slider(
                    "每个空间最多参考的片段数",
                    min_value=1,
                    max_value=RAG_MAX_TOP_K,
                    value=RAG_TOP_K,
                    help="从所选范围内取相似度最高的前 N 条进入上下文",
                    key="rag_top_k",
                )
            with c2:
                min_score = st.slider(
                    "最低相关度",
                    min_value=0.0,
                    max_value=0.9,
                    value=float(RAG_MIN_SCORE),
                    step=0.05,
                    help=(
                        "低于该相似度的片段不进入上下文。默认 0.50 是实测值："
                        "资料里讲过的内容通常能到 0.5 以上，无关问题基本在 0.47 以下。"
                        "调高更严格（少答但更准），调低更宽松（可能答非所问）"
                    ),
                    key="rag_min_score",
                )

            # 灰区锚定：默认开。关掉就回到 4.2.2 的行为（只看分数）。
            from luojia.retrieval import (
                anchor_gate_enabled,
                set_anchor_gate,
            )

            anchor_now = anchor_gate_enabled(db)
            anchor_next = st.toggle(
                "相关度不明确时核对关键词",
                value=anchor_now,
                help=(
                    f"相似度落在 {RAG_ANCHOR_BAND_LOW:.2f}~{RAG_ANCHOR_BAND_HIGH:.2f} "
                    "之间的片段，额外要求问题里的关键词在原文中出现，"
                    f"否则不进上下文（实测把资料外误答从 4/6 降到 1/6，"
                    "且不影响资料内问题的召回）。关掉则只看相似度分数。"
                ),
                key="rag_anchor_toggle",
            )
            if anchor_next != anchor_now:
                set_anchor_gate(db, anchor_next)
                st.rerun()

        # ---------- 课程范围
        scope = _render_scope_picker(store, session, options)
        from luojia.scoped_workspace import session_scope
        scope=session_scope(db,session.id,scope)
        if scope.document_ids is not None:st.info(f'此会话锁定筛选快照中的 {len(scope.document_ids)} 份有效资料，后导入资料不会加入。请使用普通问答，智能助手不支持指定资料。')
        scope_text = names.get(st.session_state.get("active_space")) or scope.label
        if scope.invalid and not scope.is_all:
            scope_text += f"（失效 {len(scope.invalid)} 门）"
        st.markdown(
            f'<div style="font-size:.76rem;color:var(--lj-muted);margin:.1rem 0 .8rem;">'
            f"当前检索范围：<b style='color:var(--lj-ink);'>{html.escape(scope_text)}</b>"
            + "</div>",
            unsafe_allow_html=True,
        )

        # ---------- 待确认操作（CONFIRM 级工具被拒时）
        # 刻意放在 scope 之后：卡片要把资料 ID 换成文件名，需要当前授权范围；
        # 而消息渲染发生在这之前，那时 scope 还没算出来。
        # 只渲染**最近一条**带待确认的消息：历史里更早的卡片留着也没有意义，
        # 而且一次性摊开多张确认卡片会让用户分不清自己在确认哪一次。
        latest_pending = next(
            (item for item in reversed(messages) if _pending_confirmations(item)), None
        )
        if latest_pending is not None:
            _render_confirmation(latest_pending, db, scope)

        if mode == MODE_AGENT:
            # 工具侧的检索器不读这两个滑块（tool_handlers.py:450-453 原文：
            # 「滑块的当前值活在 session_state 里，工具侧不读它」）。明说一句，
            # 免得用户以为调了 Top-K 在 Agent 模式下也生效。
            st.caption(
                f"智能助手使用默认设置（最多参考 {RAG_TOP_K} 条、"
                f"最低相关度 {RAG_MIN_SCORE:.2f}）。滑块只影响普通问答。"
            )

        if mode == MODE_AGENT:
            from luojia.pages.agent_organization_panel import render as render_organization
            render_organization(db, session.id, scope)

        # ---------- 消息区
        if not messages and has_index:
            st.markdown('#### 想了解什么？')
            st.caption('选一个问题填入输入框，修改后再发送。')
            cols = st.columns(len(_EXAMPLES))
            for col, example in zip(cols, _EXAMPLES):
                with col:
                    if st.button(
                        example,
                        key=f"ex_{example}",
                        use_container_width=True,
                        disabled=_input_disabled(ready, mode, agent_ok),
                    ):
                        st.session_state["chat_input_"+str(session.id)] = example
                        st.rerun()
        else:
            for payload in messages:
                role = payload.get("role")
                if role == "user":
                    with st.chat_message("user", avatar=":material/person:"):
                        st.markdown(payload["content"])
                else:
                    with st.chat_message("assistant", avatar=":material/chat:"):
                        _render_assistant(payload)
                        answer=payload.get('answer')
                        if answer is not None and answer.usable:
                            from luojia.pages.research_notes import render_save
                            render_save(db,payload.get('message_id'))

        # ---------- 输入
        # Agent 模式下若模型不支持工具调用，输入直接禁用：这比「先发出去再
        # 失败」诚实，也避免了静默降级成普通 RAG（那会让用户以为在跑 Agent）。
        from luojia.embedding_workflow import remote_config
        remote_query = remote_config(db) is not None
        conversation_mode = '独立提问'
        if mode == MODE_RAG:
            conversation_mode = st.radio('本次问答方式', ['独立提问', '连续追问'],
                index=0, horizontal=True, key='rag_conversation_'+str(session.id))
            if remote_query:
                st.caption('远程向量服务仅接收本次问题；如选择连续追问，旧问答须在发送预览中另行核对后才发送给回答模型。')
            else:
                st.caption('独立提问不发送旧问题和旧回答；连续追问只使用同范围内的有效问答。')
    # At the page root Streamlit keeps the composer visible while scrolling.
    prompt = st.chat_input(
        (conversation_mode+" · " if ready and mode==MODE_RAG else "")+_input_placeholder(ready, mode, agent_ok),
        key="chat_input_"+str(session.id),
        disabled=_input_disabled(ready, mode, agent_ok),
    )
    with st.container(key="chat_actions"):
        pending = st.session_state.pop("rag_pending", None)
        question = (prompt or pending or "").strip()

        if question:
            from luojia.embedding_workflow import remote_config
            if remote_config(db) is not None:
                if mode==MODE_AGENT:st.warning('远程向量查询需要逐次核对原始问题；Agent可能生成新的查询，本次未发送。请切换普通问答。')
                else:st.session_state['emb_question_'+str(session.id)]=question
            else:
                _handle_question(db,store,session,question,scope,top_k,min_score,mode=mode,continuous=conversation_mode=='连续追问')

        from luojia.embedding_workflow import remote_config
        if remote_config(db) is not None and mode==MODE_RAG:
            question_key='emb_question_'+str(session.id)
            if st.session_state.get(question_key):
                from luojia.pages.embedding_consent import render_query_request
                edited=st.text_area('待核对的问题',key=question_key,max_chars=4000)
                render_query_request(db,edited,scope,slot='chat_emb_'+str(session.id),session_id=session.id,top_k=top_k,min_score=min_score,continuous=conversation_mode=='连续追问')
            from luojia.pages.embedding_consent import render_history
            render_history(db,key='chat_emb_history_'+str(session.id))

        # ---------- 底部
        if messages:
            st.caption(
                f"共 {len(messages)} 条消息 · 对话已保存在本机"
            )

    pending_id = st.session_state.get(DELETE_PENDING)
    if pending_id is not None:
        pending = store.sessions.get(pending_id)
        if pending is None:
            _dismiss_delete_dialog()
        else:
            _delete_dialog(store, pending)


def _handle_question(
    db,
    store: ChatStore,
    session: ChatSession,
    question: str,
    scope: CourseScope,
    top_k: int,
    min_score: float,
    *,
    mode: str = MODE_RAG,
    continuous: bool = False,
) -> None:
    """按模式分流；两种模式共用「先存问题 → 生成 → 存回答 → 重跑」的顺序。

    ``mode`` 默认 ``rag``：既有调用方不传就是原行为，普通问答这条路
    一个字节都没改（回归测试的 ``test_rag`` 系列也是这么锁的）。
    """
    # ``scope`` 可能为 None（单测与既有调用方直接调本函数时不构造范围对象）。
    # 没有范围不等于「受限资料会话」，只是没信息，交给下面两条分支各自处理；
    # 这里崩一个 AttributeError 对谁都没帮助。
    if scope is not None and scope.document_ids is not None:
        from luojia.scoped_workspace import local_only
        try:local_only(db)
        except ValueError as exc:st.error(str(exc));return
        if _normalize_mode(mode)==MODE_AGENT:st.error('受限资料会话不执行课程级Agent，请使用普通问答。');return
    if _normalize_mode(mode) == MODE_AGENT:
        _handle_agent_question(db, store, session, question, scope)
        return

    _handle_rag_question(db, store, session, question, scope, top_k, min_score, continuous=continuous)


def _handle_rag_question(
    db,
    store: ChatStore,
    session: ChatSession,
    question: str,
    scope: CourseScope,
    top_k: int,
    min_score: float,
    *,
    continuous: bool = False,
) -> None:
    """普通问答：落库 → 生成 → 落库 → 重跑（Phase 4.1/4.2 原样，仅换了个名字）。

    顺序上先存问题，再生成，最后存回答。这样即使生成中途崩溃/断网，
    用户的问题不会丢，也能在历史里看到"这轮失败了"。

    ``scope`` 是显式范围：即使它一门课都不可用，也不会被解释成"全库"。
    """
    store.add_question(session.id, question)

    # 历史要在"存了本轮问题"之后取，并排除最后一条（它就是要问的这句）
    history = store.rag_history(session.id, scope=scope, continuous=continuous)

    with st.chat_message("user", avatar=":material/person:"):
        st.markdown(question)
    with st.chat_message("assistant", avatar=":material/chat:"):
        with st.spinner("正在检索你的资料并组织回答…"):
            try:
                if scope.document_ids is not None:
                    backend=getattr(db,'s5_retriever',None)
                    if backend is None:raise RagError('本地向量入口未受控启用，未打开旧索引。')
                    from luojia.retrieval import Retriever
                    pipeline=RagPipeline(db=db,retriever=Retriever(db,backend.store,min_score=min_score))
                else:pipeline = RagPipeline(db=db)
                pipeline.retriever.min_score = min_score
                answer = pipeline.answer(
                    question,
                    history=history,
                    top_k=top_k,
                    scope=scope,
                )
                store.add_answer(session.id, answer)
            except RagError as exc:
                # 失败就记失败，不写一条假的成功回答
                store.add_answer(session.id, None, error=str(exc), trace_json={'retrieval': {'scope': scope.to_dict()}})
            except Exception as exc:  # noqa: BLE001
                store.add_answer(
                    session.id, None, error=f"问答失败：{exc}", trace_json={'retrieval': {'scope': scope.to_dict()}}
                )
    st.rerun()


# ---------------------------------------------------------------- Agent 模式
def _handle_agent_question(
    db,
    store: ChatStore,
    session: ChatSession,
    question: str,
    scope: CourseScope,
) -> None:
    """Agent 模式的一轮：存问题 → 用户气泡 → 跑任务 → 重跑。

    与 RAG 的区别只有执行方式：runner 的 ``run_task`` 是同步阻塞的、
    没有事件回调，所以这里只能给一个诚实的通用状态（见 :func:`_agent_turn`），
    具体调了哪个工具、花了多久，要等 ``trace`` 落库后由时间线展示。
    """
    store.add_question(session.id, question)
    history = build_history(store.llm_history(session.id)[:-1])

    with st.chat_message("user", avatar=":material/person:"):
        st.markdown(question)
    with st.chat_message("assistant", avatar=":material/chat:"):
        _agent_turn(db, store, session, question, scope, history)
    st.rerun()


def _agent_turn(
    db,
    store: ChatStore,
    session: ChatSession,
    question: str,
    scope: CourseScope,
    history: list[dict],
) -> None:
    """真正调用 :func:`luojia.agent_run.run_agent_task`（**不含** ``st.rerun``）。

    不含重跑是为了能单测：AppTest 里直接调本函数，断言「调了门面、落了库、
    错误有提示」，而不会被 ``st.rerun`` 卷进无限重跑。

    Scope 检查放在门面之前：INVALID 一律**不进入 runner**（一个 token 都不烧），
    只落一条失败记录把原因说清楚。门面自己也会挡住 INVALID（``agent_run.py``
    的 ``FINISH_SCOPE_INVALID``），这里多做一道，是因为界面有义务在用户按下
    回车后立刻给出人能看懂的说明，而不是等一次同步调用转一圈再解释。
    """
    if scope is None or scope.is_invalid:
        detail = scope.message if scope is not None else "未提供课程授权范围"
        st.error(f"**Agent 未执行**：{detail}")
        st.caption("请重新选择课程范围，或切换为「全部课程」后重试。")
        store.add_answer(session.id, None, error=f"Agent 未执行：{detail}")
        return

    # 状态文案只描述真实阶段：整段执行就是一次同步调用，所以只有一个
    # 「执行中」+ 结束态。绝不在这里滚动播放"正在调用 search_knowledge"。
    with st.status("正在执行学习任务…", expanded=False) as status:
        try:
            management = {}
            if st.session_state.get(f'agent_organize_{session.id}', False) and scope.document_ids is None:
                from luojia.agent_organization import AgentOrganization, management_registry, management_model_call, MANAGEMENT_PROMPT
                from luojia.agent.runner import DEFAULT_SYSTEM_PROMPT
                service = AgentOrganization(db, session.id, scope.course_ids)
                management = dict(call_model=management_model_call(db), registry=management_registry(service),
                                  system_prompt=DEFAULT_SYSTEM_PROMPT + MANAGEMENT_PROMPT)
            result = run_agent_task(
                question,
                scope=scope,
                db=db,
                session_id=session.id,
                store=store,
                history=history,
                **management,
            )
        except AgentTaskError as exc:
            # 门面前置条件不满足（未配置模型等）：不伪造回答，记失败原因
            status.update(label="Agent 任务未能开始", state="error")
            store.add_answer(session.id, None, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - 界面不能因为 Agent 崩掉
            status.update(label="Agent 任务失败", state="error")
            store.add_answer(session.id, None, error=f"Agent 任务失败：{exc}")
        else:
            # 门面把失败也收敛进 AgentRun（不抛），所以这里要按 status 判断，
            # 不能看到「返回了」就当成功。
            if result.run.status == STATUS_FAILED:
                status.update(label="Agent 任务失败", state="error")
            else:
                status.update(label="Agent 已完成", state="complete")
