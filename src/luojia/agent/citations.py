"""一次任务的全局引用登记（Phase 4.3.2-D 任务书 §6）。

两层编号，职责不同，不许混用
--------------------------
* ``c1 / c2 / …``：**工具层片段句柄**（``ToolContext.refs`` 白名单），
  只在 search_knowledge → get_source_details 之间流转，任务内有效，
  由 tool_handlers 分配，本模块不碰；
* ``[S1] / [S2] / …``：**最终答案的来源编号**，写进回答正文、进
  ``messages.citations_json``、在界面上可展开核对。

RunCitationRegistry 管的是第二层。一次任务（一次 ``run_task``）恰好
一个实例，与 ToolContext 同生命周期：

* **全局连续编号**：多轮检索各自返回 c#，登记后按 chunk_uid 去重、
  按首次出现顺序编 S#，所以正文里最多出现 [S1]..[S{count}]，
  不会出现空洞或跳号 —— ``_normalize_citation_marks(answer, count)``
  的 count 参数就是靠这个连续性才有意义；
* **按 chunk_uid 去重**：同一片段在多轮检索里反复命中只登记一次，
  后续 register 返回已有的 S#；
* 引用文本的规范与使用检查**复用** ``luojia.citation_utils``（与
  现有 RAG、界面完全同一套正则，任务书 §6「不得另发明一套」）。

输出 dict 与 ``luojia.rag.Citation.to_dict()`` 形状逐字段一致
（本模块在 agent/ 包内，受 AST 尺子约束不能 import rag；形状对齐由
测试逐字段钉死，rag.Citation.from_dict 可直接还原）。
"""

from __future__ import annotations

from typing import Any, Mapping

from luojia.citation_utils import (
    has_any_citation,
    normalize_citation_marks,
    used_citation_indexes,
)


