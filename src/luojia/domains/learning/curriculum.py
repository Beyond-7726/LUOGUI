"""学习路径、掌握度与复习调度：**全部是纯函数**，不碰数据库、不调模型。

## 为什么必须固定成公式

掌握度与「下次什么时候复习」是「让 AI 说了算」最容易出事的两件事：

- 同一个学生、同一串答题记录，两次算出来分数不同，界面上就会出现
  「刚答对三题分数反而降了」；
- 复习日期今天说明天、明天说今天，学生很快就会不信这个功能。

所以公式写死在这里，模型只能**读**结果、不能改。三条不变量在测试里逐条断言：

1. **确定性**：同一串答题记录，掌握度永远相同（无随机、无 ``now()``、无集合遍历顺序）。
2. **单调性**：同样的历史，答对一定不降；答错一定降。
3. **间隔单调**：复习间隔随连对次数单调不减，且被夹在
   ``[MIN_INTERVAL_DAYS, MAX_INTERVAL_DAYS]`` 之间。

## 零资料也要能走完

本模块不认识「资料」这个概念。它只接收「概念列表 + 答题记录」，
所以没有 ``reading_chunks``、没有任何文档时一样能算出路径与复习计划——
这正是本批验收「不导任何资料也能完成一次学习」的地基。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

#: 单条学习路径最多几步。再多用户看不完，也练不完。
MAX_STEPS = 24

#: 一条路径最多容纳几个概念
MAX_CONCEPTS = 12

#: 单次解析目标时默认取几个概念
DEFAULT_CONCEPTS = 5

#: 概念长度上下限（字符）。1 个字不构成概念，超过 30 字是一句话不是概念。
MIN_CONCEPT_CHARS = 2
MAX_CONCEPT_CHARS = 30

#: 掌握度初值。没见过任何答题记录时不是 0：
#: 0 意味着「完全不会」，而「还没测过」与「测过且不会」必须区分开。
PRIOR_MASTERY = 0.35

#: 掌握度更新步长。0.4 时「一次答对」从 0.35 到 0.61、「一次答错」到 0.21，
#: 单次答题能明显推动分数但不会把它推到极端——单题的信息量就这么多。
MASTERY_ALPHA = 0.4

#: 掌握度达标线。达标即进入「维持」而不是「继续讲解」。
MASTERY_TARGET = 0.8

#: 复习间隔的上下界（天）。下界 0.5 天 = 12 小时：答错当天要再看一遍，
#: 但不至于逼着人立刻重做。上界 60 天：超过两个月等于「不复习了」。
MIN_INTERVAL_DAYS = 0.5
MAX_INTERVAL_DAYS = 60.0

#: 连对次数计入间隔的上限。超过 6 次再涨间隔没有教学意义。
MAX_STREAK_FOR_INTERVAL = 6

_SPLIT = re.compile(r"[、，,；;。！？!?\n\r\t/|]+")
#: 只在这些连接词上断开。「及」不断：它在「普及 / 涉及 / 以及」里是构词成分，
#: 断开会把「普及」切成一个 1 字的碎片再被丢弃，等于静默吃掉一个概念。
_CONNECTORS = ("以及", "和", "与")
#: 动词表：取「最后一个动词之后」的文本作为概念。
#: 必须含「学习」这样的双字词，否则「学习动态规划」会被「学」切成「习动态规划」。
_VERBS = (
    "搞清楚",
    "弄明白",
    "搞懂",
    "弄懂",
    "明白",
    "理解",
    "掌握",
    "学习",
    "学会",
    "复习",
    "巩固",
    "了解",
    "熟悉",
    "学",
)
#: 概念尾部的修饰语，去掉不影响识别
_TAILS = ("是什么", "的区别", "的关系", "的定义", "的原理", "的内容", "的应用", "怎么用", "如何用")


@dataclass(frozen=True, slots=True)
class PlanStep:
    """路径上的一步。字段与 ``learning_steps`` 表一一对应。"""

    ordinal: int
    kind: str  # explain | practice | review
    title: str
    target_concept: str

    def to_dict(self) -> dict[str, object]:
        return {
            "ordinal": self.ordinal,
            "kind": self.kind,
            "title": self.title,
            "target_concept": self.target_concept,
        }


@dataclass(frozen=True, slots=True)
class Mastery:
    """一次掌握度计算的完整结果。``score`` 与 ``evidence_count`` 进快照表。"""

    concept: str
    score: float
    evidence_count: int
    correct: int
    wrong: int
    streak: int

    @property
    def level(self) -> str:
        """粗粒度分档。界面用它决定配色，公式改了也不会错位。"""
        if self.evidence_count == 0:
            return "untested"
        if self.score >= MASTERY_TARGET:
            return "solid"
        if self.score >= 0.55:
            return "shaky"
        return "weak"

    def to_dict(self) -> dict[str, object]:
        return {
            "concept": self.concept,
            "score": round(self.score, 4),
            "level": self.level,
            "evidence_count": self.evidence_count,
            "correct": self.correct,
            "wrong": self.wrong,
            "streak": self.streak,
        }


# --------------------------------------------------------------- 目标 → 概念


def split_concepts(text: str, *, limit: int = MAX_CONCEPTS) -> list[str]:
    """把一句学习目标拆成概念列表。确定性，保持出现顺序。

    做法：先按连接词与标点切开，再逐段剥掉前缀动词与尾部修饰语。
    不追求语法正确——它只需要「同一句话永远切出同样的结果」，
    真正的语义归并交给后续的讲解与用户自己调整。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    for connector in _CONNECTORS:
        raw = raw.replace(connector, "、")
    found: list[str] = []
    for segment in _SPLIT.split(raw):
        concept = _trim(segment)
        if not concept:
            continue
        if concept not in found:
            found.append(concept)
        if len(found) >= max(1, int(limit)):
            break
    return found


