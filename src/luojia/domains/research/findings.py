"""研究结论与缺口：**「这句话算结论还是算猜测」的唯一裁决处**。

## 两种结论，一条不可越的线

| evidence_status | 含义 | 成立条件 |
|---|---|---|
| ``evidenced`` | 资料里有依据 | 至少一条**核过的原文引用**（``sources.verify`` 通过） |
| ``hypothesis`` | AI 的推断 | 不需要引用，但界面上必须显示成「假设」 |

声称有依据却拿不出引用 → 整条结论作废。这与 G4 对讲解的处理是同一条规矩：
「有证据」是一句可以被检验的话，不是一种语气。

## 缺口为什么不能随便说「资料里没有」

「资料没有讲 X」是一句**很强的断言**——它要求我们知道资料里有什么。
只检索了一次、关键词还没试全，就下这个结论，等于把自己的检索失败
说成资料缺失。

所以缺口分两档：

* ``missing``：确实没覆盖。**前提是给出一组试过的检索关键词**，
  而且这些关键词必须真的在库里跑过（本模块只校验非空，跑没跑由 service 记）。
* ``uncertain``：没找到，但不能确定是没有，还是没找到。

默认是 ``uncertain``。要升级成 ``missing`` 必须主动提供依据，
这样「不确定」才是默认状态，而不是「缺失」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

#: 结论的两种状态。与 ``research_findings.evidence_status`` 的 CHECK 一致。
EVIDENCED = "evidenced"
HYPOTHESIS = "hypothesis"
EVIDENCE_STATUSES = (EVIDENCED, HYPOTHESIS)

STATUS_LABEL = {
    EVIDENCED: "有资料依据",
    HYPOTHESIS: "AI 假设，待验证",
}

#: 缺口的两档。``missing`` 需要依据，``uncertain`` 是默认。
GAP_MISSING = "missing"
GAP_UNCERTAIN = "uncertain"
GAP_STATUSES = (GAP_MISSING, GAP_UNCERTAIN)

GAP_LABEL = {
    GAP_MISSING: "资料未覆盖",
    GAP_UNCERTAIN: "未找到，但不确定是否真的没有",
}

MIN_CONTENT_CHARS = 6
MAX_CONTENT_CHARS = 1200
MAX_FINDINGS = 40
MAX_GAPS = 20
MAX_SEARCHED = 10

_PUNCT = " \t\r\n，,。.;；:：!！?？、（）()「」“”\"'"


class FindingsError(ValueError):
    """结论/缺口不合法。消息可直接展示。"""


@dataclass(frozen=True, slots=True)
class Finding:
    content: str
    evidence_status: str
    refs: tuple[dict[str, Any], ...] = ()
    concept: str = ""

    @property
    def label(self) -> str:
        return STATUS_LABEL[self.evidence_status]

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "evidence_status": self.evidence_status,
            "status_label": self.label,
            "refs": list(self.refs),
            "concept": self.concept,
        }

    @property
    def normalised(self) -> str:
        return _flat(self.content).rstrip(_PUNCT).lower()


@dataclass(frozen=True, slots=True)
class Gap:
    question: str
    status: str = GAP_UNCERTAIN
    reason: str = ""
    searched: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return GAP_LABEL[self.status]

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "status": self.status,
            "status_label": self.label,
            "reason": self.reason,
            "searched": list(self.searched),
        }


def parse_findings(
    raw: Sequence[Mapping[str, Any]] | None,
    *,
    verify_refs: Any = None,
) -> list[Finding]:
    """校验一批结论。

    ``verify_refs`` 是 ``(refs) -> tuple`` 回调，由 service 传进来做原文核验。
    放在回调里而不是这里直接查库，是为了让本模块保持纯函数、可单测。
    """
    items = list(raw or ())
    if len(items) > MAX_FINDINGS:
        raise FindingsError(f"单次最多 {MAX_FINDINGS} 条结论，当前 {len(items)} 条。")

    result: list[Finding] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise FindingsError(f"第 {index} 条结论格式无效：必须是对象。")
        content = str(item.get("content") or "").strip()
        if not MIN_CONTENT_CHARS <= len(content) <= MAX_CONTENT_CHARS:
            raise FindingsError(
                f"第 {index} 条结论需要 {MIN_CONTENT_CHARS}~{MAX_CONTENT_CHARS} 字，"
                f"当前 {len(content)} 字。"
            )
        status = str(item.get("evidence_status") or "").strip().lower()
        if status not in EVIDENCE_STATUSES:
            raise FindingsError(
                f"第 {index} 条结论必须说明是有资料依据（evidenced）还是 AI 假设（hypothesis）。"
            )
        refs = list(item.get("refs") or ())
        verified: tuple[dict[str, Any], ...] = ()
        if verify_refs is not None and refs:
            verified = tuple(verify_refs(refs))
        if status == EVIDENCED:
            if not refs:
                raise FindingsError(
                    f"第 {index} 条结论声称有资料依据，却没有给引用，按规则作废。"
                    "如果是你自己的推断，请把状态标成 hypothesis。"
                )
            if verify_refs is not None and not verified:
                raise FindingsError(
                    f"第 {index} 条结论的引用一条都没核过，按规则作废。"
                )
        result.append(
            Finding(
                content=content,
                evidence_status=status,
                refs=verified,
                concept=str(item.get("concept") or "").strip()[:60],
            )
        )
    return result


def parse_gaps(raw: Sequence[Mapping[str, Any]] | None) -> list[Gap]:
    """校验一批缺口。``missing`` 必须给出试过的检索词。"""
    items = list(raw or ())
    if len(items) > MAX_GAPS:
        raise FindingsError(f"单次最多 {MAX_GAPS} 个缺口，当前 {len(items)} 个。")

    result: list[Gap] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise FindingsError(f"第 {index} 个缺口格式无效：必须是对象。")
        question = str(item.get("question") or "").strip()
        if len(question) < MIN_CONTENT_CHARS:
            raise FindingsError(f"第 {index} 个缺口的问题描述太短（至少 {MIN_CONTENT_CHARS} 字）。")
        if len(question) > MAX_CONTENT_CHARS:
            raise FindingsError(f"第 {index} 个缺口的问题描述最多 {MAX_CONTENT_CHARS} 字。")
        status = str(item.get("status") or GAP_UNCERTAIN).strip().lower()
        if status not in GAP_STATUSES:
            raise FindingsError(
                f"第 {index} 个缺口的状态「{status}」无效，只能是 missing / uncertain。"
            )
        searched = tuple(
            str(word).strip()
            for word in (item.get("searched") or ())
            if str(word or "").strip()
        )
        if len(searched) > MAX_SEARCHED:
            raise FindingsError(f"第 {index} 个缺口最多记录 {MAX_SEARCHED} 个检索词。")
        if status == GAP_MISSING and not searched:
            raise FindingsError(
                f"第 {index} 个缺口说「资料里没有」，但没给出试过哪些检索词。"
                "没有检索依据就只能标成 uncertain（未找到，但不确定）。"
            )
        result.append(
            Gap(
                question=question,
                status=status,
                reason=str(item.get("reason") or "").strip()[:400],
                searched=searched,
            )
        )
    return result


def merge_findings(findings: Sequence[Finding]) -> list[Finding]:
    """合并重复结论，并允许「假设升级为有依据」。

    合并键是归一化后的正文（去空白、去尾部标点、小写）。
    两条同文但状态不同的结论保留**更强的那一条**：先写成假设、后来找到依据，
    升级是对的；反过来（把有依据的降成假设）会丢失证据。
    """
    kept: dict[str, Finding] = {}
    order: list[str] = []
    for item in findings:
        key = item.normalised or item.content
        if key not in kept:
            kept[key] = item
            order.append(key)
            continue
        old = kept[key]
        if old.evidence_status == HYPOTHESIS and item.evidence_status == EVIDENCED:
            kept[key] = item
        elif item.refs and not old.refs:
            kept[key] = Finding(
                content=old.content,
                evidence_status=old.evidence_status,
                refs=item.refs,
                concept=old.concept or item.concept,
            )
    return [kept[key] for key in order]


def counts(findings: Sequence[Finding]) -> dict[str, int]:
    total = len(findings)
    evidenced = sum(1 for f in findings if f.evidence_status == EVIDENCED)
    return {
        "total": total,
        "evidenced": evidenced,
        "hypothesis": total - evidenced,
    }


def sort_findings(findings: Sequence[Finding]) -> list[Finding]:
    """有依据的排前面，同组保持输入顺序。

    这不是美观问题：把假设混在结论里排在前面，读的人会默认它也是结论。
    """
    return sorted(findings, key=lambda f: 0 if f.evidence_status == EVIDENCED else 1)


def _flat(text: str) -> str:
    return "".join(str(text or "").split())


__all__ = [
    "EVIDENCED",
    "EVIDENCE_STATUSES",
    "Finding",
    "FindingsError",
    "GAP_LABEL",
    "GAP_MISSING",
    "GAP_STATUSES",
    "GAP_UNCERTAIN",
    "Gap",
    "HYPOTHESIS",
    "MAX_FINDINGS",
    "MAX_GAPS",
    "STATUS_LABEL",
    "counts",
    "merge_findings",
    "parse_findings",
    "parse_gaps",
    "sort_findings",
]
