"""RAG 问答：检索 → 拼上下文 → 调对话模型 → 带引用返回。

设计要点
--------
**检索与生成严格分离**：先拿到明确的相关片段，再决定要不要调模型。
如果检索不到足够相关的内容，直接告诉用户"没找到"，不调模型——
这样既省钱，也不会让模型用通用知识编造出"看起来像来自你的资料"的答案。

**引用可溯源**：上下文里每个片段都带 ``[S1] [S2]`` 标号，提示词要求模型
在用到某段时标注来源。返回给界面的 ``Citation`` 保留了文件名、页码、
相似度，用户能直接核对原文。

**上下文有预算**：按 ``RAG_CONTEXT_CHAR_BUDGET`` 截断，避免长文档把
token 撑爆；截断时保留高分片段，从低分开始丢。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from luojia.citation_utils import (  # Phase 4.3.2-D：实现已逐字抽到该纯模块
    CITE_RE as _CITE_RE,
    has_any_citation as _has_any_citation,
    looks_like_refusal,  # noqa: F401  —— 旧导入路径 luojia.rag.looks_like_refusal 不变
    normalize_citation_marks as _normalize_citation_marks,
    used_citation_indexes,  # noqa: F401  —— chat.py / tests 仍从本模块导入
)
from luojia.config import (
    DEFAULT_CHAT_TEMPERATURE,
    DEFAULT_MAX_TOKENS,
    RAG_CONTEXT_CHAR_BUDGET,
    RAG_HISTORY_TURNS,
    RAG_NEAR_MISS_MARGIN,
    RAG_TOP_K,
)
from luojia.db import Database, get_db
from luojia.retrieval import (
    CourseScope,
    RetrievalError,
    RetrievalResult,
    RetrievedChunk,
    Retriever,
)


class RagError(RuntimeError):
    """问答链路失败（模型未配置、调用出错等）。"""


# ---------------------------------------------------------------- 结果结构
@dataclass(slots=True)
class Citation:
    """一条引用来源。"""

    index: int                  # 对应正文里的 [S1] [S2]
    course_name: str
    filename: str
    locator: str
    score: float
    document_id: int
    chunk_uid: str
    page_no: int | None = None
    excerpt: str = ""           # 片段原文，供界面展开核对
    #: Phase 5.2 G2.3：正文来源。``native`` / ``ocr`` / ``""``（未知）
    source: str = ""
    #: 给用户看的来源名，如「OCR 识别（质量偏低）」
    source_label: str = ""

    @property
    def from_ocr(self) -> bool:
        return self.source == "ocr"

    @property
    def label(self) -> str:
        bits = [self.course_name or "未知课程", self.filename]
        if self.locator:
            bits.append(self.locator)
        return " · ".join(bits)

    def to_dict(self) -> dict:
        """序列化到 ``messages.citations_json``。

        刻意存**完整快照**（含原文片段）而不是只存 chunk_uid：
        重新索引或删除原文档后，历史对话仍要能展开当时的原文。
        """
        return {
            "index": self.index,
            "course_name": self.course_name,
            "filename": self.filename,
            "locator": self.locator,
            "score": round(self.score, 6),
            "document_id": self.document_id,
            "chunk_uid": self.chunk_uid,
            "page_no": self.page_no,
            "excerpt": self.excerpt,
            # 来源也进快照：历史对话回放时要能看出「当时这条是识别文本」，
            # 而重新索引后 quality_json 可能已经变了。
            "source": self.source,
            "source_label": self.source_label,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Citation":
        return cls(
            index=int(data.get("index") or 0),
            course_name=data.get("course_name") or "",
            filename=data.get("filename") or "",
            locator=data.get("locator") or "",
            score=float(data.get("score") or 0.0),
            document_id=int(data.get("document_id") or 0),
            chunk_uid=data.get("chunk_uid") or "",
            page_no=data.get("page_no"),
            excerpt=data.get("excerpt") or "",
            # G2.3 之前落库的引用没有这两个字段：保持空串，界面不显示来源标记，
            # 而不是猜一个「原生文本」出来。
            source=data.get("source") or "",
            source_label=data.get("source_label") or "",
        )


@dataclass(slots=True)
class RagAnswer:
    """一次完整的问答结果。"""

    question: str
    answer: str
    citations: list[Citation] = field(default_factory=list)
    found: bool = True                    # 是否检索到相关内容
    refused: bool = False                 # 模型是否判定"资料不足以回答"
    scope_invalid: bool = False           # 指定的课程是否全部失效（不检索）
    retrieval: RetrievalResult | None = None
    model: str = ""
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    warnings: list[str] = field(default_factory=list)
    no_result_message: str = ""
    candidate_sources: list[Citation] = field(default_factory=list)
    response_state: str = ""
    usage_call_id: str | None = None

    @property
    def retrieval_state(self) -> str:
        if self.retrieval and self.retrieval.total_candidates:
            return 'candidates_found'
        return 'candidates_found' if self.found else 'no_candidates'

    @property
    def answer_state(self) -> str:
        if self.response_state:
            return self.response_state
        if not self.answer.strip():
            return 'no_answer'
        return 'refused' if self.refused else 'answered'

    @property
    def usable(self) -> bool:
        """是否拿到了可用的、有资料支撑的回答。"""
        return self.found and not self.refused and bool(self.answer)

    @property
    def blocked_by_scope(self) -> bool:
        """回答缺失是因为"指定课程全部失效"，而不是资料里没有。"""
        return self.scope_invalid or bool(
            self.retrieval and self.retrieval.scope_invalid
        )

    # ------------------------------------------------------------ 持久化
    def meta_dict(self) -> dict:
        """存进 ``messages.trace_json`` 的可核对信息（不含原文，控制体积）。"""
        r = self.retrieval
        return {
            "model": self.model,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "found": self.found,
            "refused": self.refused,
            "scope_invalid": self.scope_invalid,
            "warnings": list(self.warnings),
            "no_result_message": self.no_result_message,
            "response_state": self.answer_state,
            "usage_call_id": self.usage_call_id,
            "candidate_sources": [c.to_dict() for c in self.candidate_sources],
            "retrieval": None
            if r is None
            else {
                "courses_searched": r.courses_searched,
                "total_candidates": r.total_candidates,
                "used_chunks": r.used_chunks,
                "min_score": round(r.min_score, 4),
                "best_score": round(r.ceiling, 4),
                "embedding_model": r.embedding_model,
                "course_ids": list(getattr(r, "course_ids", []) or []),
                "scope": (r.scope.to_dict() if getattr(r, "scope", None) else None),
                "hybrid": bool(getattr(r, "hybrid", False)),
                "lexical_candidates": int(getattr(r, "lexical_candidates", 0) or 0),
                # Phase 4.2.3：锚定校验的结论必须落库。否则历史回放时
                # 用户看到"候选 6 条、进入上下文 0 条"却查不到原因——
                # 当时挡掉的那几条（分数够、关键词没出现）是最有说服力的解释。
                "anchor_enabled": bool(getattr(r, "anchor_enabled", False)),
                "anchor_blocked": int(getattr(r, "anchor_blocked", 0) or 0),
                # Phase 5.2 G2.3：进入上下文的片段里有几条来自 OCR。
                # 落库是为了历史回放时还能说清「那次回答用到了识别文本」。
                "ocr_chunks": int(getattr(r, "ocr_chunks", 0) or 0),
                "anchor_decisions": [
                    {
                        "chunk_uid": d.chunk_uid,
                        "score": round(d.score, 4),
                        "coverage": round(d.coverage, 4),
                        "passed": bool(d.passed),
                        "in_band": bool(d.in_band),
                    }
                    for d in (getattr(r, "anchor_decisions", None) or [])
                ],
            },
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RagAnswer":
        """从数据库记录还原（供历史会话渲染）。

        还原出来的对象**不带 retrieval.chunks**——原文片段已经在
        ``citations`` 里了，重复存一份只会让 JSON 翻倍。
        """
        meta = data.get("meta") or {}
        r = meta.get("retrieval") or None
        retrieval = None
        if r:
            retrieval = RetrievalResult(
                query=data.get("question") or "",
                chunks=[],
                courses_searched=int(r.get("courses_searched") or 0),
                total_candidates=int(r.get("total_candidates") or 0),
                min_score=float(r.get("min_score") or 0.0),
                embedding_model=r.get("embedding_model") or "",
                warnings=[],
                best_score=float(r.get("best_score") or 0.0),
                hybrid=bool(r.get("hybrid", False)),
                lexical_candidates=int(r.get("lexical_candidates") or 0),
                anchor_enabled=bool(r.get("anchor_enabled", False)),
                anchor_blocked=int(r.get("anchor_blocked") or 0),
                ocr_chunks=int(r.get("ocr_chunks") or 0),
            )
            from luojia.retrieval import AnchorDecision

            retrieval.anchor_decisions = [
                AnchorDecision(
                    chunk_uid=str(d.get("chunk_uid") or ""),
                    score=float(d.get("score") or 0.0),
                    coverage=float(d.get("coverage") or 0.0),
                    passed=bool(d.get("passed", True)),
                    in_band=bool(d.get("in_band", True)),
                )
                for d in (r.get("anchor_decisions") or [])
            ]
            retrieval.stored_used_chunks = int(r.get("used_chunks") or 0)
            retrieval.course_ids = [int(x) for x in (r.get("course_ids") or [])]
            if r.get("scope"):
                retrieval.scope = CourseScope.from_dict(r.get("scope"))

        status = data.get("status") or ""
        return cls(
            question=data.get("question") or "",
            answer=data.get("answer") or "",
            citations=[Citation.from_dict(c) for c in (data.get("citations") or [])],
            found=bool(meta.get("found", status != "no_result")),
            refused=bool(meta.get("refused", status == "refused")),
            scope_invalid=bool(meta.get("scope_invalid", False)),
            retrieval=retrieval,
            model=meta.get("model") or "",
            latency_ms=int(meta.get("latency_ms") or 0),
            prompt_tokens=int(meta.get("prompt_tokens") or 0),
            completion_tokens=int(meta.get("completion_tokens") or 0),
            warnings=list(meta.get("warnings") or []),
            no_result_message=meta.get("no_result_message") or "",
            response_state=meta.get('response_state') or '',
            usage_call_id=meta.get('usage_call_id'),
            candidate_sources=[Citation.from_dict(c) for c in meta.get('candidate_sources', [])],
        )


# ---------------------------------------------------------------- 提示词
SYSTEM_PROMPT = """你是一个严谨的课程学习助手，只依据用户提供的资料片段回答问题。

