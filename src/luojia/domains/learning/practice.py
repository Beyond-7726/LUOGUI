"""练习题的结构校验与判分：**不生成知识，只裁决对错**。

## 分工

题目正文由调用方给（模型或用户），本模块只做三件事：

1. **结构校验**——选项数量、答案格式、题干长度，不合格就整份拒绝。
   一个「答案是 E 但只有三个选项」的题，学生在界面上永远做不对。
2. **判分**——客观题用确定性比对，主观题用要点覆盖，两者都如实报出依据。
3. **零资料兜底**——没有任何资料、调用方也没给题时，用概念生成自测题，
   保证「不导资料也能完成一次学习」不依赖模型是否愿意出题。

## 为什么主观题不假装客观

``short`` 题的答案是一段话，用关键词覆盖率判对错只能算**提示**。
所以判分结果是 ``graded_by='keyword'`` 并附带 ``matched`` / ``missing``，
让模型或用户看到「漏了哪一点」，而不是收到一个假的「错误」。
覆盖率不足时也不说「你错了」，只说「没覆盖到这几个要点」。

## 判分为什么不定时

``elapsed_ms`` 只记录不参与判定。用「答题太快 ⇒ 蒙的」这类规则会把
熟练学生的快速正确判成作弊，而真正的蒙题无法从时间上区分。记录它是因为
界面要显示，不是为了自动判罚。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from luojia.domains.learning.sources import LearningError, flatten

KIND_SINGLE = "single"
KIND_MULTI = "multi"
KIND_BLANK = "blank"
KIND_SHORT = "short"
KINDS = (KIND_SINGLE, KIND_MULTI, KIND_BLANK, KIND_SHORT)

KIND_LABEL = {
    KIND_SINGLE: "单选",
    KIND_MULTI: "多选",
    KIND_BLANK: "填空",
    KIND_SHORT: "简答",
}

LETTERS = "ABCDEF"
MIN_OPTIONS = 2
MAX_OPTIONS = 6
MIN_STEM_CHARS = 4
MAX_STEM_CHARS = 400
MAX_EXPLANATION_CHARS = 1000
MAX_ANSWER_CHARS = 2000

#: 单套题最多几道。再多一次练习做不完，掌握度也会被少数概念主导。
MAX_ITEMS = 20

#: 简答题「要点覆盖」的判定线。0.75 意味着**四个要点至少答到三个**。
#: 为什么不是 0.5/0.6：那样三个要点只答对两个就算掌握，而漏掉的那一点
#: 往往正是考点（「动态规划三要素」漏掉「边界条件」恰恰说明没掌握）。
#: 也不是 1.0：同义表述会被判成漏答，把「答对了但换了说法」算成错。
SHORT_COVERAGE = 0.75

_POINT_SPLIT = re.compile(r"[、，,；;。\n\r/|]+")
_MARK_SPLIT = re.compile(r"[\s,，、;；]+")


@dataclass(frozen=True, slots=True)
class PracticeItem:
    ordinal: int
    kind: str
    stem: str
    options: tuple[str, ...]
    answer: str
    explanation: str
    concept: str
    #: 该题的来源标识，由 service 裁决后回填；这里不自行判断
    source_kind: str = "model"
    refs: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ordinal": self.ordinal,
            "kind": self.kind,
            "kind_label": KIND_LABEL[self.kind],
            "stem": self.stem,
            "options": list(self.options),
            "explanation": self.explanation,
            "concept": self.concept,
            "source_kind": self.source_kind,
        }

    def with_answer(self) -> dict[str, Any]:
        """带答案的版本。只在「用户已作答」时返回，避免提前泄题。"""
        payload = self.to_dict()
        payload["answer"] = self.answer
        return payload


@dataclass(slots=True)
class Grade:
    correct: bool
    graded_by: str  # exact | keyword | self
    matched: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "correct": self.correct,
            "graded_by": self.graded_by,
            "matched": list(self.matched),
            "missing": list(self.missing),
            "note": self.note,
        }


# ------------------------------------------------------------------ 结构校验


def build_items(raw_items: Sequence[Mapping[str, Any]] | None) -> list[PracticeItem]:
    """校验并归一化一批题目。任何一道不合格就整份拒绝。

    为什么整份拒绝而不是跳过坏题：一套题少了一道，学生和模型都不知道
    少的是哪道，之后统计「正确率」时分母是错的。整份退还才能让调用方改对。
    """
    items = list(raw_items or ())
    if not items:
        raise LearningError("请至少给出一道题。")
    if len(items) > MAX_ITEMS:
        raise LearningError(f"一套题最多 {MAX_ITEMS} 道，当前给了 {len(items)} 道。")

    built: list[PracticeItem] = []
    for index, raw in enumerate(items, start=1):
        if not isinstance(raw, Mapping):
            raise LearningError(f"第 {index} 题格式无效：必须是对象。")
        kind = str(raw.get("kind") or KIND_SINGLE).strip().lower()
        if kind not in KINDS:
            raise LearningError(
                f"第 {index} 题的类型「{kind}」无效，只能是 single / multi / blank / short。"
            )
        stem = str(raw.get("stem") or "").strip()
        if not MIN_STEM_CHARS <= len(stem) <= MAX_STEM_CHARS:
            raise LearningError(
                f"第 {index} 题的题干需要 {MIN_STEM_CHARS}~{MAX_STEM_CHARS} 字，当前 {len(stem)} 字。"
            )
        options = _options_of(raw.get("options"), index=index, kind=kind)
        answer = _answer_of(raw.get("answer"), index=index, kind=kind, options=options)
        explanation = str(raw.get("explanation") or "").strip()
        if len(explanation) > MAX_EXPLANATION_CHARS:
            raise LearningError(f"第 {index} 题的解析最多 {MAX_EXPLANATION_CHARS} 字。")
        concept = str(raw.get("concept") or "").strip()[:60]
        built.append(
            PracticeItem(
                ordinal=index,
                kind=kind,
                stem=stem,
                options=options,
                answer=answer,
                explanation=explanation,
                concept=concept,
            )
        )
    return built


def _options_of(raw: Any, *, index: int, kind: str) -> tuple[str, ...]:
    if kind in (KIND_BLANK, KIND_SHORT):
        # 填空/简答带选项是矛盾的：学生会以为要从里面挑。
        if raw not in (None, (), []):
            raise LearningError(f"第 {index} 题是{KIND_LABEL[kind]}题，不应该有选项。")
        return ()
    if not isinstance(raw, (list, tuple)):
        raise LearningError(f"第 {index} 题缺少选项列表。")
    options = tuple(str(item).strip() for item in raw)
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise LearningError(
            f"第 {index} 题需要 {MIN_OPTIONS}~{MAX_OPTIONS} 个选项，当前 {len(options)} 个。"
        )
    if any(not option for option in options):
        raise LearningError(f"第 {index} 题有空选项。")
    if len(set(options)) != len(options):
        raise LearningError(f"第 {index} 题有重复选项。")
    return options


def _answer_of(raw: Any, *, index: int, kind: str, options: tuple[str, ...]) -> str:
    text = str(raw if raw is not None else "").strip()
    if kind in (KIND_SINGLE, KIND_MULTI):
        marks = _letters(text)
        if not marks:
            raise LearningError(
                f"第 {index} 题的答案必须是选项字母（如 A 或 AC），当前是「{text}」。"
            )
        if any(mark not in LETTERS[: len(options)] for mark in marks):
            raise LearningError(
                f"第 {index} 题有 {len(options)} 个选项，答案却写到了 {text}。"
            )
        if kind == KIND_SINGLE and len(marks) != 1:
            raise LearningError(f"第 {index} 题是单选题，答案只能有一个字母，当前是「{text}」。")
        if kind == KIND_MULTI and len(marks) < 2:
            raise LearningError(
                f"第 {index} 题是多选题，答案至少要两个字母（只有一个正确项请改标 single）。"
            )
        return "".join(marks)
    if not text:
        raise LearningError(f"第 {index} 题缺少答案。")
    if len(text) > MAX_ANSWER_CHARS:
        raise LearningError(f"第 {index} 题的答案最多 {MAX_ANSWER_CHARS} 字。")
    return text


def _letters(text: str) -> list[str]:
    """把「A,C」「a c」「A、C」都归一成 ``['A','C']``（升序去重）。"""
    found = {ch.upper() for ch in text if ch.upper() in LETTERS}
    return sorted(found)


# ---------------------------------------------------------------------- 判分


def grade(item: PracticeItem, user_answer: str, *, self_correct: bool | None = None) -> Grade:
    """判一道题。``self_correct`` 只对简答题有效（用户自评）。"""
    answer = str(user_answer or "").strip()
    if item.kind in (KIND_SINGLE, KIND_MULTI):
        return _grade_choice(item, answer)
    if item.kind == KIND_BLANK:
        return _grade_blank(item, answer)
    return _grade_short(item, answer, self_correct=self_correct)


def _grade_choice(item: PracticeItem, answer: str) -> Grade:
    got = _letters(answer)
    want = _letters(item.answer)
    if not got:
        return Grade(False, "exact", missing=want, note="没有选出任何选项。")
    if got == want:
        return Grade(True, "exact", matched=want, note="")
    return Grade(
        False,
        "exact",
        matched=[m for m in got if m in want],
        missing=[m for m in want if m not in got],
        note="",
    )


def _grade_blank(item: PracticeItem, answer: str) -> Grade:
    if not answer:
        return Grade(False, "exact", note="没有填写答案。")
    # 填空允许一个答案位写多个等价说法，用 ``/`` 或 ``|`` 分隔。
    alternatives = [
        flatten(part).casefold()
        for part in re.split(r"[/|｜]", item.answer)
        if flatten(part)
    ]
    got = flatten(answer).casefold()
    if got and got in alternatives:
        return Grade(True, "exact", matched=[answer], note="")
    return Grade(False, "exact", note="与参考答案不一致。")


def _grade_short(item: PracticeItem, answer: str, *, self_correct: bool | None) -> Grade:
    points = [p.strip() for p in _POINT_SPLIT.split(item.answer) if len(p.strip()) >= 2]
    if not points:
        # 没有要点可对，就不假装能判：交给用户自评。
        if self_correct is None:
            return Grade(
                False,
                "self",
                note="这道题没有给出参考要点，无法自动判分，需要你自己确认。",
            )
        return Grade(
            bool(self_correct),
            "self",
            note="按你的自评记录。" if self_correct else "按你的自评记录（未掌握）。",
        )
    if not answer:
        return Grade(False, "keyword", missing=points, note="没有作答。")
    flat = flatten(answer)
    matched = [p for p in points if flatten(p) in flat]
    missing = [p for p in points if p not in matched]
    coverage = len(matched) / len(points)
    if coverage >= SHORT_COVERAGE:
        return Grade(True, "keyword", matched=matched, missing=missing,
                     note=f"覆盖了 {len(matched)}/{len(points)} 个要点。")
    return Grade(
        False,
        "keyword",
        matched=matched,
        missing=missing,
        note=(
            f"只覆盖了 {len(matched)}/{len(points)} 个要点，"
            f"还缺：{'、'.join(missing)}。建议对照要点补全。"
        ),
    )


# --------------------------------------------------------------- 零资料兜底


def self_check_items(concepts: Sequence[str]) -> list[PracticeItem]:
    """没有资料、也没有现成题目时，用概念生成自测题。

    这类题**没有标准答案**（``answer`` 为空），判分交给用户自评。
    之所以不假装能判：模型自己编一个答案再拿去判用户，等于自问自答，
    对错都不成立。宁可少一个分数，也不要一个假分数。
    """
    items: list[PracticeItem] = []
    for index, concept in enumerate([c for c in concepts if str(c or "").strip()][:MAX_ITEMS], start=1):
        items.append(
            PracticeItem(
                ordinal=index,
                kind=KIND_SHORT,
                stem=f"不看资料，用自己的话说明「{concept}」是什么，并举一个例子。",
                options=(),
                answer="",
                explanation="",
                concept=str(concept),
            )
        )
    if not items:
        raise LearningError("没有可用来出题的概念，请先给出学习目标或概念。")
    return items


def cloze_items(
    segments: Sequence[tuple[str, str, int | None]],
    *,
    limit: int = 8,
) -> list[PracticeItem]:
    """从原文片段挖空生成填空题。``segments`` 是 ``(concept, 原文, 页码)``。

    只在**原文里真的出现**该概念时才出题：找不到就跳过，不硬造。
    这类题的答案就是原文里的那个词，所以判定是确定性的，不依赖模型。
    """
    items: list[PracticeItem] = []
    for concept, text, _page in segments:
        term = str(concept or "").strip()
        body = str(text or "").strip()
        if len(term) < 2 or term not in body:
            continue
        sentence = _sentence_with(body, term)
        if sentence is None:
            continue
        stem = sentence.replace(term, "____", 1)
        if "____" not in stem or len(stem) > MAX_STEM_CHARS or len(stem) < MIN_STEM_CHARS:
            continue
        items.append(
            PracticeItem(
                ordinal=len(items) + 1,
                kind=KIND_BLANK,
                stem=f"填空：{stem}",
                options=(),
                answer=term,
                explanation="",
                concept=term,
            )
        )
        if len(items) >= limit:
            break
    return items


def _sentence_with(body: str, term: str) -> str | None:
    """取包含该术语、且长度适合做题的一整句。"""
    for candidate in re.split(r"(?<=[。！？!?；;])", body):
        text = candidate.strip()
        if term not in text:
            continue
        if len(text) < len(term) + 6:
            continue
        if len(text) > MAX_STEM_CHARS - 4:
            continue
        return text
    return None


__all__ = [
    "Grade",
    "KINDS",
    "KIND_BLANK",
    "KIND_LABEL",
    "KIND_MULTI",
    "KIND_SHORT",
    "KIND_SINGLE",
    "MAX_ITEMS",
    "PracticeItem",
    "SHORT_COVERAGE",
    "build_items",
    "cloze_items",
    "grade",
    "self_check_items",
]