def _trim(segment: str) -> str:
    text = str(segment or "").strip()
    if not text:
        return ""
    # 「最后一个动词之后」——注意取**结束位置最靠后**的那个动词，
    # 否则「学习动态规划」会被单字的「学」先切中。
    cut = 0
    for verb in _VERBS:
        index = text.rfind(verb)
        if index >= 0 and index + len(verb) > cut:
            cut = index + len(verb)
    if 0 < cut < len(text):
        text = text[cut:]
    text = text.strip(" 　:：,，.。;；!！?？\"'“”‘’()（）[]【】")
    for tail in _TAILS:
        if text.endswith(tail) and len(text) > len(tail) + MIN_CONCEPT_CHARS - 1:
            text = text[: -len(tail)].strip()
    if len(text) < MIN_CONCEPT_CHARS or len(text) > MAX_CONCEPT_CHARS:
        return ""
    return text


def order_concepts(concepts: Sequence[str]) -> list[str]:
    """按「先学被包含的」排序：``A`` 是 ``B`` 的子串 ⇒ ``A`` 先学。

    这是唯一能确定性推出的先修关系：讲解「动态规划的状态转移方程」之前，
    必须先讲「动态规划」。同一层级按（长度, 原顺序）稳定排序，
    保证同一输入永远得到同一顺序——否则每次生成路径都不一样。
    """
    items = [c for c in dict.fromkeys(concepts) if c]
    ordered = sorted(
        range(len(items)),
        key=lambda i: (len(items[i]), i),
    )
    return [items[i] for i in ordered]


def decompose(goal: str, *, concepts: Sequence[str] = (), limit: int = DEFAULT_CONCEPTS) -> list[str]:
    """目标 + 显式概念 → 有序概念列表。

    显式给的概念优先且顺序优先：用户自己点名的东西不该被自动拆解打散。
    自动从目标里拆出来的概念追加在后面，并去掉与显式概念互为子串的重复项。
    """
    explicit = [c.strip() for c in concepts if str(c or "").strip()]
    derived = split_concepts(goal, limit=limit) if goal else []
    merged: list[str] = []
    for concept in list(explicit) + order_concepts(derived):
        if not concept:
            continue
        if any(concept in kept or kept in concept for kept in merged):
            continue
        merged.append(concept)
    return merged[:MAX_CONCEPTS]


# ------------------------------------------------------------------ 路径步骤


