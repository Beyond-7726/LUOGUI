"""全库检索：把一句话变成「跨所有课程」的候选片段。

为什么要单独一层
----------------
`VectorStore` 是按课程维度封装的（一门课一个 collection）。RAG 需要的是
"在用户全部资料里找"，所以必须：

1. 拿到所有有索引的课程 ID；
2. 对每门课分别编码查询、分别检索；
3. 把多门课的结果**放在同一把尺子上**比较。

第 3 步是关键。所有课程用的是同一个 Embedding 模型（切换模型会被维度校验
拦下），余弦相似度天然可比，因此可以直接合并排序——不需要归一化，
也不需要 RRF 之类的多路融合。

分数语义
--------
`SearchHit.score` 是余弦相似度（0~1，越大越相关）。用本项目的 12 个真实片段
实测（`tests/rag_threshold_probe.py`，20 个问题）得到的区间：

* **0.65 以上**：高度相关，通常是同一知识点（资料内问题大多落在这里）；
* **0.50~0.65**：主题相关，能作为补充材料；
* **0.50 以下**：多半不相关。资料外问题（天气、菜谱、股票）top1 最高只到 0.46。

所以 `RAG_MIN_SCORE` 默认取 **0.50**：实测 10 个资料外问题全部挡在门外，
10 个资料内问题留下 9 个。低于它的结果不进入上下文，避免模型拿着无关片段硬编。
阈值在界面上可调——宁可让用户自己调松，也不要默认放过无关内容。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from luojia import lexical
from luojia.config import (
    RAG_ANCHOR_BAND_HIGH,
    RAG_ANCHOR_BAND_LOW,
    RAG_ANCHOR_ENABLED,
    RAG_ANCHOR_MIN_COVERAGE,
    RAG_ANCHOR_NGRAM,
    RAG_HYBRID_POOL_FACTOR,
    RAG_MIN_SCORE,
    RAG_RRF_K,
    RAG_TOP_K,
)
from luojia.db import Database, get_db
from luojia.embeddings import EmbeddingError, embed_texts
from luojia.vector_store import SearchHit, VectorStore, VectorStoreError, get_vector_store


class RetrievalError(RuntimeError):
    """检索链路不可用（模型未配置、向量库读不到等）。"""


# ---------------------------------------------------------------- 课程范围
SCOPE_ALL = "all"          # 全部课程（用户明确选的全库）
SCOPE_SUBSET = "subset"    # 指定课程，且至少有一门仍然可用
SCOPE_INVALID = "invalid"  # 指定课程，但一门都不可用 → 必须停止检索


@dataclass(slots=True)
class CourseScope:
    """一次检索的课程范围，**三态互斥**。

    为什么要单独建个类型
    --------------------
    之前用 ``course_ids: list[int] | None`` 表示范围，``[]`` 和 ``None`` 都当"全库"。
    这留下了一个危险的坑：历史会话限定了某门课，那门课后来被删掉，
    过滤后剩下的空列表会被**当成全库**——用户的授权范围被静默放大了。

    现在把三种情况在类型上说清楚，任何把 INVALID 当 ALL 的写法都不再可能：

    * ``ALL``     —— 用户选「全部课程」，``course_ids`` 是所有已建索引课程；
    * ``SUBSET``  —— 指定了课程，``course_ids`` 是其中仍可用的；
    * ``INVALID`` —— 指定了课程但全部失效，``course_ids`` 恒为空，**不得检索**。

    界面上要区分「我用全部课程」和「我选的课没了」——前者照常检索，
    后者必须停下来让用户重新选，绝不能悄悄扩大到全库。
    """

    mode: str
    requested: list[int] = field(default_factory=list)   # 用户（或历史会话）原本要的
    course_ids: list[int] = field(default_factory=list)  # 实际可检索的
    invalid: list[int] = field(default_factory=list)     # 已失效的
    document_ids: list[int] | None = None  # None=legacy course scope; []=explicit empty

    # -------------------------------------------------- 判定
    @property
    def is_all(self) -> bool:
        return self.mode == SCOPE_ALL

    @property
    def is_invalid(self) -> bool:
        return self.mode == SCOPE_INVALID

    @property
    def is_subset(self) -> bool:
        return self.mode == SCOPE_SUBSET

    @property
    def searchable(self) -> bool:
        """是否应该真的去检索。INVALID 一律不检索。"""
        return self.mode in (SCOPE_ALL, SCOPE_SUBSET) and bool(self.course_ids) and self.document_ids != []

    @property
    def has_invalid(self) -> bool:
        return bool(self.invalid)

    # -------------------------------------------------- 描述
    @property
    def label(self) -> str:
        """给用户看的一句话说明。"""
        if self.is_all:
            return f"全部课程（{len(self.course_ids)} 门）"
        if self.is_invalid:
            return f"指定的 {len(self.requested)} 门课程都不可用"
        if self.invalid:
            return (
                f"指定 {len(self.requested)} 门中 {len(self.course_ids)} 门可用"
                f"（{len(self.invalid)} 门已失效）"
            )
        return f"指定 {len(self.course_ids)} 门课程"

    @property
    def message(self) -> str:
        """失效时的提示语；范围正常时为空串。"""
        if self.is_invalid:
            return (
                f"这个对话指定的 {len(self.requested)} 门课程都已不存在或尚未建立索引"
                f"（ID {', '.join(str(i) for i in self.requested)}），"
                "已停止检索。请重新选择课程，或改为「全部课程」。"
            )
        if self.invalid:
            return (
                f"指定的 {len(self.invalid)} 门课程已不存在或尚未建立索引"
                f"（ID {', '.join(str(i) for i in self.invalid)}），"
                f"已按剩余 {len(self.course_ids)} 门课程检索"
            )
        return ""

    def to_dict(self) -> dict:
        result = {
            "mode": self.mode,
            "requested": list(self.requested),
            "course_ids": list(self.course_ids),
            "invalid": list(self.invalid),
        }
        if self.document_ids is not None:result['document_ids']=list(self.document_ids)
        return result

    @classmethod
    def from_dict(cls, data: dict | None) -> "CourseScope":
        data = data or {}
        return cls(
            mode=str(data.get("mode") or SCOPE_ALL),
            requested=[int(x) for x in (data.get("requested") or [])],
            course_ids=[int(x) for x in (data.get("course_ids") or [])],
            invalid=[int(x) for x in (data.get("invalid") or [])],
            document_ids=[int(x) for x in data['document_ids']] if data.get('document_ids') is not None else None,
        )


@dataclass(slots=True)
class RetrievedChunk:
    """一条带出处信息的候选片段。"""

    chunk_uid: str
    course_id: int
    course_name: str
    document_id: int
    filename: str
    content: str
    score: float
    page_no: int | None = None
    section: str = ""
    locator: str = ""
    #: 片段在文档内的序号（G2.3：用来把逐片段体检结论对回命中）
    chunk_index: int | None = None
    #: 正文来源：``native`` / ``ocr``；查不到资料时为 ``""``（不臆测）
    source: str = ""
    #: 给用户看的来源名，如「原生文本」「OCR 识别」「OCR 识别（质量偏低）」
    source_label: str = ""

    @property
    def from_ocr(self) -> bool:
        return self.source == "ocr"

    @property
    def citation_label(self) -> str:
        """给用户看的简短出处，如「数据结构 · 讲义.pdf · 第 4 页」。"""
        bits = [self.course_name or f"课程 {self.course_id}", self.filename]
        if self.locator:
            bits.append(self.locator)
        elif self.page_no and self.page_no > 0:
            bits.append(f"第 {self.page_no} 页")
        return " · ".join(bits)


@dataclass(slots=True)
class RetrievalResult:
    """一次检索的完整结果。"""

    query: str
    chunks: list[RetrievedChunk]
    courses_searched: int
    total_candidates: int          # 过滤前的候选数量
    min_score: float
    embedding_model: str
    warnings: list[str]
    # 过滤前的最高分。chunks 为空时 top_score 是 0，
    # 但用户需要知道"最相关的一条到底多少分"，否则界面上会出现
    # "最高相似度 0.000"这种误导性信息。
    best_score: float = 0.0
    # 实际参与检索的课程 ID（历史会话要还原当时的范围）
    course_ids: list[int] = field(default_factory=list)
    # 本次的范围语义。历史记录里要能分辨"当时就是全库"和"当时指定的课没了"
    scope: CourseScope | None = None
    # 从数据库还原时用：chunks 里的原文不重复存，只记条数
    stored_used_chunks: int = 0
    # 本次是否走了混合检索（BM25 参与重排），以及词法侧命中了多少条
    hybrid: bool = False
    lexical_candidates: int = 0
    # 按课程统计：{课程名: {raw, passed, best, used}}
    # 面板要回答"为什么没检索到"：这门课到底给了多少候选、几条过阈值、
    # 最终用了几条。只有总数（total_candidates）看不出是哪门课拖后腿。
    course_stats: dict[str, dict] = field(default_factory=dict)
    # Phase 4.2.3：灰区锚定校验的逐条判定（只含落在灰区的候选）
    anchor_decisions: list["AnchorDecision"] = field(default_factory=list)
    # 被锚定校验挡掉的条数，面板上要能解释"候选够但没进上下文"
    anchor_blocked: int = 0
    # 灰区锚定是否启用（历史回放时保留当时的真实行为）
    anchor_enabled: bool = False
    # Phase 5.2 G2.3：本次进入上下文的片段里有几条正文来自 OCR 识别。
    # 界面据此提示「识别文本可能有错字，引用请对照原文件」。
    ocr_chunks: int = 0

    @property
    def scope_invalid(self) -> bool:
        """本次是因为"指定课程全部失效"而没检索。"""
        return bool(self.scope and self.scope.is_invalid)

    @property
    def has_relevant(self) -> bool:
        return bool(self.chunks)

    @property
    def top_score(self) -> float:
        return self.chunks[0].score if self.chunks else 0.0

    @property
    def ceiling(self) -> float:
        """本次检索实际见过的最高相似度（不论是否过阈值）。"""
        return self.top_score or self.best_score

    @property
    def used_chunks(self) -> int:
        """进入上下文的片段数。

        从数据库还原时 ``chunks`` 是空的（原文存在 citations 里），
        此时读回填的 ``stored_used_chunks``。
        """
        return len(self.chunks) if self.chunks else self.stored_used_chunks


# ---------------------------------------------------------------- 配置读取
def resolve_embedding(db: Database | None = None) -> tuple[str, str, str, str]:
    """返回 ``(engine, model_id, base_url, api_key)``；未配置则报错。"""
    from luojia.model_configs import EmbeddingConfigRepository

    config = EmbeddingConfigRepository(db or get_db()).get_active()
    if config is None:
        raise RetrievalError(
            "尚未配置 Embedding 模型，请先到「模型管理 → Embedding」选择一个模型"
        )
    return config.engine, config.model_id, config.base_url, config.api_key()


def scope_warning(invalid: list[int]) -> str:
    """失效课程 ID 的统一提示语。

    保留这个函数是因为外面的测试桩和界面都在用；语义与
    ``CourseScope.message`` 的"部分失效"分支一致。
    """
    ids = ", ".join(str(i) for i in invalid)
    return (
        f"指定的 {len(invalid)} 门课程已不存在或尚未建立索引（ID {ids}），已跳过"
    )


# ---------------------------------------------------------------- 灰区锚定
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
# 英文/数字术语：PyTorch、LRU、FIFO、CPU 这些在课程资料里是硬锚点，
# 只算汉字会漏掉它们——实测 t-04「最近最少使用算法」的锚定覆盖率因此变成 0。
_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_+#.\-]{1,}")

# 这些字组成的 n-gram 不承载"讲什么"的信息，参与覆盖率只会稀释信号。
# 只去虚词与疑问词，不去实词——去掉"信息""线性"这类词会让锚定失效。
_ANCHOR_STOP = set(
    "的了是和与在有为对从到把被让以及或但而就都也很更最可以这个那个哪些"
    "怎么怎样如何什么为什么吗呢吧啊请问想需要要会不会能能否"
)

# 英文里没有检索意义的高频词，留着会让"什么版本的 PyTorch"和
# "装到另一个 Python 环境"因为共享 python 而假命中。
_LATIN_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "you", "your",
    "are", "was", "were", "will", "can", "not", "but", "all", "any",
    "how", "what", "why", "when", "where", "which", "who", "use", "using",
    "python",  # 几乎每份理工资料都有，本身不指向任何具体知识点
}


def anchor_terms(text: str, n: int = RAG_ANCHOR_NGRAM) -> set[str]:
    """把一句话拆成用于字面锚定的词条。

    汉字取 n-gram，英文/数字取整词（小写化）。两者混在一起算覆盖率：
    问题里出现 ``PyTorch`` 时，只有当片段里也真有这个词才算锚定成功。
    """
    out: set[str] = set()
    for run in _CJK_RUN.findall(text or ""):
        for i in range(len(run) - n + 1):
            gram = run[i : i + n]
            if any(ch in _ANCHOR_STOP for ch in gram):
                continue
            out.add(gram)
    for word in _LATIN_TOKEN.findall(text or ""):
        low = word.lower()
        if low in _LATIN_STOP:
            continue
        out.add(low)
    return out


def document_frequencies(contents: list[str], n: int = RAG_ANCHOR_NGRAM) -> dict[str, int]:
    """统计每个锚定词在多少片段里出现过（文档频率）。

    不做外部语料训练，只用用户自己的资料统计——这样 IDF 天然贴合这个
    知识库：在毛概里"革命"很常见、在代码资料里很罕见，权重自动不同。
    """
    df: dict[str, int] = {}
    for text in contents:
        for term in anchor_terms(text, n):
            df[term] = df.get(term, 0) + 1
    return df


def _idf(term: str, df: dict[str, int], total: int) -> float:
    """带下界的 IDF：语料里没见过的词给最高权重。

    加 1 是为了不让"未出现词"的权重无限大——它可能是个错别字，
    也可能是个只在问题里出现的真术语，给个上界更稳。
    """
    seen = df.get(term, 0)
    return math.log((total + 1) / (seen + 1)) + 1.0


def anchor_coverage(
    question: str,
    content: str,
    n: int = RAG_ANCHOR_NGRAM,
    df: dict[str, int] | None = None,
    total: int = 0,
) -> float:
    """问题的锚定词有多大比例出现在这段内容里（0~1）。

    给了 ``df`` 就按 IDF 加权：稀有词命中比高频词命中更能说明相关。
    不加权时"记得""发生"这种词会把资料外问题的覆盖率虚抬到 0.17~0.27，
    使它们和真答案混在一起（4.2.3 首版踩过这个坑）。

    问题本身没有可用锚定词时返回 1.0（**不拦截**）：说明这句话全是虚词或
    纯符号，无法据此判断相关性，就不该凭这一点拒绝。
    """
    wanted = anchor_terms(question, n)
    if not wanted:
        return 1.0
    got = wanted & anchor_terms(content, n)
    if df is None or total <= 0:
        return len(got) / len(wanted)
    weight = sum(_idf(t, df, total) for t in wanted)
    if weight <= 0:
        return 1.0
    return sum(_idf(t, df, total) for t in got) / weight


@dataclass(slots=True)
class AnchorDecision:
    """某条候选是否通过锚定校验的判定结果。"""

    chunk_uid: str
    score: float
    coverage: float
    passed: bool
    in_band: bool          # 是否落在灰区（只有灰区才会被校验）


def apply_anchor_gate(
    question: str,
    chunks: list[RetrievedChunk],
    *,
    enabled: bool = RAG_ANCHOR_ENABLED,
    band_low: float = RAG_ANCHOR_BAND_LOW,
    band_high: float = RAG_ANCHOR_BAND_HIGH,
    min_coverage: float = RAG_ANCHOR_MIN_COVERAGE,
    n: int = RAG_ANCHOR_NGRAM,
    df: dict[str, int] | None = None,
    total: int = 0,
) -> tuple[list[RetrievedChunk], list[AnchorDecision]]:
    """在灰区（0.50~0.65）要求字面锚定，其余分数段原样放行。

    为什么只在灰区校验
    ------------------
    高分（≥0.65）的片段几乎肯定是同一知识点，校验只会误伤改写提问——
    「为什么这种树能让编码变短」里一个真正的术语都没有，但它完全可能
    命中霍夫曼树那段。低分（<0.50）本来就被阈值拒绝了。

    灰区正是"分数够但没有字面依据"的窄带：4.2.2 实测资料外问题全部挤在
    这里（0.5172~0.5585），而灰区内的资料内问题锚定覆盖率最低 0.67。

    返回 ``(通过校验的片段, 逐条判定)``。判定列表给界面解释
    "这条为什么没进上下文"，否则用户只会看到片段变少了，不知道为什么。
    """
    if not enabled:
        return chunks, []

    kept: list[RetrievedChunk] = []
    decisions: list[AnchorDecision] = []
    for chunk in chunks:
        in_band = band_low <= chunk.score < band_high
        coverage = (
            anchor_coverage(question, chunk.content, n, df=df, total=total)
            if in_band
            else 1.0
        )
        passed = (not in_band) or coverage >= min_coverage
        if in_band:
            decisions.append(
                AnchorDecision(
                    chunk_uid=chunk.chunk_uid,
                    score=chunk.score,
                    coverage=round(coverage, 3),
                    passed=passed,
                    in_band=True,
                )
            )
        if passed:
            kept.append(chunk)
    return kept, decisions


# ---------------------------------------------------------------- 检索主体
class Retriever:
    """跨课程检索器。

    ``store`` 可注入，便于测试用临时目录。
    """

    def __init__(
        self,
        db: Database | None = None,
        store: VectorStore | None = None,
        *,
        min_score: float = RAG_MIN_SCORE,
    ) -> None:
        self.db = db or get_db()
        self._store = store
        self.min_score = min_score
        self._anchor_cache: dict[tuple[int, ...], tuple[dict[str, int], int]] = {}

    @property
    def store(self):
        if self._store is None:self._store=get_vector_store()
        return self._store

    @store.setter
    def store(self,value):self._store=value

    # ------------------------------------------------------------ 课程清单
    def _course_names(self) -> dict[int, str]:
        rows = self.db.query("SELECT id, name FROM courses")
        return {int(r["id"]): r["name"] for r in rows}

    def indexed_course_ids(self) -> list[int]:
        """返回真正建有向量集合的课程 ID（不看 SQLite 记录）。"""
        try:
            return self.store.list_course_ids()
        except Exception as exc:  # noqa: BLE001
            raise RetrievalError(f"读取向量库失败：{exc}") from exc

    def resolve_scope(
        self, course_ids: list[int] | None
    ) -> CourseScope:
        """把用户选的课程 ID 收敛成三态范围，而不是一个可能被误解的空列表。

        ``None`` 或空列表 = 用户选的是「全部课程」（历史兼容，界面默认值）。

        指定的 ID 里可能有三种情况：
        * 课程已被删除 → 失效；
        * 课程还在但没建索引（没有 collection）→ 检索不到，算失效；
        * 从未存在过的 ID（历史会话里残留）→ 失效。

        **关键**：指定了 ID 但全都失效时，返回 ``SCOPE_INVALID`` 而不是空列表。
        调用方看到空列表很容易当成"全库"，那正是授权范围被静默放大的来源。
        """
        if not course_ids:
            return CourseScope(mode=SCOPE_ALL, course_ids=self.indexed_course_ids())

        available = set(self.indexed_course_ids())
        wanted: list[int] = []
        for cid in course_ids:
            try:
                cid = int(cid)
            except (TypeError, ValueError):
                continue
            if cid not in wanted:
                wanted.append(cid)

        if not wanted:
            # 传进来的全是脏数据（如字符串），等同"用户没选明白"
            return CourseScope(
                mode=SCOPE_INVALID, requested=[], course_ids=[], invalid=[]
            )

        valid = [cid for cid in wanted if cid in available]
        invalid = [cid for cid in wanted if cid not in available]
        return CourseScope(
            mode=SCOPE_SUBSET if valid else SCOPE_INVALID,
            requested=wanted,
            course_ids=valid,
            invalid=invalid,
        )

    # ------------------------------------------------------------ 检索
    def search(
        self,
        query: str,
        *,
        top_k: int = RAG_TOP_K,
        course_ids: list[int] | None = None,
    ) -> RetrievalResult:
        """在指定（默认全部）课程中检索。

        ``course_ids`` 为 ``None`` 时检索所有已建索引的课程。
        需要明确区分「全部课程」和「指定课程」时，用 ``search_in_scope``。
        """
        return self.search_in_scope(
            query, scope=self.resolve_scope(course_ids), top_k=top_k
        )

    def search_in_scope(
        self,
        query: str,
        *,
        scope: CourseScope,
        top_k: int = RAG_TOP_K,
        hybrid: bool | None = None,
        anchor: bool | None = None,
        embedding_authorization=None,
    ) -> RetrievalResult:
        """按**已经解析好的**范围检索。

        和 ``search`` 的区别是：这里不会重新解释 ``course_ids``。
        空列表不会被当成"全库"，只有 ``scope.mode == SCOPE_ALL`` 才是全库。

        ``hybrid=None`` 时读设置里的开关（默认关）。打开后阈值语义不变，
        见 ``_fuse_rrf``。

        ``anchor=None`` 时读设置里的开关（默认开）。它只作用于
        0.50~0.65 灰区，见 ``apply_anchor_gate``。
        """
        query = (query or "").strip()
        if not query:
            raise RetrievalError("问题不能为空")
        if scope.document_ids is not None:
            if embedding_authorization is None:
                from luojia.scoped_workspace import local_only
                local_only(self.db)
            else:
                from luojia.cloud_authorization import EmbeddingAuthorization
                if type(embedding_authorization) is not EmbeddingAuthorization or embedding_authorization.store.db is not self.db:
                    raise RetrievalError('本次指定资料的远程查询尚未授权。')
            self._check_document_files(scope.document_ids)

        try:
            engine, model_id, base_url, api_key = resolve_embedding(self.db)
        except RetrievalError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RetrievalError(f"读取 Embedding 配置失败：{exc}") from exc

        scope_warnings: list[str] = []
        if scope.message:
            scope_warnings.append(scope.message)

        # 指定课程全部失效 → 停止检索。
        # 这里绝不能落回 indexed_course_ids()，那等于把用户限定的一门课
        # 悄悄扩大到全库，用户看到的回答会来自他根本没授权的资料。
        if not scope.searchable:
            if scope.is_all and not scope.course_ids:
                scope_warnings.append("知识库里还没有任何已索引的资料")
            return RetrievalResult(
                query=query, chunks=[], courses_searched=0, total_candidates=0,
                min_score=self.min_score, embedding_model=model_id,
                warnings=scope_warnings, course_ids=[], scope=scope,
            )

        try:
            if engine in ('openai','remote') and embedding_authorization is not None:
                # Bind the actual resolved retrieval documents, never an "all"
                # wildcard or a scope supplied by the authorization object.
                placeholders=','.join('?' for _ in scope.course_ids)
                rows=self.db.query('SELECT id FROM documents WHERE course_id IN ('+placeholders+
                    ') ORDER BY id',tuple(scope.course_ids))
                identifiers=[r['id'] for r in rows if scope.document_ids is None or r['id'] in scope.document_ids]
                try:
                    vector=embed_texts([query],engine=engine,model_id=model_id,base_url=base_url,api_key=api_key,
                        usage_db=self.db,
                        authorization=embedding_authorization,purpose='query',document_ids=identifiers)[0]
                except EmbeddingError as exc:raise RetrievalError(str(exc)) from exc
            else:
                vector = self._embed_query(query, engine, model_id, base_url, api_key)
        except RetrievalError:
            raise

        names = self._course_names()
        warnings: list[str] = list(scope_warnings)

        # 混合检索要更大一截候选池给重排留余地；纯向量就按 top_k 取
        want_hybrid = lexical.enabled(self.db) if hybrid is None else bool(hybrid)
        if want_hybrid and not lexical.is_ready(self.db):
            # 词法索引没建好（老库 / 不支持 FTS5）：静默退回纯向量，
            # 但要让用户知道"这次没走混合"，否则开关看起来像坏了
            want_hybrid = False
            warnings.append("词法索引尚未建立，本次仅用向量检索")
        pool = top_k * RAG_HYBRID_POOL_FACTOR if want_hybrid else top_k

        stats: dict[str, dict] = {}
        relevant, raw_total, searched_ids, best = self._query_vectors(
            query, scope, top_k=pool, vector=vector, names=names,
            warnings=warnings, stats=stats,
        )

        lexical_used = 0
        if want_hybrid and relevant:
            relevant, lexical_used, note = self._fuse_rrf(
                query, relevant, scope=scope, top_k=top_k
            )
            if note:
                warnings.append(note)

        # 灰区锚定：放在最后一步，作用于"已经过阈值"的片段。
        # 顺序很重要——先混合重排再校验，才能覆盖重排后新进入灰区的片段。
        want_anchor = anchor_gate_enabled(self.db) if anchor is None else bool(anchor)
        anchor_decisions: list[AnchorDecision] = []
        anchor_blocked = 0
        if want_anchor and relevant:
            before = len(relevant)
            df, total = self._anchor_df(scope)
            relevant, anchor_decisions = apply_anchor_gate(
                query, relevant, df=df, total=total
            )
            anchor_blocked = before - len(relevant)
            if anchor_blocked:
                warnings.append(
                    f"有 {anchor_blocked} 条候选的相似度落在 "
                    f"{RAG_ANCHOR_BAND_LOW:.2f}~{RAG_ANCHOR_BAND_HIGH:.2f} 之间，"
                    "但问题里的关键词没有在原文中出现，已排除，避免用不相关内容作答"
                )

        if scope.document_ids is not None:
            self._check_document_files(sorted({c.document_id for c in relevant}))
            for c in relevant:
                row=self.db.query_one('SELECT document_id,content FROM chunks WHERE chunk_uid=?',(c.chunk_uid,))
                if row is None or row['document_id']!=c.document_id or row['content']!=c.content:
                    raise RetrievalError('向量与来源分块已不一致。')

        # 来源标注放在最后：只标注**真正进入上下文**的片段，不为被阈值/
        # 锚定挡掉的候选白查一次 documents 表。它只读 quality_json，
        # 不改分数、不改顺序——排序规则一行没动。
        from luojia.domains.km.source_map import annotate as _annotate_sources
        ocr_chunks = _annotate_sources(self.db, relevant)

        return RetrievalResult(
            query=query,
            chunks=relevant,
            courses_searched=len(searched_ids),
            total_candidates=raw_total,
            min_score=self.min_score,
            embedding_model=model_id,
            warnings=warnings,
            best_score=best,
            course_ids=searched_ids,
            scope=scope,
            hybrid=want_hybrid,
            lexical_candidates=lexical_used,
            course_stats=stats,
            anchor_decisions=anchor_decisions,
            anchor_blocked=anchor_blocked,
            anchor_enabled=want_anchor,
            ocr_chunks=ocr_chunks,
        )

    def _check_document_files(self, identifiers):
        from luojia.duplicate_files import DuplicateAudit
        audit=DuplicateAudit(self.db);rows=audit.documents(identifiers)
        if len(rows)!=len(set(identifiers)):raise RetrievalError('受限文档已不存在。')
        for row in rows:
            check=audit.verify(row)
            if check['state']!='verified' or check['changed_since_import'] or check['actual_hash']!=row['file_hash']:
                raise RetrievalError('受限文档原文件无法核实或已变化。')

    # ------------------------------------------------------------ 锚定语料统计
    def _anchor_df(self, scope: CourseScope) -> tuple[dict[str, int], int]:
        """当前范围内所有片段的锚定词文档频率（带缓存）。

        为什么不用全库固定的一份：用户可能只选了某几门课，IDF 应该在
        这个范围里算——在只选「编译原理」时，「词法」不该被当成常见词。

        缓存键包含课程集合，换范围自动失效。片段有增删时靠
        ``invalidate_anchor_cache`` 主动清（索引流水线会调）。
        """
        key = (tuple(sorted(scope.course_ids)),None if scope.document_ids is None else tuple(sorted(scope.document_ids)))
        cached = self._anchor_cache.get(key)
        if cached is not None:
            return cached

        contents: list[str] = []
        try:
            rows = self.db.query(
                "SELECT content FROM chunks WHERE course_id IN (%s)"
                % ",".join("?" for _ in scope.course_ids) +
                (" AND document_id IN ("+','.join('?' for _ in scope.document_ids)+')' if scope.document_ids else ''),
                [*scope.course_ids,*(scope.document_ids or [])],
            ) if scope.course_ids and scope.document_ids != [] else []
            contents = [r["content"] for r in rows]
        except Exception:  # noqa: BLE001 - 统计失败就退回不加权
            contents = []

        total = len(contents)
        df = document_frequencies(contents) if contents else {}
        self._anchor_cache[key] = (df, total)
        return df, total

    def invalidate_anchor_cache(self) -> None:
        self._anchor_cache.clear()

    # ------------------------------------------------------------ 单课程查询
    def _embed_query(
        self, query: str, engine: str, model_id: str, base_url: str, api_key: str
    ) -> list[float]:
        """把问题编码成查询向量。测试里可以替换掉，避免加载真实模型。"""
        try:
            vector = embed_texts(
                [query], engine=engine, model_id=model_id,
                base_url=base_url, api_key=api_key,
                usage_db=self.db,
            )[0]
        except EmbeddingError as exc:
            raise RetrievalError(f"查询向量生成失败：{exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise RetrievalError(f"查询向量生成失败：{exc}") from exc

        if not vector:
            raise RetrievalError("Embedding 模型没有返回查询向量")
        return vector

    def _query_vectors(
        self,
        query: str,
        scope: CourseScope,
        *,
        top_k: int,
        vector: list[float] | None = None,
        names: dict[int, str] | None = None,
        warnings: list[str] | None = None,
        stats: dict[str, dict] | None = None,
    ) -> tuple[list[RetrievedChunk], int, list[int], float]:
        """按范围逐课程查向量并合并排序。

        返回 ``(过阈值的片段, 候选总数, 实际查到的课程, 最高分)``。

        单独抽出来是为了让测试**只替换向量查询这一步**，把范围语义留在生产代码里。
        如果测试自己重写 ``search``，范围逻辑写错了也测不出来。
        """
        if names is None:
            names = self._course_names()
        if warnings is None:
            warnings = []
        if vector is None:
            raise RetrievalError("内部错误：缺少查询向量")

        collected: list[RetrievedChunk] = []
        raw_total = 0
        searched_ids: list[int] = []

        for course_id in scope.course_ids:
            try:
                options={} if scope.document_ids is None else dict(document_ids=scope.document_ids)
                hits: list[SearchHit] = self.store.query(course_id, vector, top_k=top_k,**options)
                if scope.document_ids is not None:
                    hits=[h for h in hits if h.document_id in scope.document_ids and (h.course_id or course_id) in scope.course_ids]
            except VectorStoreError as exc:
                warnings.append(f"课程 {course_id} 检索失败：{exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"课程 {course_id} 检索异常：{exc}")
                continue

            searched_ids.append(course_id)
            raw_total += len(hits)
            if stats is not None and hits:
                # 只记录真正返回了候选的课程：0 条等于"这门课没建索引"，
                # 写进面板只会变成一行全 0 的噪音
                name = names.get(course_id, f"#{course_id}")
                stats[name] = {
                    "raw": len(hits),
                    "passed": sum(1 for h in hits if h.score >= self.min_score),
                    "best": round(max((h.score for h in hits), default=0.0), 4),
                }
            for hit in hits:
                collected.append(
                    RetrievedChunk(
                        chunk_uid=hit.chunk_uid,
                        course_id=hit.course_id or course_id,
                        course_name=names.get(hit.course_id or course_id, ""),
                        document_id=hit.document_id,
                        filename=hit.filename,
                        content=hit.content,
                        score=hit.score,
                        page_no=hit.page_no,
                        section=hit.section,
                        locator=hit.locator,
                        chunk_index=getattr(hit, "chunk_index", None),
                    )
                )

        # 同一把尺子（同一 Embedding 模型）→ 直接按余弦相似度全局排序
        collected.sort(key=lambda c: c.score, reverse=True)

        # 低于阈值的不进上下文：宁可说"没找到"，也不拿无关片段凑答案
        relevant = [c for c in collected if c.score >= self.min_score][:top_k]
        best = collected[0].score if collected else 0.0
        return relevant, raw_total, searched_ids, best

    # ------------------------------------------------------------ 混合检索
    def _fuse_rrf(
        self,
        query: str,
        candidates: list[RetrievedChunk],
        *,
        scope: CourseScope,
        top_k: int,
    ) -> tuple[list[RetrievedChunk], int, str]:
        """用 RRF（Reciprocal Rank Fusion）把词法排名融合进已过阈值的候选。

        **关键约束：不改变阈值语义。**
        ``candidates`` 已经是"向量分数 ≥ 0.50"的集合，BM25 只在这个集合内重排，
        不会把低分片段捞进上下文。否则等于偷偷把阈值调低，
        拒答行为会跟着变，而用户看不到任何提示。

        返回 ``(重排后的片段, 词法命中数, 提示语)``。
        """
        hits = lexical.search(
            self.db, query, course_ids=scope.course_ids, top_k=len(candidates) or top_k,
            **({} if scope.document_ids is None else dict(document_ids=scope.document_ids,strict=True))
        )
        if not hits:
            return candidates[:top_k], 0, ""

        vector_rank = {c.chunk_uid: i for i, c in enumerate(candidates, start=1)}
        lexical_rank = {h.chunk_uid: i for i, h in enumerate(hits, start=1)}

        # 只有同时出现在向量候选里的片段才参与融合——
        # 纯词法命中说明它在语义上和问题并不接近，硬塞进上下文是噪音。
        fused: list[tuple[float, RetrievedChunk]] = []
        for chunk in candidates:
            score = 0.0
            if chunk.chunk_uid in vector_rank:
                score += 1.0 / (RAG_RRF_K + vector_rank[chunk.chunk_uid])
            if chunk.chunk_uid in lexical_rank:
                score += 1.0 / (RAG_RRF_K + lexical_rank[chunk.chunk_uid])
            fused.append((score, chunk))

        fused.sort(key=lambda pair: pair[0], reverse=True)
        merged = [chunk for _, chunk in fused[:top_k]]
        return merged, len(hits), ""


# ---------------------------------------------------------------- 锚定开关
ANCHOR_SETTING_KEY = "rag_anchor_enabled"


def anchor_gate_enabled(db: Database | None = None) -> bool:
    """灰区锚定是否启用。默认开（配置里的 ``RAG_ANCHOR_ENABLED``）。

    和混合检索不同：那个默认关，因为它需要额外维护 FTS 索引；
    这个只是一次字符串集合运算，没有额外依赖，而且实测直接减少了误接受，
    所以默认开着。用户可以在「检索设置」里关掉它回到 4.2.2 的行为。
    """
    default = "1" if RAG_ANCHOR_ENABLED else "0"
    try:
        return (db or get_db()).get_setting(ANCHOR_SETTING_KEY, default) == "1"
    except Exception:  # noqa: BLE001
        return RAG_ANCHOR_ENABLED


def set_anchor_gate(db: Database, value: bool) -> None:
    db.set_setting(ANCHOR_SETTING_KEY, "1" if value else "0")


# ---------------------------------------------------------------- 便捷函数
def search_all(
    query: str,
    *,
    top_k: int = RAG_TOP_K,
    course_ids: list[int] | None = None,
    db: Database | None = None,
) -> RetrievalResult:
    return Retriever(db=db).search(query, top_k=top_k, course_ids=course_ids)