class RunCitationRegistry:
    """一次 AgentRun 的 S# 引用登记表。纯内存、纯函数式，无外部依赖。"""

    def __init__(self) -> None:
        # chunk_uid → S#（去重键）。空 chunk_uid 不进此表（无法去重，见 register）。
        self._index_by_uid: dict[str, int] = {}
        # S# → 引用记录（Citation.to_dict 形状）。list 下标 i 存 S{i+1}，保证连续。
        self._entries: list[dict[str, Any]] = []
        # S# → 工具层片段句柄 c#（仅用于 render_context 里给模型看对应关系；
        # 不进 entries()/finalize() 输出——落库形状永远是 Citation.to_dict 九字段）。
        self._ref_by_index: dict[int, str] = {}

    # ------------------------------------------------------------------ 登记
    def register(self, record: Mapping[str, Any], *, ref: str = "") -> int:
        """登记一条命中来源，返回它的 S#（已登记过则返回既有编号）。

        ``record`` 需要的字段与工具层对齐：``chunk_uid`` / ``course_name`` /
        ``filename`` / ``locator`` / ``page_no`` / ``document_id`` / ``score`` /
        ``excerpt``。缺失字段按 rag.Citation.from_dict 同款兜底（空串/0），
        **不伪造**：没有 locator 就是空串，界面自己决定怎么显示。

        ``ref`` 是该片段在工具层的句柄（``c3`` 这类）。提供时记入内部映射，
        ``render_context()`` 头部显示 ``(ref c3)``，让最终综合请求里的模型
        能把正文 [S#] 与它检索时见过的 c# 对上（跨轮 ref 稳定 = chunk_uid
        去重，同一句柄两次登记返回同一 S#）。去重复用时若早前没带 ref、
        这次带了，**补记**早前那条的映射，不让对应关系静默缺失。

        ``chunk_uid`` 缺失时**无法去重**，仍然登记（宁可多一条引用，也不
        能在正文里出现无处核对的编号），但同一条重复检索会拿到两个 S# ——
        现有检索链路的 chunk_uid 恒非空，这只是防御分支。
        """
        chunk_uid = str(record.get("chunk_uid") or "")
        if chunk_uid:
            existing = self._index_by_uid.get(chunk_uid)
            if existing is not None:
                if ref and not self._ref_by_index.get(existing):
                    self._ref_by_index[existing] = ref
                return existing
        index = len(self._entries) + 1
        page_no_raw = record.get("page_no")
        entry = {
            "index": index,
            "course_name": str(record.get("course_name") or ""),
            "filename": str(record.get("filename") or ""),
            "locator": str(record.get("locator") or ""),
            "score": float(record.get("score") or 0.0),
            "document_id": int(record.get("document_id") or 0),
            "chunk_uid": chunk_uid,
            "page_no": int(page_no_raw) if page_no_raw else None,
            "excerpt": str(record.get("excerpt") or ""),
        }
        self._entries.append(entry)
        if chunk_uid:
            self._index_by_uid[chunk_uid] = index
        if ref:
            self._ref_by_index[index] = str(ref)
        return index

    # ------------------------------------------------------------------ 查询
    @property
    def count(self) -> int:
        return len(self._entries)

    def entries(self) -> list[dict[str, Any]]:
        """全部引用记录（to_dict 形状快照；返回拷贝防调用方改内部状态）。"""
        return [dict(e) for e in self._entries]

    def index_for_uid(self, chunk_uid: str) -> int | None:
        return self._index_by_uid.get(chunk_uid)

    # ------------------------------------------------------------------ 最终答案用
    def render_context(self) -> str:
        """把已登记来源拼成最终综合请求的上下文块（带 [S#] 标号）。

        与 ``RagPipeline`` 的 ``_build_context`` 同款思路但编号是全局 S#：
        模型在**这里**看到 [S1]，正文里引用 [S1]，两端永远对得上。
        摘录取登记时的 excerpt（即模型检索时实际见过的文本，不另取全量
        原文——最终回答只应基于它真正读过的内容）。
        """
        blocks: list[str] = []
        for entry in self._entries:
            head = f"[S{entry['index']}] {entry['course_name'] or '未知课程'} · {entry['filename']}"
            if entry["locator"]:
                head += f" · {entry['locator']}"
            ref = self._ref_by_index.get(entry["index"])
            if ref:
                head += f"（ref {ref}）"
            body = entry["excerpt"] or "（无摘录）"
            blocks.append(f"{head}\n{body}")
        return "\n\n---\n\n".join(blocks)

    def index_for_ref(self, ref: str) -> int | None:
        """工具层句柄 c# → S#（runner 记录 trace 与排查用；未登记返回 None）。"""
        for index, value in self._ref_by_index.items():
            if value == ref:
                return index
        return None

    # ------------------------------------------------- 轮末增量映射（4.3.2-D.1 任务二）
    def mapping_lines(self, *, since: int = 0) -> str:
        """S#↔c# 紧凑映射行：``[S#] 课程 · 文件名 · 定位（ref c#）``，**不含摘录**。

        与 ``render_context()`` 的分工：那份是最终综合请求的完整登记表
        （带 excerpt，是「只依据见过的资料作答」的作答依据）；这份是给
        模型**随时主动结束**时用的最小对应关系 —— 模型在检索轮里已经
        在 tool 消息里见过摘录，轮末只需要知道编号，不需要再看一遍正文，
        所以刻意不带 excerpt，避免重复 Token 消耗（任务书 §任务二-6）。

        ``since`` 是「调用方已见过的条目数」：只输出 ``_entries[since:]``
        的新增条目，多轮检索天然增量、旧条目不重复出现。``since`` 越界
        返回空串（不抛错 —— 调用方是 runner 的轮末钩子，空串=本轮不注入）。
        """
        since = max(0, int(since))
        lines: list[str] = []
        for entry in self._entries[since:]:
            head = f"[S{entry['index']}] {entry['course_name'] or '未知课程'} · {entry['filename']}"
            if entry["locator"]:
                head += f" · {entry['locator']}"
            ref = self._ref_by_index.get(entry["index"])
            if ref:
                head += f"（ref {ref}）"
            lines.append(head)
        return "\n".join(lines)

    def finalize(self, answer: str) -> tuple[str, list[dict[str, Any]]]:
        """收尾回答：规范编号 + 只保留被实际引用的条目。

        返回 ``(规范后的回答, 引用的 Citation dict 列表)``：

        1. ``normalize_citation_marks`` 丢掉指向不存在编号的 [Sx]
           （与现有 RAG 同一个函数，行为逐字节一致）；
        2. 只把正文**实际引用到**的编号写进 citations —— 现有界面按
           ``used_citation_indexes`` 折叠未引用项，Agent 路径直接落库
           过滤后的集合，语义相同且 citations_json 更干净。
        """
        answer = normalize_citation_marks(answer, self.count)
        marks = used_citation_indexes(answer)
        if not marks:
            # 无引用（含拒答）：citations 清空，对齐现有 RAG 的拒答清理逻辑。
            return answer, []
        used = set(marks)
        citations = [dict(e) for e in self._entries if e["index"] in used]
        return answer, citations

    def has_citation(self, answer: str) -> bool:
        return has_any_citation(answer)
