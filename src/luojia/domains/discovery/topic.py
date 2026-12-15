"""主题驱动的知识发现：不要求用户先挑文件。

现有链路（``pair_analysis`` / ``relation_candidates``）要求用户**先选两份资料**，
再让 AI 找它们之间的关系。任务书 G3 要的是反过来：用户说一个主题，
系统自己把相关资料找出来、配对、给出候选，并且每条候选都能回溯到
「资料 / 页 / 段落」。

三条硬约束：

1. **候选必须可回溯**。每一条证据都带 ``document_id + page_no + chunk_uid + quote``，
   且 ``quote`` 必须是该片段原文的**连续子串**（``Evidence.traceable`` 会核）。
   模型编的句子不可能通过这一关——它根本没机会进来，这里的候选不来自生成。
2. **不依赖模型也能跑**。配对与关系判定用的是关键词重叠这类确定性规则。
   有模型时可以再让 AI 复核，但「能不能发现」不该取决于模型是否可用。
3. **不写库**。这一层只产出候选；落库仍然走 ``KnowledgeRelations.save``，
   由用户逐条确认。发现过程本身是只读的。

检索通过参数注入（``searcher.search_in_scope``），不在这里 import ``retrieval``：
一是能让测试注入假检索器，二是避免把 chromadb 拖进 ``luojia.agent`` 的 import 图。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol, Sequence

from luojia.domains.discovery.layout import Edge, Node, layout_graph

#: 每份资料最多贡献几条证据
MAX_EVIDENCE_PER_DOC = 3
#: 摘录最长多少字（给用户看的，不是给出模型的）
QUOTE_CHARS = 220
#: 展示与配图时最多取多少条术语
TERM_LIMIT = 30
#: 字符二元组 Jaccard 到这个值判「相关主题」，低于它判「内容互补」。
#: 阈值来自实测分布：同主题资料 0.27~0.43，不同主题 0.05，
#: 0.15 落在两者中间，两边都有 >=0.12 的余量（不压在边缘）。
#: 它只决定**标签**，真正的关系仍由用户在界面上确认。
RELATED_SIMILARITY = 0.15

#: 关系类型。与 ``pair_analysis.RELATIONSHIPS`` 的键保持一致，
#: 但这里只用到三种——「前置知识」需要判断难度序列，靠关键词重叠判不出来，
#: 硬猜会给出错的因果，所以不产出。
RELATION_LABEL = {
    "related": "相关主题",
    "complement": "内容互补",
    "difference": "待核实差异",
}

#: 中文停用词（只收高频虚词；收多了会把真正的术语也滤掉）
_STOP_ZH = frozenset(
    """的 了 和 与 及 或 是 在 有 不 也 就 都 而 被 把 让 给 对 从 到 为 以 于 中 上 下
    这 那 其 之 者 所 可 能 会 要 应 该 一 二 三 四 五 六 七 八 九 十 我 你 他 它 们
    什么 怎么 如何 为什么 可以 需要 进行 通过 使用 一个 一种 我们 他们 以及 因此 所以
    但是 如果 因为 虽然 并且 或者 没有 已经 还是 只是 这样 那样 这些 那些 其中""".split()
)
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{2,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


class Searcher(Protocol):
    """只需要一个检索入口，签名与 ``Retriever.search_in_scope`` 一致。"""

    def search_in_scope(self, query: str, *, scope: Any, top_k: int = ...) -> Any: ...


@dataclass(frozen=True, slots=True)
class Evidence:
    """一条可回溯的证据：哪份资料的哪一页的哪一段。"""

    document_id: int
    filename: str
    page_no: int | None
    chunk_uid: str
    locator: str
    quote: str
    score: float
    content: str = field(compare=False, default="")
    course_id: int = 0

    @property
    def traceable(self) -> bool:
        """摘录是不是这段原文的连续子串。"""
        return bool(self.quote) and self.quote in (self.content or "")

    def ref(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "filename": self.filename,
            "page_no": self.page_no,
            "chunk_uid": self.chunk_uid,
            "locator": self.locator or (f"第 {self.page_no} 页" if self.page_no else ""),
            "quote": self.quote,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.ref(), "score": round(float(self.score), 4), "traceable": self.traceable}


@dataclass(frozen=True, slots=True)
class TopicCandidate:
    left: Evidence
    right: Evidence
    relationship: str
    shared: tuple[str, ...] = ()
    reason: str = ""
    similarity: float = 0.0

    @property
    def key(self) -> str:
        ids = sorted([self.left.document_id, self.right.document_id])
        return f"{ids[0]}-{ids[1]}-{self.relationship}"

    @property
    def traceable(self) -> bool:
        return self.left.traceable and self.right.traceable

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "relationship": self.relationship,
            "label": RELATION_LABEL.get(self.relationship, self.relationship),
            "shared": list(self.shared),
            "reason": self.reason,
            "similarity": self.similarity,
            "traceable": self.traceable,
            "left": self.left.to_dict(),
            "right": self.right.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class TopicDiscovery:
    topic: str
    documents: tuple[dict[str, Any], ...] = ()
    candidates: tuple[TopicCandidate, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def all_traceable(self) -> bool:
        return all(c.traceable for c in self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "documents": list(self.documents),
            "candidates": [c.to_dict() for c in self.candidates],
            "warnings": list(self.warnings),
            "all_traceable": self.all_traceable,
        }


# ------------------------------------------------------------------ 主题发现


def discover_topic(
    searcher: Searcher,
    topic: str,
    *,
    scope: Any,
    top_k: int = 40,
    max_documents: int = 6,
    max_pairs: int = 8,
) -> TopicDiscovery:
    """按主题找资料 → 配成候选 → 每条带可回溯证据。

    只读：不改数据库、不改索引、不调用模型。
    """
    text = (topic or "").strip()
    if not text:
        raise ValueError("主题不能为空。")
    result = searcher.search_in_scope(text, scope=scope, top_k=top_k)
    chunks = list(getattr(result, "chunks", []) or [])
    if not chunks:
        return TopicDiscovery(topic=text, warnings=("这个主题在当前范围内没有检索到资料。",))

    by_doc: dict[int, list[Any]] = {}
    for chunk in chunks:
        by_doc.setdefault(int(chunk.document_id), []).append(chunk)

    ranked = sorted(
        by_doc.items(),
        key=lambda item: max(float(c.score) for c in item[1]),
        reverse=True,
    )[:max_documents]

    documents: list[dict[str, Any]] = []
    evidence: dict[int, list[Evidence]] = {}
    for document_id, group in ranked:
        group.sort(key=lambda c: float(c.score), reverse=True)
        items = [_evidence_of(c) for c in group[:MAX_EVIDENCE_PER_DOC]]
        items = [e for e in items if e.traceable]
        if not items:
            continue
        evidence[document_id] = items
        documents.append(
            {
                "document_id": document_id,
                "filename": items[0].filename,
                "course_id": items[0].course_id,
                "best_score": round(float(items[0].score), 4),
                "chunk_count": len(group),
                "pages": sorted({e.page_no for e in items if e.page_no}),
            }
        )

    if len(evidence) < 2:
        return TopicDiscovery(
            topic=text,
            documents=tuple(documents),
            warnings=("这个主题只命中了 1 份资料，至少需要 2 份才能建立联系。",),
        )

    ids = list(evidence)
    candidates: list[TopicCandidate] = []
    for i, left_id in enumerate(ids):
        for right_id in ids[i + 1:]:
            candidate = _pair(evidence[left_id][0], evidence[right_id][0])
            if candidate is not None:
                candidates.append(candidate)

    candidates.sort(key=lambda c: (c.shared.__len__(), c.left.score + c.right.score), reverse=True)
    return TopicDiscovery(
        topic=text,
        documents=tuple(documents),
        candidates=tuple(candidates[:max_pairs]),
    )


def _evidence_of(chunk: Any) -> Evidence:
    content = str(getattr(chunk, "content", "") or "")
    return Evidence(
        document_id=int(getattr(chunk, "document_id", 0) or 0),
        filename=str(getattr(chunk, "filename", "") or ""),
        page_no=getattr(chunk, "page_no", None),
        chunk_uid=str(getattr(chunk, "chunk_uid", "") or ""),
        locator=str(getattr(chunk, "locator", "") or ""),
        quote=_quote(content),
        score=float(getattr(chunk, "score", 0.0) or 0.0),
        content=content,
        course_id=int(getattr(chunk, "course_id", 0) or 0),
    )


def _quote(content: str) -> str:
    """从片段里截一段完整可读的摘录。

    必须在原文里**连续**，所以只做「从头截到句末或上限」，
    不做任何拼接、改写、去重——那是生成，不是摘录。
    """
    text = " ".join(str(content).split())
    if not text:
        return ""
    if len(text) <= QUOTE_CHARS:
        return text
    window = text[:QUOTE_CHARS]
    cut = max(window.rfind("。"), window.rfind("；"), window.rfind("！"), window.rfind("？"))
    if cut < QUOTE_CHARS // 3:
        cut = QUOTE_CHARS - 1
    return window[: cut + 1].strip()


def _pair(left: Evidence, right: Evidence) -> TopicCandidate | None:
    """判定两份资料有没有关系。

    判据用**字符二元组 Jaccard**，不是术语重叠：术语集合受切词噪声影响很大
    （长片段、跨词边界碎片），实测两份明显同主题的资料在术语上只重合 1 条，
    和「只共享一个泛词」的资料分不开；二元组则稳定得多——
    实测同主题 0.27~0.43、不同主题 0.05，阈值 0.15 两边都有大余量。

    ``shared`` 仍然用术语，因为它是给人看的（图上要写出「共有术语：…」）。
    """
    left_bg, right_bg = _bigrams(left.content), _bigrams(right.content)
    if not left_bg or not right_bg:
        return None
    similarity = len(left_bg & right_bg) / len(left_bg | right_bg)
    if similarity <= 0:
        return None

    left_terms = {t for t, _ in _ranked_terms(left.content, limit=TERM_LIMIT)}
    right_terms = {t for t, _ in _ranked_terms(right.content, limit=TERM_LIMIT)}
    shared = tuple(sorted(left_terms & right_terms))[:8] or tuple(sorted(left_bg & right_bg))[:8]
    relationship = "related" if similarity >= RELATED_SIMILARITY else "complement"
    reason = (
        f"两份资料共有的术语：{'、'.join(shared[:5]) or '（以字面相似度判定）'}。"
        + ("主题高度重叠。" if relationship == "related" else "各有侧重，可能互补。")
    )
    return TopicCandidate(
        left=left,
        right=right,
        relationship=relationship,
        shared=shared,
        reason=reason,
        similarity=round(similarity, 4),
    )


def _bigrams(text: str) -> set[str]:
    """去空白后的字符二元组集合。中文近似重复比较的经典表示。"""
    flat = "".join(str(text or "").split())
    return {flat[i : i + 2] for i in range(len(flat) - 1)}


# ------------------------------------------------------------------ 关键词


def keywords(text: str, *, limit: int = 40) -> set[str]:
    """确定性术语集合：中文取 2~4 字 n-gram，英文取长度 ≥3 的词。

    为什么要做到 4-gram 而不是只取二元组：「动态规划」这类术语被切成
    「动态」「态规」「规划」之后，两份都讲动态规划的资料在二元组上也只共享
    一部分，重叠率会被稀释，最后所有配对都判成「互补」——这是假信号。
    取更长的 n-gram 并按「词频 × 长度」排序，术语才能整块对上。
    """
    return {term for term, _ in _ranked_terms(text, limit=limit)}


def _ranked_terms(text: str, *, limit: int = 40) -> list[tuple[str, int]]:
    """按「词频 × 长度」排好的术语，并去掉被更长术语包含的碎片。"""
    counts = _gram_counts(text)
    # 先按词频、同频再按长度。
    # 为什么不是「词频 × 长度」：那样「最优子结构最优」这种跨词边界的 6 字碎片
    # （5 次 × 6）会压过真正的术语「最优子结构」（6 次 × 5），抽出来全是垃圾。
    # 词频优先时，真术语因为出现次数更多而胜出；同频才比长度。
    ranked = sorted(counts.items(), key=lambda kv: (kv[1], len(kv[0])), reverse=True)
    kept: list[tuple[str, int]] = []
    for term, count in ranked:
        if _too_similar(term, kept):
            continue
        kept.append((term, count))
        if len(kept) >= limit:
            break
    return kept


def _too_similar(term: str, kept: Sequence[tuple[str, int]]) -> bool:
    """是不是已经被某个已保留的术语覆盖了。

    只判「包含」不够：滑动窗口会产出「态转移方」和「转移方程」这种
    错开一格的碎片，两者互不包含却几乎是同一个词。所以加一条
    「最长公共子串 ≈ 较短那一方的长度」的判据——注意基准是**较短的那一方**：
    拿较长的一方当分母，6 字碎片对上 5 字真术语（公共 4 字）就漏过去了。
    """
    for other, _ in kept:
        if term in other or other in term:
            return True
        shorter = min(len(term), len(other))
        if shorter >= 3 and _lcs(term, other) >= shorter - 1:
            return True
    return False


def _lcs(a: str, b: str) -> int:
    """最长公共子串长度（不是子序列）。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def _gram_counts(text: str) -> dict[str, int]:
    raw = str(text or "")
    counts: dict[str, int] = {}
    for word in _ASCII_WORD.findall(raw):
        low = word.lower()
        if low not in _STOP_ZH:
            counts[low] = counts.get(low, 0) + 1
    for run in _CJK_RUN.findall(raw):
        size = len(run)
        # 2~6 字都要抽：「动态规划」4 字、「最优子结构」5 字、「状态转移方程」6 字。
        # 只取到 4 字的话，这类真术语永远出不来，只剩一堆错位碎片。
        for n in (6, 5, 4, 3, 2):
            for i in range(size - n + 1):
                gram = run[i : i + n]
                if gram in _STOP_ZH:
                    continue
                if n == 2 and (gram[0] in _STOP_ZH or gram[1] in _STOP_ZH):
                    continue
                counts[gram] = counts.get(gram, 0) + 1
    return counts


