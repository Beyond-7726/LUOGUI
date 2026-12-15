"""知识来源标识与引用核验：**「这段内容凭什么算数」的唯一裁决处**。

## 三种来源

| kind | 含义 | 我们对它承诺什么 |
|---|---|---|
| ``material`` | 来自用户自己的资料 | 每条引用都能在该资料的原文里**逐字找到** |
| ``external`` | 来自外部检索/外部资料 | 只保证「它这么说出处在这里」，**不保证内容正确** |
| ``model`` | 模型自己写的 | 明说没有原文依据，用户必须自己判断 |

三种标识不是让模型自报的：**标识由证据反推**。有核过的原文引用才配叫
``material``；只有链接叫 ``external``；什么都没有就只能叫 ``model``。
模型自报 ``material`` 却没有引用，直接作废——这条叫「不得放宽」。

## 为什么核验必须在这里，而不是靠提示词

提示词是「请求」，代码才是「规则」。要求模型「请只引用原文」在它编造时
完全不起作用；而一次 ``quote in content`` 的子串判定就把它挡住了。
任务书把「引用强制压回原文」列为**不得放宽**的一条，所以这里对每一种
「核不过」都直接抛错，而不是降级成一个更弱的标识继续往外走。

## 为什么整批作废而不是逐条降级

逐条降级会产生一种很糟的内容：三条引用里两条是真的、一条是编的，
整体仍被标为「有原文依据」。用户没法分辨哪一句是编的。
所以只要有一条声称来自资料却核不过，整批内容作废，让人重来。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

#: 三种来源标识。与 ``learning_plans.source_kind`` 的 CHECK 约束一致。
SOURCE_MATERIAL = "material"
SOURCE_MODEL = "model"
SOURCE_EXTERNAL = "external"
SOURCE_KINDS = (SOURCE_MATERIAL, SOURCE_MODEL, SOURCE_EXTERNAL)

SOURCE_LABEL = {
    SOURCE_MATERIAL: "来自你的资料",
    SOURCE_MODEL: "模型生成，无原文依据",
    SOURCE_EXTERNAL: "来自外部检索，未核实",
}

#: 引用摘录的长度界限。太短无法定位（「定义」两个字到处都有），
#: 太长说明模型在整段抄。
MIN_QUOTE_CHARS = 6
MAX_QUOTE_CHARS = 400

#: 单条内容最多带几条引用。再多也不会有助于核对。
MAX_CITES = 12


class LearningError(RuntimeError):
    """可以直接展示给用户的业务错误。不含路径、SQL、堆栈。"""


@dataclass(frozen=True, slots=True)
class SourceRef:
    """一条已经裁决过的来源。"""

    kind: str
    document_id: int | None = None
    page_no: int | None = None
    quote: str = ""
    locator: str = ""
    filename: str = ""
    label: str = ""
    verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "label": SOURCE_LABEL[self.kind],
            "verified": self.verified,
        }
        if self.document_id is not None:
            payload["document_id"] = self.document_id
            payload["filename"] = self.filename
            payload["page_no"] = self.page_no
            payload["locator"] = self.locator
            payload["quote"] = self.quote
        if self.label:
            payload["source"] = self.label
        return payload


@dataclass(slots=True)
class Verdict:
    """一次核验的完整结论。``refs`` 是**通过核验**的那部分。"""

    refs: list[SourceRef] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)

    @property
    def kinds(self) -> set[str]:
        return {ref.kind for ref in self.refs}

    def to_dict(self) -> dict[str, Any]:
        return {
            "sources": [ref.to_dict() for ref in self.refs],
            "rejected": list(self.rejected),
        }


def flatten(text: str) -> str:
    """比对用的归一化：NFKC + 去掉所有空白。

    NFKC 把全角字母数字折成半角，这样「ＡＢＣ」与「ABC」不算两个东西。
    去掉空白是因为 PDF 抽出来的文本常在中途换行，逐字比对会因为这些换行
    被判成「原文里没有」——那是假失败，会让人以为引用是编的。
    """
    folded = unicodedata.normalize("NFKC", str(text or ""))
    return "".join(folded.split())


def verify(
    db: Any,
    *,
    course_ids: Sequence[int],
    cites: Sequence[Mapping[str, Any]] | None,
    claimed_kind: str = "",
) -> Verdict:
    """裁决一批引用，返回通过核验的 ``SourceRef``。

    抛 :class:`LearningError` 的三种情况都是「不得放宽」的硬边界：

    * 声称来自资料但没有引用（``claimed_kind='material'`` 且 ``cites`` 为空）；
    * 引用的资料不存在 / 不在本次授权范围内；
    * 引用的摘录在该资料原文里找不到，或该资料还没有索引可核。
    """
    items = list(cites or ())
    if len(items) > MAX_CITES:
        raise LearningError(f"单条内容最多带 {MAX_CITES} 条引用，当前给了 {len(items)} 条。")

    verdict = Verdict()
    for raw in items:
        if not isinstance(raw, Mapping):
            raise LearningError("引用格式无效：每条引用必须是对象。")
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in SOURCE_KINDS:
            raise LearningError(
                f"引用来源类型「{kind or '(空)'}」无效，只能是 material / external / model。"
            )
        if kind == SOURCE_MATERIAL:
            verdict.refs.append(_verify_material(db, course_ids=course_ids, raw=raw))
        elif kind == SOURCE_EXTERNAL:
            verdict.refs.append(_verify_external(raw))
        else:
            # ``model`` 不是「引用」，是「这里明确说明是我自己写的」。
            # 收下它但不给 verified：它永远不该被当成证据。
            verdict.refs.append(SourceRef(kind=SOURCE_MODEL))

    claimed = str(claimed_kind or "").strip().lower()
    if claimed == SOURCE_MATERIAL and SOURCE_MATERIAL not in verdict.kinds:
        raise LearningError(
            "这条内容声称来自资料，但没有任何能在原文里核对到的引用，按规则作废。"
            "如果要讲的是模型自己的理解，请把来源标为 model。"
        )
    if claimed and claimed not in SOURCE_KINDS:
        raise LearningError(f"来源类型「{claimed}」无效。")
    return verdict


def resolve_kind(verdict: Verdict, *, claimed_kind: str = "") -> str:
    """由证据反推整体来源标识。``material`` > ``external`` > ``model``。

    调用方自报的 ``claimed_kind`` 只有在**不比证据更强**时才被采纳：
    自报 ``model`` 而手里有核过的原文引用，仍然算 ``material``（内容确实有依据，
    不该被自谦掩盖）；自报 ``material`` 而手里没证据，在 :func:`verify` 里已经作废了。
    """
    kinds = verdict.kinds
    if SOURCE_MATERIAL in kinds:
        return SOURCE_MATERIAL
    if SOURCE_EXTERNAL in kinds:
        return SOURCE_EXTERNAL
    claimed = str(claimed_kind or "").strip().lower()
    return claimed if claimed in SOURCE_KINDS else SOURCE_MODEL


# ------------------------------------------------------------------ 内部核验


def _verify_material(db: Any, *, course_ids: Sequence[int], raw: Mapping[str, Any]) -> SourceRef:
    document_id = raw.get("document_id")
    if type(document_id) is not int or document_id <= 0:
        raise LearningError("声称来自资料的引用必须给出 document_id（正整数）。")
    quote = str(raw.get("quote") or "").strip()
    if len(quote) < MIN_QUOTE_CHARS:
        raise LearningError(
            f"引用摘录至少 {MIN_QUOTE_CHARS} 个字才能定位到原文，当前只有 {len(quote)} 个字。"
        )
    if len(quote) > MAX_QUOTE_CHARS:
        raise LearningError(f"引用摘录最多 {MAX_QUOTE_CHARS} 个字，请不要整段抄。")

    row = db.query_one(
        "SELECT id, filename, course_id FROM documents WHERE id=?", (document_id,)
    )
    if row is None:
        raise LearningError(f"资料 {document_id} 不存在或已被删除，引用作废。")
    allowed = {int(c) for c in course_ids}
    if allowed and int(row["course_id"]) not in allowed:
        raise LearningError(f"资料 {document_id} 不在本次授权范围内，引用作废。")

    contents = _chunk_contents(db, document_id)
    if not contents:
        raise LearningError(
            f"资料「{row['filename']}」还没有可核对的正文（未建索引或解析失败），"
            "按规则不能声称引用它。请先建索引，或把这条内容标为 model。"
        )
    needle = flatten(quote)
    for page_no, locator, text in contents:
        if needle and needle in flatten(text):
            return SourceRef(
                kind=SOURCE_MATERIAL,
                document_id=document_id,
                page_no=page_no,
                quote=quote,
                locator=locator,
                filename=str(row["filename"]),
                verified=True,
            )
    raise LearningError(
        f"引用在资料「{row['filename']}」的原文里找不到，按规则本次内容作废（引用不得放宽）。"
    )


def _chunk_contents(db: Any, document_id: int) -> list[tuple[int | None, str, str]]:
    rows = db.query(
        "SELECT page_no, locator, content FROM chunks WHERE document_id=? "
        "ORDER BY chunk_index LIMIT 500",
        (document_id,),
    )
    result: list[tuple[int | None, str, str]] = []
    for row in rows:
        content = str(row["content"] or "")
        if not content.strip():
            continue
        page = row["page_no"]
        page_no = int(page) if isinstance(page, int) and page > 0 else None
        result.append((page_no, str(row["locator"] or ""), content))
    return result


def _verify_external(raw: Mapping[str, Any]) -> SourceRef:
    label = str(raw.get("label") or raw.get("source") or "").strip()
    if not label:
        raise LearningError("外部来源必须给出 label（链接、书名或检索来源），否则无法追溯。")
    if len(label) > 300:
        raise LearningError("外部来源描述最多 300 字。")
    # 外部来源**永远** verified=False：我们没有任何办法核实它。
    # 想让它变成 material，只有一条路——把那份资料导入并建索引。
    return SourceRef(kind=SOURCE_EXTERNAL, label=label, verified=False)


def disclaimer(kind: str) -> str:
    """每种来源都必须配一句话说清它的分量。"""
    if kind == SOURCE_MATERIAL:
        return "本段引用的原文均已在你的资料中逐字核对。"
    if kind == SOURCE_EXTERNAL:
        return "本段内容来自外部来源，未经核实，请自行判断可靠性。"
    return "本段内容由模型生成，没有原文依据，请结合教材或资料自行判断。"


__all__ = [
    "LearningError",
    "MAX_CITES",
    "MAX_QUOTE_CHARS",
    "MIN_QUOTE_CHARS",
    "SOURCE_EXTERNAL",
    "SOURCE_KINDS",
    "SOURCE_LABEL",
    "SOURCE_MATERIAL",
    "SOURCE_MODEL",
    "SourceRef",
    "Verdict",
    "disclaimer",
    "flatten",
    "resolve_kind",
    "verify",
]
