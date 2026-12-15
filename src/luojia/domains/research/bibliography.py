"""文献元数据：校验、去重、格式化。**纯函数，不碰数据库。**

## 为什么元数据要单独一模块

作者/年份/期刊/DOI 是文献里最容易「看起来对」的一类信息：模型很擅长生成
一个格式正确、内容虚构的 `10.1016/j.xxx.2021.01.003`。所以本模块只做三件事，
一件都不多做：

1. **校验格式**——年份必须是 4 位且落在合理区间，DOI 必须符合 `10.xxxx/...`；
2. **标出来源**——每条元数据都带 ``origin``，说明它是用户给的、从原文抽的、
   还是模型补的。没有这个标记，界面就没法区分「这本书真的是 2021 年出版的」
   与「模型觉得应该是 2021 年」；
3. **去重**——优先按 DOI，其次按（标题、年份）。

**不对元数据做「正确性」核验**：DOI 通常不出现在正文里，硬要核就只能靠联网，
那超出了本阶段的能力边界。所以本模块的产出永远是「格式合法、来源已知」，
而不是「内容真实」。界面上必须据此标「未核实」。

这条与本项目对引用的口径一致：能核的（原文摘录）就核到逐字一致；
核不了的（元数据）就明说核不了，不许把它包装成已验证。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

#: 元数据来源。与 ``learning.sources`` 的三种标识同构，但含义不同：
#: 这里说的是「这条元数据是谁填的」，不是「这段内容凭什么算数」。
ORIGIN_USER = "user"
ORIGIN_EXTRACTED = "extracted"
ORIGIN_MODEL = "model"
ORIGINS = (ORIGIN_USER, ORIGIN_EXTRACTED, ORIGIN_MODEL)

ORIGIN_LABEL = {
    ORIGIN_USER: "用户填写",
    ORIGIN_EXTRACTED: "从资料中提取",
    ORIGIN_MODEL: "模型补充，未核实",
}

#: 年份合理区间。1799 年之前的文献放不进学习场景，2100 之后一定是编的。
MIN_YEAR = 1800
MAX_YEAR = 2100

MAX_AUTHORS = 30
MAX_AUTHOR_CHARS = 60
MAX_TITLE_CHARS = 300
MAX_JOURNAL_CHARS = 200
MAX_URL_CHARS = 500

_DOI = re.compile(r"^10\.\d{4,9}/[^\s]+$")
_URL = re.compile(r"^https?://[^\s]+$")
_YEAR = re.compile(r"^\d{4}$")


class BibliographyError(ValueError):
    """元数据不合法。消息可直接展示。"""


@dataclass(frozen=True, slots=True)
class SourceMetadata:
    authors: tuple[str, ...] = ()
    year: int | None = None
    title: str = ""
    journal: str = ""
    doi: str = ""
    url: str = ""
    origin: str = ORIGIN_MODEL
    extra: tuple[tuple[str, str], ...] = ()

    @property
    def verified(self) -> bool:
        """只有「从资料中提取」才算进过原文。

        用户手填的也不算 verified：那是人给的，不是原文里核对出来的。
        这个字段存在的意义就是**不让别人把它读成「内容正确」**。
        """
        return self.origin == ORIGIN_EXTRACTED

    @property
    def label(self) -> str:
        """一条能直接放进参考文献列表的短标签。"""
        bits: list[str] = []
        if self.authors:
            head = self.authors[0]
            bits.append(head + (" 等" if len(self.authors) > 1 else ""))
        if self.year:
            bits.append(f"({self.year})")
        title = self.title or self.journal or self.doi or self.url
        if title:
            bits.append(title)
        return ". ".join(bits) if len(bits) > 1 else (bits[0] if bits else "(未填元数据)")

    @property
    def dedupe_key(self) -> tuple[str, str]:
        """去重键：优先 DOI，其次标题 + 年份。"""
        if self.doi:
            return ("doi", self.doi.lower())
        return ("title", f"{_flat(self.title).lower()}|{self.year or ''}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "authors": list(self.authors),
            "year": self.year,
            "title": self.title,
            "journal": self.journal,
            "doi": self.doi,
            "url": self.url,
            "origin": self.origin,
            "origin_label": ORIGIN_LABEL[self.origin],
            "verified": self.verified,
            "label": self.label,
            "extra": dict(self.extra),
        }


def parse(raw: Mapping[str, Any] | None, *, origin: str = "") -> SourceMetadata:
    """校验并规范化一份元数据。空元数据是合法的（返回空对象）。"""
    if raw is None:
        return SourceMetadata(origin=_origin(origin))
    if not isinstance(raw, Mapping):
        raise BibliographyError("文献元数据必须是对象。")

    names = raw.get("authors") or ()
    if isinstance(names, str):
        # 允许「张三; 李四」这种写法，但只按分号/顿号切，不按逗号——
        # 「Smith, J.」里的逗号是姓与名的分隔，不是作者分隔。
        names = [part for part in re.split(r"[;；、]", names)]
    if not isinstance(names, (list, tuple)):
        raise BibliographyError("作者必须是列表或分号分隔的字符串。")
    authors: list[str] = []
    for name in names:
        text = str(name or "").strip()
        if not text:
            continue
        if len(text) > MAX_AUTHOR_CHARS:
            raise BibliographyError(f"单个作者名最多 {MAX_AUTHOR_CHARS} 字。")
        authors.append(text)
    if len(authors) > MAX_AUTHORS:
        raise BibliographyError(f"作者最多 {MAX_AUTHORS} 位。")

    year = _parse_year(raw.get("year"))
    title = _text(raw.get("title"), MAX_TITLE_CHARS, "标题")
    journal = _text(raw.get("journal"), MAX_JOURNAL_CHARS, "期刊/出版物")
    doi = _parse_doi(raw.get("doi"))
    url = _parse_url(raw.get("url"))

    extra: list[tuple[str, str]] = []
    for key, value in sorted(dict(raw.get("extra") or {}).items()):
        text = str(value or "").strip()
        if text:
            extra.append((str(key)[:40], text[:200]))

    return SourceMetadata(
        authors=tuple(authors),
        year=year,
        title=title,
        journal=journal,
        doi=doi,
        url=url,
        origin=_origin(origin or str(raw.get("origin") or "")),
        extra=tuple(extra),
    )


def _origin(value: str) -> str:
    text = str(value or "").strip().lower()
    if text in ORIGINS:
        return text
    # 没说明来源的元数据一律按「模型补充」处理：这是最保守的假设，
    # 也不会让一条没人认领的 DOI 看起来像是核过的。
    return ORIGIN_MODEL


def _parse_year(raw: Any) -> int | None:
    if raw in (None, "", 0):
        return None
    text = str(raw).strip()
    if not _YEAR.match(text):
        raise BibliographyError(f"年份必须是 4 位数字，收到「{text}」。")
    year = int(text)
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise BibliographyError(f"年份 {year} 不在 {MIN_YEAR}~{MAX_YEAR} 之间，请检查。")
    return year


def _parse_doi(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.I).strip()
    if not _DOI.match(text):
        raise BibliographyError(
            f"DOI 格式不对（应以 10. 开头，形如 10.1016/j.xxx.2021.01.003），收到「{text}」。"
        )
    return text


def _parse_url(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) > MAX_URL_CHARS:
        raise BibliographyError(f"链接最多 {MAX_URL_CHARS} 字。")
    if not _URL.match(text):
        raise BibliographyError(f"链接必须以 http:// 或 https:// 开头，收到「{text[:60]}」。")
    return text


def _text(raw: Any, limit: int, name: str) -> str:
    text = str(raw or "").strip()
    if len(text) > limit:
        raise BibliographyError(f"{name}最多 {limit} 字。")
    return text


def _flat(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", str(text or "")).split())


def merge(items: list[SourceMetadata]) -> list[SourceMetadata]:
    """按去重键合并，保留先出现的那条；后来的只补空字段。

    「后到先得」不行：先到的那条可能已经带着用户填的年份，后到的模型
    又把年份换成它猜的，用户的输入就被悄悄覆盖了。
    """
    kept: dict[tuple[str, str], int] = {}
    result: list[SourceMetadata] = []
    for item in items:
        key = item.dedupe_key
        if key not in kept:
            kept[key] = len(result)
            result.append(item)
            continue
        index = kept[key]
        base = result[index]
        result[index] = SourceMetadata(
            authors=base.authors or item.authors,
            year=base.year if base.year is not None else item.year,
            title=base.title or item.title,
            journal=base.journal or item.journal,
            doi=base.doi or item.doi,
            url=base.url or item.url,
            origin=base.origin,
            extra=base.extra or item.extra,
        )
    return result


def render_list(items: list[SourceMetadata], *, limit: int = 20) -> str:
    """渲染成参考文献列表。带 `[未核实]` 标记的永远进不了「已核验」的口气里。"""
    lines: list[str] = []
    for index, item in enumerate(items[:limit], start=1):
        flag = "" if item.verified else "（元数据未核实）"
        lines.append(f"[{index}] {item.label}{flag}")
    if len(items) > limit:
        lines.append(f"……共 {len(items)} 条，仅列出前 {limit} 条。")
    return "\n".join(lines)


__all__ = [
    "BibliographyError",
    "MAX_YEAR",
    "MIN_YEAR",
    "ORIGIN_EXTRACTED",
    "ORIGIN_LABEL",
    "ORIGIN_MODEL",
    "ORIGIN_USER",
    "ORIGINS",
    "SourceMetadata",
    "merge",
    "parse",
    "render_list",
]
