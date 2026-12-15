"""工具注册（Phase 5.2 G6 起二十五个，全部是真实实现）。

三道彼此独立的闸（4.3.2-A 立下的，一条都没松）
----------------------------------------------
1. ``handler = not_implemented`` → 就算被调用也只会得到 ``not_implemented``
   错误，结构上不可能返回 ``ok: true``；
2. :meth:`~luojia.agent.registry.ToolRegistry.openai_schemas` 只输出
   ``enabled and implemented`` 的工具 → 没开放的名字根本不在模型的 ``tools`` 里；
3. ``enabled`` 单独可关 → 已实现的工具也能临时下线，而不用动代码。

当前形态
--------
``REGISTRY`` 里二十五个工具**都**同时满足「有真实 handler」+「enabled」+「不是 FORBIDDEN」，
因此 ``openai_schemas()`` 恰好返回 25 条，顺序按 ``ALL_SCHEMAS``：
``list_courses`` → ``search_knowledge`` → ``get_source_details`` → ``search_history``
→ ``list_documents`` → ``get_task_status`` → ``cancel_task``
→ ``get_document_quality`` → ``start_ingest`` → ``move_documents`` → ``tag_documents``
→ ``delete_documents`` → ``discover_relations`` → ``verify_relation`` → ``get_graph_slice``
→ ``plan_learning_path`` → ``explain_concept`` → ``generate_practice`` → ``record_attempt``
→ ``summarize_documents`` → ``compare_sources`` → ``save_research_note``
→ ``list_research_projects`` → ``save_work_outcome`` → ``list_work_outcomes``。
写工具的级别在 ``TOOL_AUTONOMY`` 里声明，由 ``luojia.policy.autonomy`` 裁决。

"没有未实现工具"不等于"闸门失效"：三道闸一条都没松，``not_implemented``
仍然是 handler 缺位时的默认值，``enabled`` 仍然能把已实现的工具单独下线
（``set_enabled(name, False)`` → 既从 ``openai_schemas()`` 消失，
调用也只得到 ``tool_disabled``）。模型能看见的工具集合永远由代码显式决定。

业务实现为什么不在本包内
------------------------
``agent/`` 被 AST 尺子禁止 import ``luojia.repositories`` / ``luojia.db`` /
``luojia.vector_store``（见 ``tests/test_agent_safety.py``）。真实 handler 必须取数，
所以实现放在包外一层 :mod:`luojia.tool_handlers`，在这里**装配**进来：
本包依旧只持有 callable，拿不到任何数据访问能力。
``import luojia.agent`` 也因此不会被拖进 ``sqlite3`` / ``chromadb``
（``tool_handlers`` 顶层只有 typing，取数依赖都在函数体里）。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from luojia.agent.registry import ToolRegistry, ToolSpec, ToolSpecError, not_implemented
from luojia.agent.schemas import ALL_SCHEMAS
from luojia.policy.autonomy import Autonomy
from luojia.tool_handlers import HANDLERS

#: 各工具的实现状态说明，出现在错误信息与界面提示里，方便排查。
IMPLEMENTATION_STATUS: dict[str, str] = {
    "list_courses": "已实现（4.3.2-B1）：CourseRepository.list_all() + 向量库 list_course_ids()",
    "search_knowledge": "已实现（4.3.2-B3）：effective_scope 交集 + Retriever.search_in_scope 唯一入口，阈值/混合/灰区锚定全部沿用现有配置，结果原文进 ref 句柄白名单",
    "get_source_details": "已实现（4.3.2-C）：ref 白名单四连判（先于任何取数）+ ChunkRepository.list_by_document 内存精确匹配 + 三 ID 一致性校验 + resolve_document 只读状态，工具不接收也不返回任何路径（方案 §5.4）",
    "search_history": "已实现（4.3.2-B2）：复用 history_search.is_ready()/search()，索引不可用时返回 ready=false",
    "list_documents": "已实现（5.2 G1.3）：CourseScope 交集（listing 闸门，不要求已建索引）+ DocumentRepository.list_by_course，返回登记信息与质量口径，不含路径",
    "get_task_status": "已实现（5.2 G1.3）：TaskStore.get/list_tasks，步数未知时不输出 done/total（不伪造百分比）",
    "cancel_task": "已实现（5.2 G1.3）：TaskStore.cancel（步骤边界生效），AUTO 级——可撤销、不删资料",
    "get_document_quality": "已实现（5.2 G2）：KMService.document_quality，整份质量 + 逐页结论（逐页从 chunks 实时派生，无新表）；OCR 未启用时如实说明",
    "start_ingest": "已实现（5.2 G2）：KMService.start_ingest → ingest_dispatch（幂等键 ingest-<id>，后台执行，失败可回退）",
    "move_documents": "已实现（5.2 G2）：KMService.move_documents → SpaceFolders，目录名必须已存在，不做自动创建",
    "tag_documents": "已实现（5.2 G2）：KMService.tag_documents → OrganizationRepository.edit_documents（有操作历史，可撤销）",
    "delete_documents": "已实现（5.2 G2）：KMService.delete_documents，整批依赖预检通过才删；CONFIRM 级且按单次调用指纹授权",
    "discover_relations": "已实现（5.2 G3）：DiscoveryService.discover → 主题检索 + 术语重叠配对，每条候选带原文子串摘录与页码；只产候选、不写库",
    "verify_relation": "已实现（5.2 G3）：DiscoveryService.verify → KnowledgeRelations.check（文件哈希/来源段落/摘录三连核），只读",
    "get_graph_slice": "已实现（5.2 G3）：DiscoveryService.graph → domains/discovery/layout 分层布局，坐标在 Python 侧算好，节点不重叠可断言",
    "plan_learning_path": "已实现（5.2 G4）：LearningService.plan → curriculum.decompose 拆概念 + steps_for 排「讲-练-回顾」；零资料时标为 model 并如实说明",
    "explain_concept": "已实现（5.2 G4）：LearningService.explain → domains/learning/sources 逐条核原文子串，核不过整段作废（引用不得放宽）",
    "generate_practice": "已实现（5.2 G4）：LearningService.practice → 有资料走原文挖空、无资料退回自测题；结构校验不合格整份退回",
    "record_attempt": "已实现（5.2 G4）：LearningService.attempt → 确定性判分 + 错题归并 + mastery 快照 + 复习间隔；故意不幂等",
    "summarize_documents": "已实现（5.2 G5）：ResearchService.summarize → ≥2 份资料 + findings 分档（evidenced 必须核过引用）+ 缺口检索复核 + 草稿落项目",
    "compare_sources": "已实现（5.2 G5）：ResearchService.compare → 每份资料的立场并列，分歧不判谁对；同 findings 分档",
    "save_research_note": "已实现（5.2 G5）：ResearchService.save_note → ResearchNotes 版本链，只增不改；用户编辑过的笔记拒绝覆盖",
    "list_research_projects": "已实现（5.2 G5）：ResearchService.projects → 项目 + 资料元数据 + 结论计数 + 成果版本数，只读",
    "save_work_outcome": "已实现（5.2 G6）：CollabService.save_outcome → ≥3 域 + 每条 ref 回库核对 + 空间归属，零 DDL 寄存在 research_projects.meta_json",
    "list_work_outcomes": "已实现（5.2 G6）：CollabService.outcomes/outcome_detail → 成果包列表与逐条可用性（available），只读",
}

#: **写工具名单**（Phase 5.2 G2）。加写工具必须同时改这里与 ``TOOL_AUTONOMY``，
#: 少一处由 ``test_every_write_tool_declares_autonomy`` 拦下。
#: 只读工具不在此表——它们的 ``autonomy`` 是 ``None``，不需要授权。
WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "cancel_task",
        "start_ingest",
        "move_documents",
        "tag_documents",
        "delete_documents",
        # G3：会产生新的分析结果，但一个字节都不写库（候选仍需用户确认才落库）。
        # 放在写名单里是因为「跑一次要花检索与算力」，不是因为它改数据。
        "discover_relations",
        # G4：四个学习工具都会写库（路径 / 讲解 / 题目 / 答题），
        # 写的是**学习记录**而不是用户的资料，且全部可重来，所以都是 AUTO。
        "plan_learning_path",
        "explain_concept",
        "generate_practice",
        "record_attempt",
        # G5：研究项目/结论/草稿都会写库，写的是研究成果，不动资料，
        # 且全部可重来（草稿覆盖、成果另存新版本），所以都是 AUTO。
        "summarize_documents",
        "compare_sources",
        "save_research_note",
        # G6：收口只新增一份成果记录（重复提交同一份成果会复用原行），
        # 不改任何已有产物、不删东西，所以是 AUTO。
        "save_work_outcome",
    }
)

#: 写工具的自主度级别（L6 裁决的输入）。Schema 里不出现任何授权参数，
#: 模型无法自我授权；这份表是**代码常量**，改动必须走代码评审。
TOOL_AUTONOMY: dict[str, Autonomy] = {
    # 取消可撤销、不删资料；重跑即可恢复。
    "cancel_task": Autonomy.AUTO,
    # 重建索引只影响本机索引，资料内容不动，失败可原样重试。
    "start_ingest": Autonomy.AUTO,
    # 移动/打标签都进 pkm_operations 历史记录，用户能在「资料库管理 → 操作记录与撤销」里撤回。
    "move_documents": Autonomy.AUTO,
    "tag_documents": Autonomy.AUTO,
    # 永久删除：删文件、删向量、删记录，一步都不可逆。
    "delete_documents": Autonomy.CONFIRM,
    # 只产候选、不写库；结果要用户逐条确认才生效，所以不必打断用户。
    "discover_relations": Autonomy.AUTO,
    # 学习路径/讲解/练习都是**草稿**：可推翻重排、可删除重来，不动任何资料。
    # 自动执行的前提是引用核验在代码里（sources.verify），不靠模型自觉。
    "plan_learning_path": Autonomy.AUTO,
    "explain_concept": Autonomy.AUTO,
    "generate_practice": Autonomy.AUTO,
    # 记一条答题不改资料、不删东西，且本身就是用户主动提交的动作。
    "record_attempt": Autonomy.AUTO,
    # 研究综合与对比都只产草稿；结论的「有依据/假设」由代码核验，不靠模型自觉。
    "summarize_documents": Autonomy.AUTO,
    "compare_sources": Autonomy.AUTO,
    # 保存成果只新增版本、不覆盖旧版本；用户编辑过的笔记由 facade 直接拒绝。
    "save_research_note": Autonomy.AUTO,
    # 收口只新增成果记录；清单里每条引用都由代码回库核对，不靠模型自觉。
    "save_work_outcome": Autonomy.AUTO,
}

#: 已完成的业务实现（来自 agent 包外的装配模块）。
#: 想临时关掉某个已实现工具请用 ``registry.set_enabled(name, False)``，
#: 别从这里摘 —— 摘了它就退化成"未实现"，报错语义会从 tool_disabled
#: 变成 not_implemented，界面与 trace 都会跟着变味。
IMPLEMENTED_HANDLERS = HANDLERS

#: 业务 handler 的调用约定：``handler(context, **已校验参数) -> dict``。
Handler = Callable[..., dict[str, Any]]


def build_registry(
    *,
    enabled: bool = False,
    implemented: Mapping[str, Handler] | None = None,
) -> ToolRegistry:
    """构造工具注册表。

    ``enabled``
        **未实现工具**的开关，沿用 4.3.2-A 的语义（默认 ``False``）。
        它对已实现的工具不起决定作用 —— 已实现的默认可用。
    ``implemented``
        ``{工具名: 真实 handler}``。给了实现的名字自动 ``enabled=True``
        并对模型开放；没给的名字仍是 ``not_implemented`` + ``enabled``。

    实现了却没有 Schema 定义的名字会在**装配期**抛错：那意味着有人写了个
    模型看不见、也没有参数契约的函数，运行期只会表现为"永远调不到"，
    那种 bug 必须让它启动就炸，而不是留到线上猜。
    """
    handlers = dict(implemented or {})
    declared = {schema["name"] for schema in ALL_SCHEMAS}
    unknown = sorted(set(handlers) - declared)
    if unknown:
        raise ToolSpecError(
            f"以下工具没有 JSON Schema 定义却被实现了：{unknown}。"
            "请先在 luojia/agent/schemas.py 里补契约，再来装配。"
        )

    registry = ToolRegistry()
    for schema in ALL_SCHEMAS:
        name = schema["name"]
        handler = handlers.get(name)
        registry.register(
            ToolSpec(
                name=name,
                description=schema["description"],
                parameters_schema=schema["parameters"],
                handler=handler or not_implemented,
                enabled=bool(handler) or enabled,
                autonomy=TOOL_AUTONOMY.get(name),
            )
        )
    return registry


def build_default_registry() -> ToolRegistry:
    """生产形态的注册表：已实现的工具对模型开放，其余保持关闭。"""
    return build_registry(implemented=IMPLEMENTED_HANDLERS)


#: 进程级默认注册表（只读使用）。要另一套配置请自己 ``build_registry()``，
#: 不要就地改这个实例 —— 它是模块级单例，改了会跨页面生效。
REGISTRY: ToolRegistry = build_default_registry()

__all__: list[str] = [
    "IMPLEMENTATION_STATUS",
    "IMPLEMENTED_HANDLERS",
    "REGISTRY",
    "Handler",
    "build_default_registry",
    "build_registry",
]