# --------------------------------------------------------------- 多资料综合


@dataclass(frozen=True, slots=True)
class Theme:
    """多资料综合里的一个主题簇。"""

    title: str
    sources: tuple[dict[str, Any], ...] = ()

    @property
    def document_count(self) -> int:
        return len({s["document_id"] for s in self.sources})

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "document_count": self.document_count,
            "sources": [dict(s) for s in self.sources],
        }


def synthesize(discovery: TopicDiscovery, *, max_themes: int = 5) -> list[Theme]:
    """把多份资料综合成几个主题簇。

    聚类单元直接用 ``_pair`` 算出来的 ``shared``（两份资料都出现的术语，
    退化时是共同二元组）——它**天然跨资料**，不会像「各自出现的关键词」
    那样凑出只在一边存在的伪主题。

    这是**抽取式**综合：每组只列「哪几份资料的哪几页出现了这个单元」，
    不生成任何原文里没有的结论。要生成结论必须走模型并带引用——
    那是 Research 域的事，不在这里做。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for candidate in discovery.candidates:
        for unit in candidate.shared:
            refs = buckets.setdefault(unit, [])
            refs.extend([candidate.left.ref(), candidate.right.ref()])

    ranked = sorted(
        buckets.items(),
        key=lambda item: (len({r["document_id"] for r in item[1]}), len(item[0]), len(item[1])),
        reverse=True,
    )
    themes: list[Theme] = []
    for unit, refs in ranked:
        if len(themes) >= max_themes:
            break
        seen: set[tuple[int, str]] = set()
        uniq: list[dict[str, Any]] = []
        for ref in refs:
            mark = (int(ref["document_id"]), str(ref.get("chunk_uid") or ref.get("locator") or ""))
            if mark in seen:
                continue
            seen.add(mark)
            uniq.append(ref)
        if len({r["document_id"] for r in uniq}) < 2:
            continue
        themes.append(Theme(title=unit, sources=tuple(uniq[:8])))
    return themes


# ------------------------------------------------------------------ 图谱切片


def graph_slice(
    discovery: TopicDiscovery,
    *,
    topic: str | None = None,
    max_sources: int = 40,
) -> dict[str, Any]:
    """把主题发现的结果排成一张图（节点 + 边 + 布局）。

    层级：主题 → 关系 → 概念 → 资料。``ref`` 挂在资料节点上，
    前端点资料节点即可回到原文，满足「每条关系可回溯」。
    """
    title = (topic or discovery.topic).strip()
    nodes: list[Node] = [Node(node_id="topic", label=title, kind="topic", level=0)]
    edges: list[Edge] = []
    used_sources: set[tuple[int, str]] = set()

    for candidate in discovery.candidates:
        rel_id = f"rel:{candidate.key}"
        label = RELATION_LABEL.get(candidate.relationship, candidate.relationship)
        nodes.append(
            Node(
                node_id=rel_id,
                label=f"{label} · {'、'.join(candidate.shared[:3]) or candidate.left.filename}",
                kind="relation",
                level=1,
                ref={"relationship": candidate.relationship, "key": candidate.key},
            )
        )
        edges.append(Edge(parent="topic", child=rel_id))
        for index, side in enumerate((candidate.left, candidate.right)):
            concept_id = f"concept:{candidate.key}:{index}"
            nodes.append(
                Node(
                    node_id=concept_id,
                    label=_concept_label(side),
                    kind="concept",
                    level=2,
                    ref=side.ref(),
                )
            )
            edges.append(Edge(parent=rel_id, child=concept_id))
            mark = (side.document_id, side.chunk_uid)
            source_id = f"source:{side.document_id}:{side.chunk_uid}"
            if mark not in used_sources and len(used_sources) < max_sources:
                used_sources.add(mark)
                nodes.append(
                    Node(
                        node_id=source_id,
                        label=_source_label(side),
                        kind="source",
                        level=3,
                        ref=side.ref(),
                    )
                )
            if any(n.node_id == source_id for n in nodes):
                edges.append(Edge(parent=concept_id, child=source_id))

    layout = layout_graph(nodes, edges)
    return {
        "topic": title,
        "layout": layout.to_dict(),
        "node_count": len(layout.nodes),
        "overlaps": layout.overlaps(),
        "truncated": layout.truncated(),
        "source_count": len(used_sources),
    }


def _concept_label(side: Evidence) -> str:
    """概念节点的标题取摘录的第一句。

    **不截断加省略号**：折行由 ``layout.wrap`` 按像素宽度做，
    截断会把原文丢掉一半。宁可盒子高一点，也不要在图上说谎。
    """
    head = side.quote.split("。")[0].strip()
    return head or side.filename


def graph_from_relations(
    relations: Sequence[dict[str, Any]],
    *,
    topic: str = "",
    max_sources: int = 60,
) -> dict[str, Any]:
    """把**已解码**的联系 payload 排成图。

    单独抽出来是为了可测：``KnowledgeRelations.decode_snapshot`` 要求整条哈希链
    与原文一致，构造一份真实记录要落文件、算摘要——用那种夹具测布局，
    测的其实是夹具。这里只吃普通 dict，节点映射可以直接钉。
    """
    nodes: list[Node] = [Node(node_id="topic", label=topic or "知识图谱", kind="topic", level=0)]
    edges: list[Edge] = []
    used: set[int] = set()
    covered: list[dict[str, Any]] = []

    for index, payload in enumerate(relations):
        relation_id = str(payload.get("relation_id") or f"r{index}")
        sides = list(payload.get("sides") or [])
        if len(sides) != 2:
            continue
        rel_id = f"rel:{relation_id}"
        nodes.append(
            Node(
                node_id=rel_id,
                label=str(payload.get("title") or RELATION_LABEL["related"]),
                kind="relation",
                level=1,
                ref={
                    "relation_id": relation_id,
                    "revision_id": payload.get("revision_id"),
                    "relationship": payload.get("relation_type"),
                },
            )
        )
        edges.append(Edge(parent="topic", child=rel_id))
        for order, side in enumerate(sides):
            concept_id = f"concept:{relation_id}:{order}"
            nodes.append(
                Node(
                    node_id=concept_id,
                    label=_payload_concept(side),
                    kind="concept",
                    level=2,
                    ref=_payload_ref(side),
                )
            )
            edges.append(Edge(parent=rel_id, child=concept_id))
            document_id = int(side["document"]["id"])
            block_id = str((side.get("block") or {}).get("source_block_id") or order)
            source_id = f"source:{document_id}:{block_id}"
            if document_id not in used and len(used) < max_sources:
                used.add(document_id)
                nodes.append(
                    Node(
                        node_id=source_id,
                        label=_payload_source(side),
                        kind="source",
                        level=3,
                        ref=_payload_ref(side),
                    )
                )
            if any(n.node_id == source_id for n in nodes):
                edges.append(Edge(parent=concept_id, child=source_id))
        covered.append(
            {
                "relation_id": relation_id,
                "title": str(payload.get("title") or ""),
                "documents": [
                    {
                        "document_id": int(side["document"]["id"]),
                        "filename": str(side["document"].get("filename") or ""),
                    }
                    for side in sides
                ],
            }
        )

    layout = layout_graph(nodes, edges)
    return {
        "topic": topic,
        "relations": covered,
        "layout": layout.to_dict(),
        "node_count": len(layout.nodes),
        "overlaps": layout.overlaps(),
        "truncated": layout.truncated(),
        "source_count": len(used),
    }


def _payload_ref(side: dict[str, Any]) -> dict[str, Any]:
    document = side.get("document") or {}
    return {
        "document_id": int(document.get("id") or 0),
        "filename": str(document.get("filename") or ""),
        "page_no": _payload_page(side),
        "locator": _payload_locator(side),
        "quote": str(side.get("quote") or ""),
    }


def _payload_page(side: dict[str, Any]) -> int | None:
    span = side.get("span") or {}
    page = span.get("page_no")
    return int(page) if isinstance(page, int) and page > 0 else None


def _payload_locator(side: dict[str, Any]) -> str:
    locator = str((side.get("block") or {}).get("locator") or "").strip()
    if locator:
        return locator
    page = _payload_page(side)
    return f"第 {page} 页" if page else ""


def _payload_concept(side: dict[str, Any]) -> str:
    concept = str(side.get("concept") or "").strip()
    if concept:
        return concept
    head = str(side.get("quote") or "").split("。")[0].strip()
    return head or str((side.get("document") or {}).get("filename") or "")


def _payload_source(side: dict[str, Any]) -> str:
    name = str((side.get("document") or {}).get("filename") or "资料")
    where = _payload_locator(side)
    return f"{name} · {where}" if where else name


def _source_label(side: Evidence) -> str:
    where = side.locator or (f"第 {side.page_no} 页" if side.page_no else "未标注位置")
    return f"{side.filename} · {where}"


__all__ = [
    "Evidence",
    "RELATION_LABEL",
    "Searcher",
    "Theme",
    "TopicCandidate",
    "TopicDiscovery",
    "discover_topic",
    "graph_from_relations",
    "graph_slice",
    "keywords",
    "synthesize",
]