回答规则：
1. 只使用【资料片段】中的信息作答，不要引入片段之外的常识或猜测。
2. 每处引用资料的地方，在句末标注来源编号，如 [S1]、[S2][S3]。
3. 如果片段不足以回答，直接说"根据现有资料无法回答"，并说明缺少什么信息，
   不要编造。
4. 用简体中文回答，结构清晰；较复杂的概念可分点说明。
5. 不要复述片段原文，要提炼、归纳后再表达。
6. 不要在回答里提到"片段""上下文""提示词"这类系统词汇，直接讲知识本身。"""

NO_RESULT_TEMPLATE = (
    "在现有资料中没有找到与「{question}」足够相关的内容。\n\n"
    "当前知识库共检索 {searched} 门课程、{candidates} 个候选片段，"
    "最相关的一条相似度为 {top:.3f}，低于设定的相关阈值 {threshold:.2f}。\n\n"
    "建议：\n"
    "- 换一种问法，或使用资料中出现的术语\n"
    "- 在「我的知识库」确认相关资料已上传并完成索引\n"
    "- 如果资料确实不含这部分内容，需要先补充上传"
)

NEAR_MISS_TEMPLATE = (
    "\n\n补充：最相关的一条已有 {top:.3f}，只比阈值低 {gap:.2f}。"
    "如果你确信资料里讲过这部分，可以到「检索设置」把阈值调到 {suggest:.2f} 以下再问一次。"
)


def _no_result_message(question: str, retrieval: RetrievalResult) -> str:
    """没有可用片段时给用户的话。

    差一点点就够阈值的情况单独提示，否则用户会以为资料里压根没有。
    """
    text = NO_RESULT_TEMPLATE.format(
        question=question,
        searched=retrieval.courses_searched,
        candidates=retrieval.total_candidates,
        top=retrieval.ceiling,
        threshold=retrieval.min_score,
    )
    gap = retrieval.min_score - retrieval.ceiling
    if retrieval.ceiling > 0 and 0 < gap <= RAG_NEAR_MISS_MARGIN:
        text += NEAR_MISS_TEMPLATE.format(
            top=retrieval.ceiling,
            gap=gap,
            suggest=max(0.0, retrieval.ceiling - 0.01),
        )
    return text


def _build_context(chunks: list[RetrievedChunk], budget: int) -> tuple[str, list[RetrievedChunk]]:
    """把片段拼成带编号的上下文，按预算截断（保留高分）。"""
    blocks: list[str] = []
    used = 0
    kept: list[RetrievedChunk] = []

    for i, chunk in enumerate(chunks, start=1):
        head = f"[S{i}] 来源：{chunk.citation_label}"
        body = chunk.content.strip()
        block = f"{head}\n{body}"

        if used + len(block) > budget and kept:
            # 预算用尽：不再追加，但已保留的仍然可用
            break
        if len(block) > budget and not kept:
            # 单条就超预算：硬截断，保证至少有一段可用
            block = block[:budget] + "…（内容过长已截断）"

        blocks.append(block)
        kept.append(chunk)
        used += len(block)

    return "\n\n---\n\n".join(blocks), kept


# ---------------------------------------------------------------- 拒答识别
# looks_like_refusal 与 _REFUSAL_PATTERNS 已逐字抽到 luojia.citation_utils
# （Phase 4.3.2-D，理由见该模块 docstring），由本模块顶部 import 即 re-export。


def _trim_history(messages: list[dict], turns: int) -> list[dict]:
    """只保留最近 N 轮对话，避免上下文无限增长。"""
    if turns <= 0:
        return []
    keep = turns * 2
    return messages[-keep:] if len(messages) > keep else list(messages)


def _to_citations(chunks: list[RetrievedChunk]) -> list[Citation]:
    return [
        Citation(
            index=i,
            course_name=c.course_name,
            filename=c.filename,
            locator=c.locator or (f"第 {c.page_no} 页" if c.page_no and c.page_no > 0 else ""),
            score=c.score,
            document_id=c.document_id,
            chunk_uid=c.chunk_uid,
            page_no=c.page_no,
            excerpt=c.content.strip(),
            source=getattr(c, "source", "") or "",
            source_label=getattr(c, "source_label", "") or "",
        )
        for i, c in enumerate(chunks, start=1)
    ]


# ---------------------------------------------------------------- 编排
class RagPipeline:
    """检索增强问答。

    ``retriever`` / ``db`` 可注入，便于测试。
    """

    def __init__(
        self,
        db: Database | None = None,
        retriever: Retriever | None = None,
    ) -> None:
        self.db = db or get_db()
        self.retriever = retriever or Retriever(db=self.db)

    # ------------------------------------------------------------ 模型
    def _resolve_llm(self):
        from luojia.model_configs import LLMConfigRepository

        config = LLMConfigRepository(self.db).get_active()
        if config is None:
            raise RagError(
                "尚未配置对话模型，请先到「模型管理 → 对话模型」添加并设为当前模型"
            )
        return config

    # ------------------------------------------------------------ 问答
    def answer(
        self,
        question: str,
        *,
        history: list[dict] | None = None,
        top_k: int = RAG_TOP_K,
        course_ids: list[int] | None = None,
        scope: "CourseScope | None" = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        context_budget: int = RAG_CONTEXT_CHAR_BUDGET,
        embedding_authorization=None,
    ) -> RagAnswer:
        """生成一次回答。

        ``scope`` 是显式的三态范围（推荐）；``course_ids`` 保留为兼容入口。
        传了 ``scope`` 就完全按它走——**即使它的 course_ids 为空也不会回落全库**，
        这是 4.2.1 修掉的静默扩大范围问题。
        """
        question = (question or "").strip()
        if not question:
            raise RagError("问题不能为空")

        # ---------------- 1. 检索
        try:
            if scope is not None:
                retrieval = self.retriever.search_in_scope(
                    question, scope=scope, top_k=top_k,
                    **(dict(embedding_authorization=embedding_authorization) if embedding_authorization is not None else {}),
                )
            else:
                retrieval = self.retriever.search(
                    question, top_k=top_k, course_ids=course_ids
                )
        except RetrievalError as exc:
            raise RagError(str(exc)) from exc

        warnings = list(retrieval.warnings)

        # ---------------- 2a. 指定的课程全部失效：停止，不检索也不生成
        # 这种情况和"资料里没有"完全不同：用户的授权范围本身已经不存在了。
        # 如果落回全库，答案会来自他根本没选过的资料。
        if retrieval.scope_invalid:
            return RagAnswer(
                question=question,
                answer="",
                citations=[],
                found=False,
                scope_invalid=True,
                retrieval=retrieval,
                warnings=warnings,
                no_result_message=(
                    (retrieval.scope.message if retrieval.scope else "")
                    + "\n\n这个对话原本限定了检索范围，现在这些课程都已不可用。"
                    "请在上方「检索范围」里重新选择课程，或切换到「全部课程」。"
                ),
            )

        # ---------------- 2. 没有相关内容：不调模型，明确告知
        if not retrieval.has_relevant:
            return RagAnswer(
                question=question,
                answer="",
                citations=[],
                found=False,
                retrieval=retrieval,
                warnings=warnings,
                no_result_message=_no_result_message(question, retrieval),
            )

        # ---------------- 3. 拼上下文
        context, kept = _build_context(retrieval.chunks, context_budget)
        if len(kept) < len(retrieval.chunks):
            warnings.append(
                f"上下文预算 {context_budget} 字符，实际使用前 {len(kept)} 条片段"
            )

        config = self._resolve_llm()

        history_msgs = _trim_history(history or [], RAG_HISTORY_TURNS)
        user_block = (
            f"【资料片段】\n{context}\n\n"
            f"【用户问题】\n{question}\n\n"
            "请依据上面的资料片段回答，并在引用处标注 [S编号]。"
        )

        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(history_msgs)
        messages.append({"role": "user", "content": user_block})

        # ---------------- 4. 调模型
        from luojia.llm.client import chat as llm_chat
        from luojia.llm.errors import describe_exception

        try:
            from luojia.ai_usage import UsageLedger
            with UsageLedger(self.db).scope('question_answer'):
                result = llm_chat(
                    protocol=config.protocol,
                    base_url=config.base_url,
                    api_key=config.api_key() or "",
                    model=config.model_id,
                    messages=messages,
                    temperature=(
                        config.temperature if temperature is None else temperature
                    ),
                    max_tokens=(
                        config.max_tokens if max_tokens is None else max_tokens
                    ),
                    provider=config.provider_key or "custom",
                )
        except Exception as exc:  # noqa: BLE001
            err = describe_exception(exc, base_url=config.base_url, model=config.model_id)
            raise RagError(f"{err.title}：{err.detail}" if err.detail else err.title) from exc

        answer_text = (result.content or "").strip()
        if not answer_text:
            raise RagError("模型返回了空内容，请稍后重试或换一个模型")

        answer_text = _normalize_citation_marks(answer_text, len(kept))
        refused = looks_like_refusal(answer_text)
        # Do not promote candidate evidence to verified citations on refusal.
        from luojia.citation_utils import classify_answer
        response_state = classify_answer(answer_text)

        # 模型说"资料不够"时，不要拿未被引用的片段当"来源"展示，
        # 否则用户会以为这些片段支撑了回答。
        if refused:
            citations: list[Citation] = []
            warnings.append(
                "检索到了一些片段，但模型判断它们不足以回答这个问题；"
                "可展开「检索详情」查看召回了什么"
            )
        else:
            citations = _to_citations(kept)
            ocr_used = sum(1 for c in citations if c.from_ocr)
            if ocr_used:
                # 不把识别文本说成「原原本本的资料」：明确告知这部分正文是
                # 从图片里认出来的，可能有错字，需要对照原文件核对。
                warnings.append(
                    f"本次引用中有 {ocr_used} 条正文来自 OCR 识别（扫描页），"
                    "文字可能有错字或漏行，引用前请对照原文件核对"
                )
            if not _has_any_citation(answer_text):
                warnings.append("模型未在回答中标注来源编号，请结合下方引用列表核对")
                # 未标注引用时仍然展示来源，但要说明是"可能相关"而非"已引用"

        return RagAnswer(
            question=question,
            answer=answer_text,
            citations=citations,
            found=True,
            refused=refused,
            response_state=response_state,
            candidate_sources=_to_citations(kept) if refused else [],
            retrieval=retrieval,
            model=result.model or config.model_id,
            usage_call_id=getattr(result,'usage_call_id',None),
            latency_ms=result.latency_ms,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            warnings=warnings,
        )


# ---------------------------------------------------------------- 引用处理
# _CITE_RE / _normalize_citation_marks / _has_any_citation / used_citation_indexes
# 已逐字抽到 luojia.citation_utils（Phase 4.3.2-D），本模块顶部 import 即 re-export，
# 旧导入路径与行为不变。


# ---------------------------------------------------------------- 历史持久化
def build_history(messages: list[dict]) -> list[dict]:
    """把界面里的消息列表转成 LLM 可用的历史（只保留纯文本问答）。

    历史里的 ``[S1]`` 是**上一轮**的编号，和本轮上下文毫无关系。留着会
    误导模型，让它以为可以引用不存在的片段，所以统一抹掉。
    """
    out: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        content = _CITE_RE.sub("", (msg.get("content") or ""))
        # 抹掉编号后常留下 " ，" 这种空格，顺手收拾一下
        content = re.sub(r"\s+([，。；：、！？）])", r"\1", content).strip()
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content})
    return out
