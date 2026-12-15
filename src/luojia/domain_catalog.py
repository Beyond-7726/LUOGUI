"""四个业务域的工具归属与成果种类（Phase 5.2 G6 跨模块协同）。

## 为什么单独放一个根级模块

工具属于哪个域、哪种产物算「可再找到的成果」，这两张表同时被三处需要：

* ``luojia.agent.ledger``（包内）—— 一次任务里统计「动了几个域」，供 runner
  在收口时判断「这次是不是跨域协作」；
* ``luojia.domains.collab.service``（L4）—— 校验收口清单里每条产物的
  「种类 ↔ 域 ↔ 表」是否对得上；
* 界面（G7）—— 成果清单要按域分组显示。

放在两者任一侧都会造成反向依赖：agent 是 L2、domains 是 L4，谁 import 谁都不对；
而各写一份必然漂移。所以做成**根级纯常量模块**，零 import、零 IO，
``import luojia.agent`` 不会被它拖进任何重依赖（它连 import 语句都没有）。

## 为什么 ``collab`` 不算「内容域」

``DOMAINS`` 只放四个**内容域**（空间资料 / 知识发现 / 智能学习 / 研究工作台）：
它们各自有自己的表、自己的产物。``save_work_outcome`` 与 ``list_work_outcomes``
是收口工具，属于 ``DOMAIN_COLLAB``，但它**不产出内容**——把「收口」算成一个域，
凑够三个域就太容易了（学习 + 研究 + 收口 = 3），而那正是本批要防的假跨域。

## 什么才算「成果」

只有**落了库、以后还能按 ref 找回来**的东西才算。发现域的候选（``discover_relations``）
一条都不写库（G3 决定 2），所以它不出现在 ``ARTIFACT_KIND`` 里；反过来说，
``verify_relation`` 核过的那条联系是真实存在的关系版本，可以进清单。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 域

DOMAIN_KM = "km"
DOMAIN_DISCOVERY = "discovery"
DOMAIN_LEARNING = "learning"
DOMAIN_RESEARCH = "research"
#: 收口工具自己的域。**不在** :data:`DOMAINS` 里（见模块 docstring）。
DOMAIN_COLLAB = "collab"

#: 四个内容域，顺序即界面与 trace 的展示顺序（与导航一致：资料 → 发现 → 学习 → 研究）。
DOMAINS: tuple[str, ...] = (
    DOMAIN_KM,
    DOMAIN_DISCOVERY,
    DOMAIN_LEARNING,
    DOMAIN_RESEARCH,
)

DOMAIN_LABEL: dict[str, str] = {
    DOMAIN_KM: "空间资料",
    DOMAIN_DISCOVERY: "知识发现",
    DOMAIN_LEARNING: "智能学习",
    DOMAIN_RESEARCH: "研究工作台",
    DOMAIN_COLLAB: "成果收口",
}

#: 每个工具归属的域。**新增工具必须同时改这里**，否则
#: ``tests/test_phase52_collab.py::test_every_schema_tool_has_a_domain`` 会红。
TOOL_DOMAIN: dict[str, str] = {
    # 空间资料：检索、清单、质量、索引、组织、删除、后台任务
    "list_courses": DOMAIN_KM,
    "search_history": DOMAIN_KM,
    "search_knowledge": DOMAIN_KM,
    "get_source_details": DOMAIN_KM,
    "list_documents": DOMAIN_KM,
    "get_task_status": DOMAIN_KM,
    "cancel_task": DOMAIN_KM,
    "get_document_quality": DOMAIN_KM,
    "start_ingest": DOMAIN_KM,
    "move_documents": DOMAIN_KM,
    "tag_documents": DOMAIN_KM,
    "delete_documents": DOMAIN_KM,
    # 知识发现：候选、复核、图谱切片
    "discover_relations": DOMAIN_DISCOVERY,
    "verify_relation": DOMAIN_DISCOVERY,
    "get_graph_slice": DOMAIN_DISCOVERY,
    # 智能学习：路径、讲解、练习、作答
    "plan_learning_path": DOMAIN_LEARNING,
    "explain_concept": DOMAIN_LEARNING,
    "generate_practice": DOMAIN_LEARNING,
    "record_attempt": DOMAIN_LEARNING,
    # 研究工作台：综合、对比、成果、项目清单
    "summarize_documents": DOMAIN_RESEARCH,
    "compare_sources": DOMAIN_RESEARCH,
    "save_research_note": DOMAIN_RESEARCH,
    "list_research_projects": DOMAIN_RESEARCH,
    # 成果收口
    "save_work_outcome": DOMAIN_COLLAB,
    "list_work_outcomes": DOMAIN_COLLAB,
}

# ---------------------------------------------------------------- 成果种类

KIND_DOCUMENT = "document"
KIND_PLAN = "plan"
KIND_STEP = "step"
KIND_PRACTICE = "practice"
KIND_PROJECT = "project"
KIND_NOTE = "note"
KIND_RELATION = "relation"

#: 成果种类 → 所属域。收口时「种类自称属于哪个域」由这张表**代码决定**，
#: 模型只能在清单里写种类名，写不出域——否则它可以声称一条资料属于学习域。
KIND_DOMAIN: dict[str, str] = {
    KIND_DOCUMENT: DOMAIN_KM,
    KIND_PLAN: DOMAIN_LEARNING,
    KIND_STEP: DOMAIN_LEARNING,
    KIND_PRACTICE: DOMAIN_LEARNING,
    KIND_PROJECT: DOMAIN_RESEARCH,
    KIND_NOTE: DOMAIN_RESEARCH,
    KIND_RELATION: DOMAIN_DISCOVERY,
}

KIND_LABEL: dict[str, str] = {
    KIND_DOCUMENT: "资料",
    KIND_PLAN: "学习路径",
    KIND_STEP: "讲解",
    KIND_PRACTICE: "练习",
    KIND_PROJECT: "研究项目",
    KIND_NOTE: "研究成果",
    KIND_RELATION: "知识联系",
}

#: 能产出成果的工具 → 它产出的那种成果。
#: 只读工具与「只产候选」的工具都不在这里（它们不落库）。
ARTIFACT_KIND: dict[str, str] = {
    "start_ingest": KIND_DOCUMENT,
    "move_documents": KIND_DOCUMENT,
    "tag_documents": KIND_DOCUMENT,
    "verify_relation": KIND_RELATION,
    "plan_learning_path": KIND_PLAN,
    "explain_concept": KIND_STEP,
    "generate_practice": KIND_PRACTICE,
    "summarize_documents": KIND_PROJECT,
    "compare_sources": KIND_PROJECT,
    "save_research_note": KIND_NOTE,
}

#: 一次跨域成果至少要覆盖几个域。验收口径「一个复杂目标触发 ≥3 个领域工具」
#: 落在这里：少于三个域时既不该提醒模型收口，也不许建成「跨域成果」。
MIN_DOMAINS = 3

#: 一次收口最多登记多少条成果（防止把整库资料都塞进清单）。
MAX_ARTIFACTS = 30


def domain_of(tool: str) -> str:
    """工具所属域；未登记的工具返回空串（调用方自己决定怎么处理）。"""
    return TOOL_DOMAIN.get(str(tool or ""), "")


def tools_of(domain: str) -> tuple[str, ...]:
    """某个域的全部工具名（按 :data:`TOOL_DOMAIN` 的书写顺序）。"""
    return tuple(name for name, value in TOOL_DOMAIN.items() if value == domain)


def kind_domain(kind: str) -> str:
    """成果种类所属域；未知种类返回空串。"""
    return KIND_DOMAIN.get(str(kind or ""), "")


def label_of(domain: str) -> str:
    """域的中文名。未知域原样返回，避免界面出现空白。"""
    name = str(domain or "")
    return DOMAIN_LABEL.get(name, name)


__all__ = [
    "ARTIFACT_KIND",
    "DOMAINS",
    "DOMAIN_COLLAB",
    "DOMAIN_DISCOVERY",
    "DOMAIN_KM",
    "DOMAIN_LABEL",
    "DOMAIN_LEARNING",
    "DOMAIN_RESEARCH",
    "KIND_DOMAIN",
    "KIND_DOCUMENT",
    "KIND_LABEL",
    "KIND_NOTE",
    "KIND_PLAN",
    "KIND_PRACTICE",
    "KIND_PROJECT",
    "KIND_RELATION",
    "KIND_STEP",
    "MAX_ARTIFACTS",
    "MIN_DOMAINS",
    "TOOL_DOMAIN",
    "domain_of",
    "kind_domain",
    "label_of",
    "tools_of",
]