def steps_for(concepts: Sequence[str], *, include_review: bool = True) -> list[PlanStep]:
    """概念 → 学习路径。每个概念「先讲后练」，最后一步综合回顾。

    为什么固定「先讲后练」：练习在没有讲解的情况下只能测出「不会」，
    无法产生学习。顺序反过来会让学生一上手就碰壁。
    """
    steps: list[PlanStep] = []
    ordinal = 0
    for concept in concepts:
        ordinal += 1
        steps.append(PlanStep(ordinal, "explain", f"先弄清：{concept}", concept))
        ordinal += 1
        steps.append(PlanStep(ordinal, "practice", f"练一练：{concept}", concept))
        if len(steps) >= MAX_STEPS - 1:
            break
    if include_review and concepts and len(steps) < MAX_STEPS:
        ordinal += 1
        steps.append(PlanStep(ordinal, "review", "综合回顾：把上面的概念串起来", ""))
    return steps


def next_step(steps: Iterable[dict[str, object]]) -> dict[str, object] | None:
    """下一个待做的步骤。``skipped`` 与 ``done`` 都跳过。"""
    for step in steps:
        if str(step.get("state", "pending")) in ("pending", "running"):
            return step
    return None


# -------------------------------------------------------------------- 掌握度


def mastery(concept: str, results: Sequence[bool]) -> Mastery:
    """由答题记录（按时间升序）算掌握度。

    公式：从 ``PRIOR_MASTERY`` 出发，逐条做指数滑动
    ``score += (target - score) * MASTERY_ALPHA``，其中答对 ``target=1``、答错 ``target=0``。

    为什么不用「正确率」：正确率把「先错三题后对三题」和「先对三题后错三题」
    算成同一个数，而后者才是真正需要回去复习的状态。滑动平均天然偏向近期表现。
    """
    score = PRIOR_MASTERY
    correct = 0
    streak = 0
    for ok in results:
        target = 1.0 if ok else 0.0
        score += (target - score) * MASTERY_ALPHA
        if ok:
            correct += 1
            streak += 1
        else:
            streak = 0
    total = len(results)
    return Mastery(
        concept=str(concept or ""),
        score=max(0.0, min(1.0, score)),
        evidence_count=total,
        correct=correct,
        wrong=total - correct,
        streak=streak,
    )


# ---------------------------------------------------------------- 复习调度


def ease_factor(score: float) -> float:
    """掌握度 → 难度系数。区间 ``[1.3, 3.0]``，与 SM-2 的经典取值一致。

    下界 1.3 的作用是「再差也别让间隔停涨」——否则学生永远卡在每天复习，
    最后放弃。上界 3.0 防止一次高分把间隔拉到半年后。
    """
    value = max(0.0, min(1.0, float(score)))
    return 1.3 + 1.7 * value


def review_interval_days(*, streak: int, score: float) -> float:
    """下次复习间隔（天）。``streak`` 为连对次数，``score`` 为当前掌握度。

    ``streak == 0``（刚答错或还没练过）固定 0.5 天，不看系数：
    答错之后的第一次复习不该因为「历史分高」而被推远。
    """
    try:
        streak_value = int(streak)
    except (TypeError, ValueError):
        streak_value = 0
    if streak_value <= 0:
        return MIN_INTERVAL_DAYS
    days = 1.0
    for _ in range(min(streak_value, MAX_STREAK_FOR_INTERVAL)):
        days *= ease_factor(score)
    return max(MIN_INTERVAL_DAYS, min(MAX_INTERVAL_DAYS, days))


def review_plan(masteries: Sequence[Mastery], *, limit: int = 5) -> list[dict[str, object]]:
    """该先复习哪几个概念：掌握度低的排前面，同分时先看记录少的。

    「记录少」优先，是因为证据不足的判断更不可靠——与其反复确认已经稳的，
    不如先给没测过的补一次。
    """
    ranked = sorted(
        masteries,
        key=lambda m: (m.score, m.evidence_count, m.concept),
    )
    return [m.to_dict() for m in ranked[: max(1, int(limit))]]


__all__ = [
    "MAX_STEPS",
    "MAX_CONCEPTS",
    "DEFAULT_CONCEPTS",
    "PRIOR_MASTERY",
    "MASTERY_ALPHA",
    "MASTERY_TARGET",
    "MIN_INTERVAL_DAYS",
    "MAX_INTERVAL_DAYS",
    "Mastery",
    "PlanStep",
    "decompose",
    "ease_factor",
    "mastery",
    "next_step",
    "order_concepts",
    "review_interval_days",
    "review_plan",
    "split_concepts",
    "steps_for",
]
