"""成果版本比较：行级 diff + 一句话摘要。**纯函数。**

## 为什么需要它

``research_notes`` 的版本链是 append-only 的（不可修改、只增新版本），
所以「这条笔记改了什么」不能靠看更新时间，只能靠比正文。
没有 diff，用户面对 revision 1 / 2 / 3 只能挨个打开读——那等于没有版本链。

## 三个约束

1. **只比正文，不比元数据**。标题改了、标签改了不该算「内容变了」。
2. **行级，不词级**。中文没有空格，词级 diff 需要分词，分词结果一变
   同一对比就会给出不同结论；行级是稳定的。
3. **摘要必须能被人一眼读懂**：「新增 12 行、删除 3 行」比「相似度 0.87」有用。

本模块不做「谁的版本更好」的判断，也不自动合并——那是人的事。
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Sequence

#: 单次对比最多渲染多少行 hunk 文本。再多界面放不下，也没人读。
MAX_HUNK_LINES = 200

#: 少于这么多行的差异视为「几乎没变」，摘要改口径。
TRIVIAL_LINES = 3


@dataclass(frozen=True, slots=True)
class ChangeSummary:
    added: int
    removed: int
    changed_ratio: float
    chars_before: int
    chars_after: int
    hunk: str
    truncated: bool

    @property
    def chars_delta(self) -> int:
        return self.chars_after - self.chars_before

    @property
    def identical(self) -> bool:
        return self.added == 0 and self.removed == 0 and self.changed_ratio == 0.0

    @property
    def summary(self) -> str:
        """一句话说清变了什么。不出现「相似度」这类需要再解释的指标。"""
        if self.identical:
            return "两版正文完全相同。"
        bits: list[str] = []
        if self.added:
            bits.append(f"新增 {self.added} 行")
        if self.removed:
            bits.append(f"删除 {self.removed} 行")
        if not bits:
            bits.append("行数不变但内容有调整")
        delta = self.chars_delta
        if delta:
            bits.append(f"字数 {'+' if delta > 0 else '−'}{abs(delta)}")
        if self.added + self.removed < TRIVIAL_LINES:
            bits.append("（改动很小）")
        return "，".join(bits) + "。"

    def to_dict(self) -> dict[str, object]:
        return {
            "added": self.added,
            "removed": self.removed,
            "changed_ratio": round(self.changed_ratio, 4),
            "chars_before": self.chars_before,
            "chars_after": self.chars_after,
            "chars_delta": self.chars_delta,
            "identical": self.identical,
            "summary": self.summary,
            "hunk": self.hunk,
            "truncated": self.truncated,
        }


def compare(left: str, right: str, *, context: int = 2) -> ChangeSummary:
    """比较两版正文。``left`` 是旧版，``right`` 是新版。"""
    before = _lines(left)
    after = _lines(right)
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1

    hunk_lines = list(
        difflib.unified_diff(
            before,
            after,
            fromfile="旧版",
            tofile="新版",
            n=max(0, int(context)),
            lineterm="",
        )
    )
    truncated = len(hunk_lines) > MAX_HUNK_LINES
    # 前两行是 --- / +++ 头，正文从这里开始
    body = hunk_lines[2:] if len(hunk_lines) > 2 else []
    shown = body[:MAX_HUNK_LINES]
    return ChangeSummary(
        added=added,
        removed=removed,
        changed_ratio=1.0 - matcher.ratio(),
        chars_before=len(str(left or "")),
        chars_after=len(str(right or "")),
        hunk="\n".join(shown),
        truncated=truncated,
    )


def _lines(text: str) -> list[str]:
    """按行切并保留行内容；空文档给空列表，不要给 ``['']``。

    给 ``['']`` 会让「空 → 一段话」算成「替换 1 行」，摘要写成
    「新增 0 行、删除 1 行」，读起来像删了东西。
    """
    raw = str(text or "")
    if not raw.strip():
        return []
    return raw.splitlines()


def latest_pair(revisions: Sequence[dict[str, object]]) -> tuple[dict, dict] | None:
    """取最近两版。按 ``revision`` 升序排，不足两版返回 ``None``。"""
    ordered = sorted(
        (item for item in revisions if isinstance(item.get("revision"), int)),
        key=lambda item: int(item["revision"]),
    )
    if len(ordered) < 2:
        return None
    return ordered[-2], ordered[-1]


__all__ = [
    "ChangeSummary",
    "MAX_HUNK_LINES",
    "TRIVIAL_LINES",
    "compare",
    "latest_pair",
]
