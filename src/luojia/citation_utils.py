"""引用编号与拒答识别的纯文本工具（Phase 4.3.2-D 抽取）。

为什么单独成模块
----------------
这几个函数本身只用 ``re``，原本住在 ``rag.py`` 里；但 ``rag.py`` 顶层
import ``luojia.db``，被 agent/ 包的 AST 尺子（test_agent_safety.py 的
BANNED_IMPORT_PREFIXES）与运行期 sys.modules 探针双重挡住。而 Phase 4.3.2-D
的 StudyAgent 主循环必须复用**同一套**引用规范与拒答识别 —— 任务书 §6
明令「不得另发明一套」：两套正则迟早漂移，界面上的引用行为就会和 Agent
行为悄悄分叉。

处理方式与 ``luojia/toolargs.py`` 先例完全一致：实现**逐字**搬到本纯模块，
``rag.py`` 顶部 import 即 re-export，旧导入路径（``luojia.rag.
_normalize_citation_marks`` 等）与行为逐字节不变。

铁律：本模块必须永远保持纯函数 —— 不得 import 数据库、检索、模型 SDK。
一旦有人往这里加依赖，agent 层的整条安全链路就废了。
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------- 拒答识别
_REFUSAL_PATTERNS = (
    "根据现有资料无法回答",
    "依据现有资料无法回答",
    "资料不足以回答",
    "资料中没有",
    "资料中未提及",
    "现有资料中没有",
    "无法根据资料",
    "没有找到相关信息",
    "无法回答这个问题",
)


def looks_like_refusal(text: str) -> bool:
    """粗略判断模型是否在说"资料不够"。

    只检查**开头部分**：模型可能回答完再补一句"资料有限"，那是正常回答。
    真正拒答的特征是开门见山地说无法回答。
    """
    # Quoted examples of a refusal are not themselves a refusal. A supported
    # answer followed by a limitation is partial, rather than a full refusal.
    clean = re.sub(r'“[^”]*”|「[^」]*」|"[^"\n]*"', '', (text or '').strip())
    head = clean[:120]
    if not head:
        return False
    positions = [head.find(p) for p in _REFUSAL_PATTERNS if p in head]
    if not positions:
        return False
    marker = re.search(r'\[S[1-9]\d*\]', head)
    prefix = head[:min(positions)]
    # A bare source marker is not an answer. Retain refusal unless a complete,
    # substantive cited statement precedes the limitation.
    supported_prefix = (marker is not None and marker.start() < min(positions)
                        and len(re.findall(r'[\u4e00-\u9fff]', prefix)) >= 6
                        and re.search(r'[。！？.!?]', prefix) is not None)
    return not supported_prefix


def classify_answer(text: str) -> str:
    """Keep full refusal separate from supported answers with limitations."""
    if not (text or '').strip():
        return 'no_answer'
    if looks_like_refusal(text):
        return 'refused'
    clean = re.sub(r'“[^”]*”|「[^」]*」|"[^"\n]*"', '', text)
    return 'partial' if any(p in clean for p in _REFUSAL_PATTERNS) else 'answered'


# ---------------------------------------------------------------- 引用处理
CITE_RE = re.compile(r"\[S(\d+)\]")


def normalize_citation_marks(text: str, count: int) -> str:
    """丢掉指向不存在片段的编号，避免界面里出现空引用。"""
    def repl(m: re.Match) -> str:
        n = int(m.group(1))
        return m.group(0) if 1 <= n <= count else ""

    return CITE_RE.sub(repl, text)


def has_any_citation(text: str) -> bool:
    return bool(CITE_RE.search(text))


def used_citation_indexes(text: str) -> list[int]:
    """回答中实际引用了哪些编号（供界面高亮或折叠未引用项）。"""
    return sorted({int(m.group(1)) for m in CITE_RE.finditer(text)})
