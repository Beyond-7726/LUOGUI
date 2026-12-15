"""任务级「概念 / 共现」证据抽取（Phase 4.4-C，C1/C2 的机械底座）。

为什么必须有这一层
------------------
C1 要求「概念必须有检索资料支持」，C2 要求「关系的支持引用可追溯」。
如果只改提示词，模型完全可以凭常识列出「指针、内存地址、链表、节点」，
再挂上看起来合理的 [S#] —— 编号是真的，概念却不是从资料里来的，引用
纪律就成了装饰。所以这里做**抽取式**而不是生成式：从本次
``search_knowledge`` 返回的片段原文里机械地取字面子串，每个术语都带着
「出现在哪几个 ref」的清单。模型可用的术语集合 = 这张表 + 摘录里肉眼
可见的词；表外的词一律不得声称来自资料。

口径（一个数都不造，字段名不许承诺做不到的事）
------------------------------------------------
* ``passages``：该术语出现在**几个命中片段**里（= ``len(refs)``，纯计数）；
* ``support``：**去除已识别重复之后**的支持片段数（= ``len(dedup_refs)``）。
  这里的「去重」是**片段级**的：只把「同一份文件的同一片段」与「正文逐字
  相同的副本」折叠掉，**没有做文档级去重** —— 同一份文件的不同段落仍然
  各算一次。所以 ``support`` **不是「独立文档来源数」**，也不能读成置信度；
  它只回答「去重之后还剩几处不同的文本位置在支持这个词」；
* ``dedup_refs``：去重后保留的代表句柄（每个重复组取首个出现的），
  与 ``refs`` 一起给出，两个数都如实；
* ``folded`` / ``folded_same_text``：被折叠掉的条数，以及其中**来源关系
  未确认**（仅正文逐字相同，见 ``identical_text``）的那部分。后者必须单独
  暴露：它只能说明「内容重复」，**不能说明是同一条来源**；
* ``refs``：真实包含该字面串的片段句柄，按返回顺序（一条都不删）；
* ``courses``：这些片段所属课程（去重、按出现顺序）；
* ``co_occurrences.support``：``multi_passage`` / ``single_passage``，指
  **去重后**仍有几处共现，机械分级，同样不是概率。

两种「重复」的来源不同，不能混称（4.4-C 定点复核修正）
----------------------------------------------------
* ``same_source``（``documents.file_hash`` + ``chunk_index`` 相同）：可以
  确认是**同一份文件的同一段内容**。这类重复折叠掉是安全的；
* ``identical_text``（正文逐字相同、哈希/序号不同）：只能确认**内容相同**，
  来源关系**未知**（可能是重复导入，也可能是两本书互相摘录）。它同样不
  构成独立证据（任务书 §六-2），所以也折叠；但任何输出**都不得**把它描述
  成「同一来源」「同一份文件」。

明确**不做**的事（都是「看起来能算、其实不可靠」的）
--------------------------------------------------
1. 不做同义归并（「内存地址」/「指针地址」不合并）：相似名称不代表同一
   概念（任务书 §四-1「特别注意」），归并要靠人判断，机械层只给共现事实；
2. 不做前置/因果推断：文本先后、页码、章节号都不是知识前置关系的证据，
   给出来只会被模型当成依据；
3. 不做近似重复检测：4.4-B 已明确不做，这里也不引入任何相似度阈值；
4. 不碰数据库、不落盘、不缓存：纯函数、一次检索一次计算，任务级临时结果
   （任务书 §八：不要求永久存储知识关系）。

输入契约：``items`` 是 ``search_knowledge`` 的 ``payload["results"]``，
每项至少含 ``ref`` / ``course`` / ``excerpt``。任何字段缺失都按空串处理，
整个函数对畸形输入**不抛异常**（返回 None 或空表）——诊断层不能拖垮检索。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

#: 中文术语候选长度区间。上限 5 是经验值：教材术语多为 2–4 字，5 字偶见
#: （「时间复杂度」），6 字以上基本都是句子片段，抽出来只是噪音。
TERM_MIN = 2
TERM_MAX = 5

#: ASCII 词最短长度（避开 a/an/of 这类，也避开 C/R 这类单字母语言名）。
ASCII_MIN = 3

#: 整词停用（双字及以上虚词 / 指代 / 泛化词）。命中即整条丢弃。
STOP_TERMS = frozenset({
    "我们", "你们", "他们", "它们", "可以", "一个", "一种", "一些", "一直",
    "这个", "那个", "这些", "那些", "这样", "那样", "这种", "那种",
    "如果", "因为", "所以", "但是", "然后", "其中", "以及", "通过", "进行",
    "需要", "时候", "例如", "比如", "如图", "如下", "以上", "以下", "上述",
    "下面", "上面", "前面", "后面", "一般", "通常", "主要", "相关", "不同",
    "相同", "一定", "能够", "应该", "可能", "所有", "任何", "每个", "每个",
    "由于", "因此", "从而", "于是", "并且", "或者", "不是", "没有", "就是",
    "还是", "只是", "什么", "怎么", "怎样", "如何", "同时", "此外", "另外",
    "目前", "现在", "已经", "正在", "非常", "比较", "更加", "最好", "一样",
    "一起", "之后", "之前", "以后", "以前", "这里", "那里", "本身", "之间",
    "作为", "成为", "具有", "存在", "包括", "属于", "对应", "分别", "各自",
    "第一", "第二", "第三", "首先", "其次", "最后", "总之", "综上",
})

#: 首尾字过滤。只收**几乎不可能**构成术语边界的字。
#: 刻意**不**收 `对/从/到/有/无/不/中/上/下/前/后/时/个/些/种` ——
#: 它们能构成真术语（对象、从属、有序表、无序表、不变式、中断、上下文、
#: 下标、前缀、后缀、时间复杂度、个数、索引）。
STOP_EDGE = frozenset(
    "的了是在和与或及而就也都被把为以于之等又并则若即所其此该每各某何"
    "呢吗吧啊么们"
)

#: 术语**内部**不可能出现的字（除「目的」「标的」等极少数，宁可漏判）。
STOP_INNER = frozenset("的了是在")

#: 高频**纯谓语动词**（几乎不单独作名词），术语不得以它们开头。
#:
#: 实测必要性：不加这张表时「指向」「存放」「访问内存」的 support 与
#: 「指针」相同，会把真术语挤出前 12 条（2026-11-24 实测：一句
#: 「指针存放内存地址」就产出三个动词候选）。刻意**不收**可兼名词的
#: 动词 —— 存储/控制/管理/处理/计算/设计/分析/排序/遍历/查找/插入/删除
#: 都能构成真术语（存储管理、排序算法），收进来就是误杀。
VERB_STOP = frozenset({
    "指向", "存放", "访问", "调用", "返回", "修改", "执行", "产生", "导致",
    "影响", "决定", "属于", "存在", "具有", "构成", "组成", "分为", "等于",
    "包括", "包含", "称为", "表示", "说明", "指定", "确定", "获取", "得到",
    "给出", "设置", "添加", "又称", "俗称", "简称", "简称", "例如", "比如",
})

#: ASCII 噪音词：文档/排版/协议类，出现频率高但无知识含量。
ASCII_STOP = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "not", "you", "all", "can", "has", "have", "but", "its", "his", "her",
    "http", "https", "www", "com", "net", "org", "pdf", "doc", "docx",
    "page", "pages", "figure", "fig", "table", "chapter", "section", "note",
    "example", "using", "used", "one", "two", "see", "also", "may", "must",
})

_ASCII_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#]*")


# --------------------------------------------------------------------- 文本处理
def _is_cjk(ch: str) -> bool:
    return "\u3400" <= ch <= "\u4dbf" or "\u4e00" <= ch <= "\u9fff"


def _mask(text: str) -> str:
    """把非「术语字符」替换成 ``\\x00``（**长度不变**，便于左右邻统计）。

    术语字符 = 汉字 / ASCII 字母数字 / ``_+#``（``C++``/``C#``/``float32``）。
    保留长度是为了让 ``find`` 得到的下标能直接映射回掩码串取邻字符。
    """
    out: list[str] = []
    for ch in text:
        if _is_cjk(ch) or ch.isalnum() and ch.isascii() or ch in "_+#":
            out.append(ch)
        else:
            out.append("\x00")
    return "".join(out)


def _blocks(masked: str) -> list[tuple[int, str]]:
    """切出连续块 ``[(start, block), ...]``（块间以 ``\\x00`` 分隔）。"""
    blocks: list[tuple[int, str]] = []
    start = 0
    for i, ch in enumerate(masked + "\x00"):
        if ch == "\x00":
            if i > start:
                blocks.append((start, masked[start:i]))
            start = i + 1
    return blocks


def _bad_term(term: str) -> bool:
    """术语过滤（与上下文无关的那部分，逐条对应模块 docstring 的口径）。

    四条硬规则，全部是「字面串形态」判定，不做词性标注：
    整词停用 / 内部虚词 / 首尾虚词 / 以停用词或纯谓语动词开头。
    后两条专治实测中最高频的两类噪音：介词短语（「通过指针」「关于内存」）
    与动宾短语（「指向链表」「存放地址」）。
    """
    if not term:
        return True
    if term.isdigit():
        return True
    if len(set(term)) == 1:      # 「哈哈哈」「啊啊啊」
        return True
    if term in STOP_TERMS or term in VERB_STOP:
        return True
    if any(ch in STOP_INNER for ch in term):
        return True
    if term[0] in STOP_EDGE or term[-1] in STOP_EDGE:
        return True
    if len(term) > 2:
        head, tail = term[:2], term[-2:]
        if head in STOP_TERMS or head in VERB_STOP:
            return True
        # 尾字同样要查谓语：「指针存放」「指针指向」的 support 与「指针」相同，
        # 不拦的话同支持层消歧会把「指针」当子串丢掉 —— 2026-11-24 实测踩过。
        if tail in STOP_TERMS or tail in VERB_STOP:
            return True
    return False


def _candidates(text: str) -> Iterable[tuple[str, str]]:
    """产出 ``(归一化键, 展示形)``。中文按 2–5 字全子串，ASCII 按整词。"""
    masked = _mask(text)
    for _start, block in _blocks(masked):
        if not block:
            continue
        # ASCII 词：整块里逐个匹配（同一块可能混排，如 "C语言与malloc"）
        for m in _ASCII_RE.finditer(block):
            word = m.group(0)
            if len(word) < ASCII_MIN:
                continue
            low = word.lower()
            if low in ASCII_STOP or low.isdigit():
                continue
            yield low, word
        # 中文子串：只取全汉字的连续窗口
        n = len(block)
        for i in range(n):
            if not _is_cjk(block[i]):
                continue
            for length in range(TERM_MIN, TERM_MAX + 1):
                j = i + length
                if j > n:
                    break
                window = block[i:j]
                if not all(_is_cjk(ch) for ch in window):
                    break          # 遇到 ASCII 就停，避免跨类拼接
                if _bad_term(window):
                    continue
                yield window, window


def _neighbours(
    masked: str, term: str, *, limit: int = 64
) -> tuple[int, set[str], set[str]]:
    """返回 ``(左右邻去重字符数, 左邻集合, 右邻集合)``。

    左邻/右邻集合用于两条判定：

    * **variety**（邻接多样性）：真实术语的左右搭配多样（「指针」可接
      变量/域/类型/运算…），句子碎片的搭配往往固定。这是无监督术语抽取
      的经典启发式，不是相似度打分；
    * **碎片检测**：若「左邻字 + 术语首字」或「术语尾字 + 右邻字」正好
      构成停用词/谓语动词，说明这个字面串是那句话切出来的中间产物
      （「访问内存」→「问内存」、「通过指针」→「过指针」），丢弃。
    """
    left: set[str] = set()
    right: set[str] = set()
    pos = masked.find(term)
    hits = 0
    while pos >= 0 and hits < limit:
        hits += 1
        if pos > 0 and masked[pos - 1] != "\x00":
            left.add(masked[pos - 1])
        end = pos + len(term)
        if end < len(masked) and masked[end] != "\x00":
            right.add(masked[end])
        pos = masked.find(term, pos + 1)
    return len(left) + len(right), left, right


def _is_fragment(term: str, lefts: set[str], rights: set[str]) -> bool:
    """字面串是不是长词的中间片段（左/右邻拼出一个虚词或谓语）。"""
    words = STOP_TERMS | VERB_STOP
    head, tail = term[0], term[-1]
    for ch in lefts:
        if ch + head in words:
            return True
    for ch in rights:
        if tail + ch in words:
            return True
    return False


# --------------------------------------------------------------------- 概念抽取
def extract_concepts(
    items: Sequence[Mapping[str, Any]],
    *,
    min_support: int = 2,
    limit: int = 12,
    same_source: Mapping[str, str] | None = None,
    identical_text: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """从片段里抽取术语候选，每个都带真实的出现位置。

    ``min_support`` 默认 **2**：只出现在一个片段里的字面串，与任意子串无法
    区分（240 字片段能产出上百个），交给它只会给模型一串噪音。单片段
    场景下模型本来就能直接读摘录，不需要这张表 —— 这条限制记在开发日志
    「已知限制 L1」，不是遗漏。

    ``same_source`` / ``identical_text``
        两种重复来源必须分开传，因为它们的**确定性不同**：

        * ``same_source``：4.4-B 的 ``same_source_as`` 映射
          ``{后出现的 ref: 首个 ref}``，依据是 ``(file_hash, chunk_index)``
          相同 ⇒ 同一份文件的同一段内容，**来源已确认**；
        * ``identical_text``：4.4-B 的 ``identical_text_as`` 映射，依据只是
          正文 ``strip()`` 后逐字相等 ⇒ 只能确认**内容重复**，来源关系未知。

        两者都折叠成一次支持（任务书 §六-2「不将重复资料当成独立证据」），
        但输出里分别计数（``folded`` / ``folded_same_text``），并且任何文案
        都不许把后者说成「同一来源」。``refs`` 仍保留全部真实句柄，折叠后的
        代表句柄放在 ``dedup_refs``，两个数都如实给出。
    """
    texts: list[tuple[str, str, str, str]] = []   # (ref, course, masked, raw)
    for item in items:
        if not isinstance(item, Mapping):
            continue
        ref = str(item.get("ref") or "")
        if not ref:
            continue
        raw = str(item.get("excerpt") or "")
        if not raw.strip():
            continue
        texts.append((ref, str(item.get("course") or ""), _mask(raw), raw))
    if len(texts) < max(2, int(min_support)):
        return []

    # 折叠依据：先登记「来源未确认」的，再用「来源已确认」的覆盖同名键
    # （两份映射理论上互不重叠，重叠时以更确定的 same_source 为准）。
    head_of: dict[str, str] = {}
    basis_of: dict[str, str] = {}
    for ref, head in (identical_text or {}).items():
        head_of[str(ref)] = str(head)
        basis_of[str(ref)] = "same_text"
    for ref, head in (same_source or {}).items():
        head_of[str(ref)] = str(head)
        basis_of[str(ref)] = "same_file"

    def unit(ref: str) -> str:
        """折叠键：追到链首（映射是单层的，一步足够；防御性再追一层）。"""
        head = head_of.get(ref, ref)
        return head_of.get(head, head)

    support: dict[str, set[str]] = {}
    surface: dict[str, str] = {}
    for ref, _course, masked, _raw in texts:
        seen: set[str] = set()
        for key, shown in _candidates(masked):
            if key in seen:
                continue
            seen.add(key)
            if key not in surface:
                surface[key] = shown
        for key in seen:
            support.setdefault(key, set()).add(ref)

    scored: list[tuple[str, int, int]] = []
    for key, refs in support.items():
        units = {unit(r) for r in refs}
        if len(units) < int(min_support):
            continue
        # ASCII 词是正则整词匹配出来的，不存在中文滑动窗口那类碎片问题；
        # 它两侧往往都是空白/标点，邻接多样性恒为 0，套用中文的门槛会
        # 把所有英文术语误杀（M3 变异前实测：MALLOC/malloc 全被丢掉）。
        if key.isascii():
            scored.append((key, len(units), 4))
            continue
        variety = 0
        fragment = False
        for _ref, _course, masked, _raw in texts:
            # 术语键对 ASCII 已归一成小写，邻接统计必须在小写化文本上做，
            # 否则 ``MALLOC`` 里的 ``malloc`` 找不到位置、variety 恒为 0。
            value, lefts, rights = _neighbours(masked.lower(), key)
            variety += value
            if not fragment and _is_fragment(key, lefts, rights):
                fragment = True
        if fragment or variety < 2:
            continue
        scored.append((key, len(units), variety))

    # 支持片段数 → 邻接多样性 → 长度（长词更具体）→ 字典序（保证稳定）。
    scored.sort(key=lambda kv: (-kv[1], -kv[2], -len(kv[0]), kv[0]))

    # **同支持层的子串消歧**：两个字面串的 support 完全相同，说明它们在所有
    # 片段里都同时出现 —— 短的那个一定是长的那个的连续子串（「内存地址」
    # 与「存地」「内存地」「地址」实测就是这种关系），留着只是给模型看噪音。
    # 只在**同 support 内**做，跨层不动：「指针」(3) 与「指针域」(2) 都被保留。
    # 代价如实记录：同层里更通用的短词会被更具体的长词吃掉（「链表」与
    # 「单链表」同层时只留「单链表」），这是有意的取舍，不是漏判。
    groups: dict[int, list[tuple[str, int]]] = {}
    for key, count, variety in scored:
        groups.setdefault(count, []).append((key, variety))
    selected: list[str] = []
    for count in sorted(groups, reverse=True):
        chosen: list[str] = []
        # **长度优先**再比邻接多样性：同层内先收长串，短串才会被
        # 「是已选词的子串」这条跳掉。反过来（多样性优先）会让
        # 「内存」先入、「内存地址」后入，两个都留下 —— 2026-11-24 实测踩过。
        for key, _variety in sorted(
            groups[count], key=lambda kv: (-len(kv[0]), -kv[1], kv[0])
        ):
            if any(key != s and key in s for s in chosen):
                continue
            chosen.append(key)
        selected.extend(chosen)

    order = {t[0]: i for i, t in enumerate(texts)}
    selected = selected[: int(limit)]

    out: list[dict[str, Any]] = []
    for key in selected:
        refs = sorted(support[key], key=lambda r: order.get(r, 10**6))
        # 去重后的代表句柄：每个折叠组只留首个出现的 ref。
        # 折叠条数分两种来源计数 —— 后者（正文相同但来源未知）不能叫「同源」。
        dedup_refs: list[str] = []
        seen_units: set[str] = set()
        folded = 0
        folded_same_text = 0
        for ref in refs:
            u = unit(ref)
            if u in seen_units:
                folded += 1
                if basis_of.get(ref) == "same_text":
                    folded_same_text += 1
                continue
            seen_units.add(u)
            dedup_refs.append(ref)
        courses: list[str] = []
        for ref in refs:
            course = next((t[1] for t in texts if t[0] == ref), "")
            if course and course not in courses:
                courses.append(course)
        out.append(
            {
                "term": surface.get(key, key),
                "refs": refs,
                "dedup_refs": dedup_refs,
                "support": len(dedup_refs),
                "passages": len(refs),
                "folded": folded,
                "folded_same_text": folded_same_text,
                "courses": courses,
            }
        )
    return out


# --------------------------------------------------------------------- 共现关系
def co_occurrences(
    concepts: Sequence[Mapping[str, Any]],
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """概念对的**共现**事实（同一片段里两个术语都出现过）。

    只报事实，不给关系类型：共现既可能是「理论↔应用」，也可能是「差异」，
    甚至可能是同义反复。关系类型由模型判断并标注证据等级，机械层不猜。

    共现按**去重后的片段**判定（``dedup_refs`` 而不是 ``refs``）：同一段话的两份
    副本不算两次共现，否则「重复导入」会被读成「两处都这么讲」。注意这只否定了
    「两处」，并没有断言两份副本来自同一来源（来源关系可能未知）。
    """
    pairs: list[dict[str, Any]] = []
    n = len(concepts)
    for i in range(n):
        a = concepts[i]
        a_refs = set(a.get("dedup_refs") or a.get("refs") or [])
        a_term = str(a.get("term") or "")
        if not a_term or not a_refs:
            continue
        for j in range(i + 1, n):
            b = concepts[j]
            b_refs = set(b.get("dedup_refs") or b.get("refs") or [])
            b_term = str(b.get("term") or "")
            if not b_term:
                continue
            shared = [
                r for r in (a.get("dedup_refs") or []) if r in b_refs
            ]
            if not shared:
                continue
            courses: list[str] = []
            for course in [*(a.get("courses") or []), *(b.get("courses") or [])]:
                if course and course not in courses:
                    courses.append(course)
            pairs.append(
                {
                    "a": a_term,
                    "b": b_term,
                    "refs": shared,
                    "courses": courses,
                    "cross_course": len(courses) >= 2,
                    # 支持片段完全相同 ⇒ 这两个词很可能只是同一处的两种写法，
                    # 不能据此断言概念等价（交给提示词与模型的判断，不合并）。
                    "identical_support": a_refs == b_refs,
                    "support": "multi_passage" if len(shared) >= 2 else "single_passage",
                }
            )
    pairs.sort(
        key=lambda p: (
            -len(p["refs"]),
            not p["cross_course"],
            bool(p["identical_support"]),
            str(p["a"]),
            str(p["b"]),
        )
    )
    return pairs[: int(limit)]


# --------------------------------------------------------------------- 组装
EVIDENCE_NOTE = (
    "以上 concepts 是从**本次返回片段原文里机械抽取的字面术语**（每个都标了"
    "出现它的 ref），不是模型归纳，也不是知识点清单，更不是置信度打分。"
    "passages 是命中片段数；support 是**去除已识别重复之后**的支持片段数"
    "（同一份文件的同一片段、以及正文逐字相同的副本各只算一次）。两点必须注意："
    "① 去重只做到**片段级**，同一份文件的不同段落仍各算一次，所以 support "
    "**不是「独立文档来源数」**；② support 里若含 folded_same_text>0，说明有"
    "「正文完全相同但来源关系未知」的副本被折掉了 —— 那只能说明内容重复，"
    "**不能说明它们出自同一份文件**。co_occurrences 只表示两个术语在同一处"
    "（去重后）出现过，**不表示**因果、前置或等价；cross_course=true 只说明"
    "证据分布在两门以上课程，identical_support=true 说明两者的去重后支持集合"
    "完全相同（很可能是同一处的不同写法，不能据此断言概念等价）。"
    "此表之外的术语不得声称来自资料；表内术语也只是候选，与问题无关的忽略。"
)


def build_evidence_map(
    items: Sequence[Mapping[str, Any]],
    *,
    limit_concepts: int = 12,
    limit_pairs: int = 8,
    same_source: Mapping[str, str] | None = None,
    identical_text: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """组装 ``evidence_map``；无可用结果时返回 ``None``（调用方不加该键）。

    返回 None 的两种情况都是**如实**的：片段少于 2 条（无法形成「复现」），
    或抽不出任何达到支持门槛的术语。此时让老调用方读不到新键，向后兼容。

    ``same_source`` / ``identical_text`` 透传给 :func:`extract_concepts`：
    两类重复都折叠成一次支持，但**确定性不同**（前者来源已确认，后者只确认
    内容相同）。折叠后 ``support`` 是**去重后的支持片段数**，``passages`` 是
    命中片段数；两者不等只说明这批证据里有重复，**不能**据此声称它们是
    同一来源，也不能把 ``support`` 读成独立文档数（未做文档级去重）。
    顶层 ``dedup`` 给出两类折叠的条数与说明，供模型区分证据性质。
    """
    if not isinstance(items, Sequence) or len(items) < 2:
        return None
    concepts = extract_concepts(
        items,
        limit=limit_concepts,
        same_source=same_source,
        identical_text=identical_text,
    )
    if not concepts:
        return None
    # 顶层口径按**命中条数**计（与 ``duplicate_evidence`` 的组数一致），
    # 不按概念累加：同一个重复片段会被多个术语各折叠一次，累加会放大成
    # 「折叠了很多」的假象。概念级的 ``folded`` 才是「这个概念的支持里
    # 折叠了几条」，两者问题不同，都如实给出。
    folded_same_file = len(same_source or {})
    folded_same_text = len(identical_text or {})
    payload: dict[str, Any] = {
        "concepts": concepts,
        "co_occurrences": co_occurrences(concepts, limit=limit_pairs),
    }
    if folded_same_file or folded_same_text:
        payload["dedup"] = {
            "folded_same_file": folded_same_file,
            "folded_same_text": folded_same_text,
            "note": (
                "folded_same_file = 依据「同一份文件的同一片段」折叠掉的条数，"
                "来源已确认；folded_same_text = 依据「正文逐字相同」折叠掉的条数，"
                "**只能确认内容重复、不能确认来源相同**（可能重复导入，也可能互相摘录）。"
                "两类都不构成互相独立的证据，所以只各算一次支持；"
                "但 support 只是「去重后的片段数」，不是独立文档数。"
            ),
        }
    payload["note"] = EVIDENCE_NOTE
    return payload


__all__ = [
    "ASCII_MIN",
    "EVIDENCE_NOTE",
    "TERM_MAX",
    "TERM_MIN",
    "build_evidence_map",
    "co_occurrences",
    "extract_concepts",
]
