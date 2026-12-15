"""工具 JSON Schema（前四个逐字对齐 Phase 4.3.0 方案 §5.2–§5.5，后三个见 G1.3）。

改这里等于改**对模型的契约**，请连着做三件事：
① 同步更新 ``docs/Phase4.3.0_Agent架构审查与开发方案.md`` §5；
② 跑 ``tests/test_agent_safety.py``（里面有"Schema 不得出现阈值/路径/范围类词汇"的守门断言）；
③ 想清楚老会话里已经写进 trace 的调用记录还能不能读。

**刻意不存在**的参数（不是漏写，是最硬的一道闸）：

* ``min_score`` / ``score_threshold`` —— 相关度阈值只来自界面与 ``app_settings``；
* 灰区锚定的任何开关与门槛；
* ``CourseScope`` / ``scope`` —— 授权范围是运行期上下文，由会话与 UI 决定，
  工具内部只做交集（见 :mod:`luojia.agent.scope`）。

模型构造不出这些参数，比"允许传、传了再校验"可靠得多（方案 §9.2）。
"""

from __future__ import annotations

from typing import Any

# ------------------------------------------------------------------ list_courses
LIST_COURSES: dict[str, Any] = {
    "name": "list_courses",
    "description": (
        "列出本地知识库中的课程及其可用状态。"
        "当用户没点明课程名、或课程名可能写错时先调用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "keyword": {
                "type": "string",
                "maxLength": 40,
                "description": "课程名模糊匹配关键词，可留空返回全部",
            },
            "only_indexed": {
                "type": "boolean",
                "default": True,
                "description": "是否只返回已建立向量索引的课程",
            },
        },
    },
}

# ---------------------------------------------------------------- search_knowledge
SEARCH_KNOWLEDGE: dict[str, Any] = {
    "name": "search_knowledge",
    "description": (
        "在指定课程的知识库中检索与查询语义相关的原文片段，返回带出处的候选。"
        "要查资料内容必须用它，不得凭记忆回答。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {
                "type": "string",
                "minLength": 2,
                "maxLength": 300,
                "description": "检索语句，用资料里可能出现的术语",
            },
            "course_ids": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "maxItems": 8,
                "description": "可选，本次要检索的课程 ID；只能缩小范围，不会超出会话当前范围",
            },
            "top_k": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "缺省沿用界面「召回片段数」",
            },
            "max_excerpt_chars": {
                "type": "integer",
                "minimum": 0,
                "maximum": 1200,
                "default": 240,
            },
        },
    },
}

# --------------------------------------------------------------- get_source_details
GET_SOURCE_DETAILS: dict[str, Any] = {
    "name": "get_source_details",
    "description": (
        "按上一步检索返回的 ref 句柄，取该片段更完整的原文及其所属文档信息。"
        "仅在摘要不足以支撑结论时调用。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["refs"],
        "properties": {
            "refs": {
                "type": "array",
                "items": {"type": "string", "pattern": "^c[0-9]+$"},
                "minItems": 1,
                "maxItems": 5,
                "description": "本次任务中 search_knowledge 返回的 ref 句柄",
            },
            "chars": {
                "type": "integer",
                "minimum": 100,
                "maximum": 3000,
                "default": 900,
            },
        },
    },
}

# ------------------------------------------------------------------ search_history
SEARCH_HISTORY: dict[str, Any] = {
    "name": "search_history",
    "description": (
        "在用户过往的问答记录里按关键词查找，"
        "用于「上次我们聊到哪」「我之前问过 X 吗」这类问题。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "minLength": 2, "maxLength": 100},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
        },
    },
}

#: 注册顺序即对模型的展示顺序（方案 §5 的编号顺序）
# ---------------------------------------------------------------- list_documents
# Phase 5.2 G1.3：设计 §3.2 第 5 项。只读，参数里没有 ``filename``/``path`` ——
# 前者命中参数黑名单，后者是绝对路径事故的源头。要按名字找就传 ``keyword``。
LIST_DOCUMENTS: dict[str, Any] = {
    "name": "list_documents",
    "description": (
        "列出知识库里已保存的资料及其索引状态（文件名、所属课程、片段数）。"
        "用户问「有哪些资料 / 某门课收了什么 / 资料索引进度」时用它。"
        "返回的是登记信息，不含文件内容；要内容请用 search_knowledge。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "course_id": {
                "type": "integer",
                "minimum": 1,
                "description": "可选，只看某个课程；不传则看会话范围内的全部课程",
            },
            "keyword": {
                "type": "string",
                "maxLength": 40,
                "description": "可选，按文件名模糊匹配（只匹配文件名，不搜正文）",
            },
            "status": {
                "type": "string",
                "enum": ["all", "pending", "indexed", "failed"],
                "default": "all",
                "description": "按索引状态筛选；默认全部",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 20,
            },
        },
    },
}

# --------------------------------------------------------------- get_task_status
# Phase 5.2 G1.3：设计 §3.2 第 22 项。只读。
GET_TASK_STATUS: dict[str, Any] = {
    "name": "get_task_status",
    "description": (
        "查看后台任务（资料索引、系统自检等）的当前状态、进度与失败原因。"
        "刚提交了后台索引、用户问「好了吗 / 为什么失败」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "task_id": {
                "type": "string",
                "pattern": "^[0-9a-fA-F]{8,40}$",
                "description": "可选，查单个任务；不传则列最近的任务",
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
        },
    },
}

# -------------------------------------------------------------------- cancel_task
# Phase 5.2 G1.3：设计 §3.2 第 23 项。写，AUTO —— 取消是可逆的
# （任务还能重试），且只影响本机任务，不需要走 CONFIRM。
CANCEL_TASK: dict[str, Any] = {
    "name": "cancel_task",
    "description": (
        "取消一个尚未结束的后台任务（例如用户说「别索引了」）。"
        "已完成/已失败的任务取消无效。取消后仍可在任务中心重试。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {
            "task_id": {"type": "string", "pattern": "^[0-9a-fA-F]{8,40}$"},
        },
    },
}

# ----------------------------------------------------------- get_document_quality
# Phase 5.2 G2：设计 §3.2 第 6 项。只读。
GET_DOCUMENT_QUALITY: dict[str, Any] = {
    "name": "get_document_quality",
    "description": (
        "查看某份资料的索引质量，包括逐页结果：哪些页没有文本（通常是扫描页，"
        "需要 OCR）、哪些页内容碎片化或乱码，以及整份的质量评分与建议。"
        "用户问「这份资料索引正常吗 / 第几页为什么搜不到 / 为什么搜出来的都是乱码」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["document_id"],
        "properties": {
            "document_id": {
                "type": "integer",
                "minimum": 1,
                "description": "资料 ID，可先用 list_documents 查到",
            },
        },
    },
}

# ------------------------------------------------------------------ start_ingest
# Phase 5.2 G2：设计 §3.2 第 7 项。写，AUTO —— 只重建本机索引，
# 不改资料内容，失败也能原样重试。
START_INGEST: dict[str, Any] = {
    "name": "start_ingest",
    "description": (
        "为资料建立或重建检索索引，在后台执行，用户不必留在当前页面。"
        "用户说「这份还没索引好 / 重新索引一下 / 索引失败再试一次」时用它。"
        "已经索引过的资料会被重建；只保存未索引的资料也会走同一条路径。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["document_ids"],
        "properties": {
            "document_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {"type": "integer", "minimum": 1},
                "description": "要建立索引的资料 ID 列表",
            },
        },
    },
}

# ---------------------------------------------------------------- move_documents
# Phase 5.2 G2：设计 §3.2 第 8 项。写，AUTO —— 可撤销（组织操作有历史记录）。
# 参数名刻意叫 ``target`` 而不是 ``folder``：schema 词汇黑名单禁 ``\bfolder\b``，
# 那条规则是为了防「本地目录读写」泄漏进模型契约；这里语义上确实只是
# 「资料库里的一个分类目录」，与磁盘目录无关，换个中性名字比放宽黑名单好。
MOVE_DOCUMENTS: dict[str, Any] = {
    "name": "move_documents",
    "description": (
        "把资料移动到资料库中一个**已经存在**的分类目录里。"
        "目录名必须与界面上的名称完全一致；不存在的名字会被拒绝，本工具不会新建目录。"
        "移动之后可以在「资料库管理 → 操作记录与撤销」里撤回。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["document_ids", "target"],
        "properties": {
            "document_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "items": {"type": "integer", "minimum": 1},
            },
            "target": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "目标分类目录的名称（必须已存在）",
            },
        },
    },
}

# ------------------------------------------------------------------ tag_documents
# Phase 5.2 G2：设计 §3.2 第 9 项。写，AUTO —— 可撤销。
TAG_DOCUMENTS: dict[str, Any] = {
    "name": "tag_documents",
    "description": (
        "给资料添加或移除标签。标签名不存在时会被创建；移除一个不存在的标签会被拒绝。"
        "同一个标签不能同时出现在添加与移除里。标签修改可以在资料库撤销。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["document_ids"],
        "properties": {
            "document_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "items": {"type": "integer", "minimum": 1},
            },
            "add": {
                "type": "array",
                "maxItems": 10,
                "items": {"type": "string", "minLength": 1, "maxLength": 50},
                "description": "要添加的标签名",
            },
            "remove": {
                "type": "array",
                "maxItems": 10,
                "items": {"type": "string", "minLength": 1, "maxLength": 50},
                "description": "要移除的标签名",
            },
        },
    },
}

# --------------------------------------------------------------- delete_documents
# Phase 5.2 G2：设计 §3.2 第 10 项。写，**CONFIRM** —— 永久删除，不可逆。
# 注意 Schema 里**没有**任何「是否确认」字段：确认凭据只来自界面写入的
# ToolContext，模型传什么都没用（见 luojia.policy.autonomy）。
DELETE_DOCUMENTS: dict[str, Any] = {
    "name": "delete_documents",
    "description": (
        "永久删除资料，连同它的索引与原始内容，**无法撤销**。"
        "只要其中任何一份被知识笔记引用或仍挂着索引构建记录，整批都不会删除。"
        "执行前必须先向用户说明要删哪几份、并请其在界面上确认；"
        "未获确认时本工具会返回需要确认的提示，这是正常流程，不要反复重试。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["document_ids"],
        "properties": {
            "document_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {"type": "integer", "minimum": 1},
                "description": "要永久删除的资料 ID 列表",
            },
        },
    },
}

# ------------------------------------------------------------- discover_relations
# Phase 5.2 G3：设计 §3.2 第 11 项。写，AUTO —— 它只产出候选，不写库、不删资料。
# 「写」在这里的意思是「会产生新的分析结果」，不是「改用户数据」。
DISCOVER_RELATIONS: dict[str, Any] = {
    "name": "discover_relations",
    "description": (
        "按一个主题自动找资料之间的联系，不需要用户先挑选文件。"
        "会先检索、再配对、最后给出候选（相关主题 / 内容互补），"
        "每条候选都附带两侧的原文摘录与页码，可以用 verify_relation 复核。"
        "用户说「这几份资料有什么关系 / 帮我找相关的资料 / 这两章是不是互补」时用它。"
        "只产出候选：真正保存联系要用户在界面上确认。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["topic"],
        "properties": {
            "topic": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "要发现的主题或问题，越具体越好",
            },
            "max_documents": {
                "type": "integer",
                "minimum": 2,
                "maximum": 10,
                "default": 6,
                "description": "最多涉及几份资料",
            },
        },
    },
}

# --------------------------------------------------------------- verify_relation
# 设计 §3.2 第 12 项。只读：复核已保存联系的原文证据是否仍然成立。
VERIFY_RELATION: dict[str, Any] = {
    "name": "verify_relation",
    "description": (
        "复核一条已保存的知识联系：两侧的原文摘录是否仍然能在当前文件里找到。"
        "用户问「这条联系还准吗 / 我改过文件，之前的联系还有效吗」时用它。"
        "只读，不修改任何东西。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["relation_id"],
        "properties": {
            "relation_id": {
                "type": "string",
                "minLength": 8,
                "maxLength": 64,
                "description": "联系 ID，可从 discover_relations 或知识发现页得到",
            },
        },
    },
}

# --------------------------------------------------------------- get_graph_slice
# 设计 §3.2 第 13 项。只读：返回节点 + 连线 + 已算好的布局坐标。
GET_GRAPH_SLICE: dict[str, Any] = {
    "name": "get_graph_slice",
    "description": (
        "取一小块知识图谱：主题 → 联系 → 概念 → 资料，带坐标与连线。"
        "坐标是算好的，直接画即可，不要在回复里自己排布。"
        "用户说「画个图看看这些资料的关系 / 给我看一下知识图谱」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "topic": {
                "type": "string",
                "maxLength": 200,
                "description": "图的中心主题，可省略",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 40,
                "default": 20,
                "description": "最多取多少条联系",
            },
        },
    },
}

# --------------------------------------------------------- plan_learning_path
# Phase 5.2 G4：设计 §3.2 第 14 项。写，AUTO（草稿）。
# 「草稿」的含义是：它只是排了一串步骤，随时可以推翻重排，不删任何东西。
PLAN_LEARNING_PATH: dict[str, Any] = {
    "name": "plan_learning_path",
    "description": (
        "按一句话的学习目标排一条学习路径：拆成概念，每个概念「先讲后练」，最后综合回顾。"
        "课程里没有资料时也能用——那条路径会明确标成「不依赖资料」。"
        "用户说「我想学 X / 帮我安排一下这几天的学习 / 从哪开始学」时用它。"
        "返回 plan_id 与每一步的序号，后续讲解与练习都挂到这条路径上。"
        "同一目标重复调用会直接返回已有路径，不会重复创建。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["goal"],
        "properties": {
            "goal": {
                "type": "string",
                "minLength": 2,
                "maxLength": 300,
                "description": "学习目标，例如「三天内搞懂动态规划和贪心算法」",
            },
            "concepts": {
                "type": "array",
                "maxItems": 12,
                "items": {"type": "string", "minLength": 2, "maxLength": 30},
                "description": "已知要学的概念，可省略；省略时从目标里自动拆",
            },
            "plan_id": {
                "type": "integer",
                "minimum": 1,
                "description": "已有路径编号；给出时直接读取那条路径，不新建",
            },
            "course_id": {
                "type": "integer",
                "minimum": 1,
                "description": "放进哪个学习空间；当前范围只有一个空间时可省略",
            },
        },
    },
}

# ------------------------------------------------------------- explain_concept
# 设计 §3.2 第 15 项。写，AUTO（草稿）。
_EXPLAIN_CITE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind"],
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["material", "external"],
            "description": "material=用户资料（必须给 document_id 与 quote）；external=外部来源（必须给 label）",
        },
        "document_id": {"type": "integer", "minimum": 1, "description": "资料 ID，仅 material"},
        "quote": {
            "type": "string",
            "minLength": 6,
            "maxLength": 400,
            "description": "原文摘录，必须与原文逐字一致，仅 material",
        },
        "label": {
            "type": "string",
            "maxLength": 300,
            "description": "外部来源的链接或书名，仅 external",
        },
    },
}

EXPLAIN_CONCEPT: dict[str, Any] = {
    "name": "explain_concept",
    "description": (
        "讲清一个概念，并把这段讲解保存到学习路径里。"
        "**讲解正文由你写**，本工具的职责是把它落库并核对引用："
        "凡是声称来自用户资料的句子，都必须附带原文摘录，"
        "核对不到就整段作废（这条不允许放宽）。"
        "课程里没有资料时也能用：不引用资料，来源会标成 model（模型生成，无原文依据），"
        "你必须在正文里让用户知道这一点。"
        "用户说「讲讲 X / X 是什么意思 / 展开说说这一步」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["concept", "explanation"],
        "properties": {
            "concept": {
                "type": "string",
                "minLength": 2,
                "maxLength": 60,
                "description": "要讲的概念",
            },
            "explanation": {
                "type": "string",
                "minLength": 20,
                "maxLength": 6000,
                "description": "讲解正文。先给定义，再给一个例子，最后指出一个常见误解",
            },
            "citations": {
                "type": "array",
                "maxItems": 12,
                "items": _EXPLAIN_CITE,
                "description": "引用列表。声称来自资料却没有引用会被判为作废",
            },
            "source_kind": {
                "type": "string",
                "enum": ["material", "model", "external"],
                "description": "你自称的来源；实际标识由引用证据反推，自报不能强于证据",
            },
            "plan_id": {
                "type": "integer",
                "minimum": 1,
                "description": "挂到哪条路径；省略时自动开一条以该概念为目标的路径",
            },
        },
    },
}

# ------------------------------------------------------------ generate_practice
# 设计 §3.2 第 16 项。写，AUTO（草稿）。
_PRACTICE_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "stem", "answer"],
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["single", "multi", "blank", "short"],
            "description": "single 单选 / multi 多选 / blank 填空 / short 简答",
        },
        "stem": {"type": "string", "minLength": 4, "maxLength": 400},
        "options": {
            "type": "array",
            "minItems": 2,
            "maxItems": 6,
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": "选项，仅 single/multi；顺序即 A/B/C…",
        },
        "answer": {
            "type": "string",
            "minLength": 1,
            "maxLength": 2000,
            "description": "single/multi 写选项字母（如 A 或 AC）；blank/short 写参考答案",
        },
        "explanation": {"type": "string", "maxLength": 1000, "description": "解析，可选"},
        "concept": {"type": "string", "maxLength": 60, "description": "这道题考的概念"},
    },
}

GENERATE_PRACTICE: dict[str, Any] = {
    "name": "generate_practice",
    "description": (
        "出一套练习题并保存。题目正文由你写，本工具负责结构校验与判分口径："
        "答案写到不存在的选项、单选给了两个字母这类题会被整份退回。"
        "不给 items 时：有资料就从原文挖空出填空（答案就是原文原词），"
        "没资料就出自我检验的简答题（没有标准答案，做完自己判）。"
        "题目里不会返回答案，作答后用 record_attempt 提交。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "concept": {
                "type": "string",
                "maxLength": 60,
                "description": "这套题围绕哪个概念；省略时按当前路径的目标出综合题",
            },
            "items": {
                "type": "array",
                "maxItems": 20,
                "items": _PRACTICE_ITEM,
                "description": "题目列表；省略则由系统按资料/概念自动出题",
            },
            "count": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "default": 4,
                "description": "自动出题时出几道",
            },
            "plan_id": {"type": "integer", "minimum": 1, "description": "挂到哪条路径，可省略"},
        },
    },
}

# --------------------------------------------------------------- record_attempt
# 设计 §3.2 第 17 项。写，AUTO。不顺延、不确认：它就是记一条答题。
RECORD_ATTEMPT: dict[str, Any] = {
    "name": "record_attempt",
    "description": (
        "提交一道题的作答：判分、记入错题、更新掌握度、给出下次复习时间。"
        "客观题确定性判分；简答题按要点覆盖给参考结论，"
        "没有参考要点时必须用 self_correct 给出自评。"
        "把 correct、mastery 与 next_review_at 如实告诉用户，不要自己换算分数。"
        "用户说「我选 A / 我答完了 / 这题我做错了」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["item_id", "user_answer"],
        "properties": {
            "item_id": {"type": "integer", "minimum": 1, "description": "题目 ID"},
            "user_answer": {
                "type": "string",
                "maxLength": 2000,
                "description": "用户的作答原文；选择题可直接写「A」或「AC」",
            },
            "elapsed_ms": {
                "type": "integer",
                "minimum": 0,
                "maximum": 3600000,
                "default": 0,
                "description": "作答用时（毫秒），只记录、不参与判分",
            },
            "self_correct": {
                "type": "boolean",
                "description": "简答题没有参考要点时，由用户自评对错",
            },
        },
    },
}

# --------------------------------------------------------- summarize_documents
# Phase 5.2 G5：设计 §3.2 第 18 项。写，AUTO（草稿）。
# 「草稿」= 存进研究项目的草稿位，不改用户任何既有成果。
_FINDING = {
    "type": "object",
    "additionalProperties": False,
    "required": ["content", "evidence_status"],
    "properties": {
        "content": {"type": "string", "minLength": 6, "maxLength": 1200},
        "evidence_status": {
            "type": "string",
            "enum": ["evidenced", "hypothesis"],
            "description": "evidenced=资料里有依据（必须带 refs）；hypothesis=你的推断",
        },
        "refs": {
            "type": "array",
            "maxItems": 12,
            "items": _EXPLAIN_CITE,
            "description": "支撑这条结论的原文摘录；evidenced 必填",
        },
        "concept": {"type": "string", "maxLength": 60},
    },
}

_GAP = {
    "type": "object",
    "additionalProperties": False,
    "required": ["question"],
    "properties": {
        "question": {"type": "string", "minLength": 6, "maxLength": 1200},
        "status": {
            "type": "string",
            "enum": ["missing", "uncertain"],
            "description": "missing=资料确实没覆盖（必须给 searched）；uncertain=没找到但不确定",
        },
        "reason": {"type": "string", "maxLength": 400},
        "searched": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "minLength": 1, "maxLength": 40},
            "description": "试过的检索关键词，系统会真的再跑一遍并记录命中数",
        },
    },
}

_SUMMARIZE_SIDE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["document_id", "point"],
    "properties": {
        "document_id": {"type": "integer", "minimum": 1},
        "point": {
            "type": "string",
            "minLength": 4,
            "maxLength": 800,
            "description": "这份资料在本次问题上说了什么（不要写成「同上」）",
        },
    },
}

SUMMARIZE_DOCUMENTS: dict[str, Any] = {
    "name": "summarize_documents",
    "description": (
        "把**多份**资料的结论综合成一份研究综述，并逐条标注「有资料依据」还是「AI 假设」。"
        "综述正文由你写；声称有依据的结论必须附原文摘录，核不过整条作废。"
        "也可以报告研究缺口：说「资料里没有」时请给出试过的检索关键词，系统会再跑一遍核对。"
        "用户说「把这几份资料合起来讲讲 / 帮我做个文献综述」时用它。"
        "产出先存为草稿，要变成可读成果再用 save_research_note。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["question", "document_ids", "body"],
        "properties": {
            "question": {
                "type": "string",
                "minLength": 4,
                "maxLength": 400,
                "description": "这次要回答的研究问题",
            },
            "document_ids": {
                "type": "array",
                "minItems": 2,
                "maxItems": 30,
                "items": {"type": "integer", "minimum": 1},
                "description": "参与综合的资料，至少两份",
            },
            "body": {
                "type": "string",
                "minLength": 40,
                "maxLength": 12000,
                "description": "综述正文",
            },
            "findings": {"type": "array", "maxItems": 40, "items": _FINDING},
            "gaps": {"type": "array", "maxItems": 20, "items": _GAP},
            "project_id": {
                "type": "integer",
                "minimum": 1,
                "description": "归到哪个研究项目；省略时按问题自动建/复用",
            },
            "title": {"type": "string", "maxLength": 160, "description": "项目标题，省略时取问题"},
        },
    },
}

# ------------------------------------------------------------- compare_sources
# 设计 §3.2 第 19 项。写，AUTO（草稿）。
COMPARE_SOURCES: dict[str, Any] = {
    "name": "compare_sources",
    "description": (
        "让多份资料对**同一个问题**各自表态，并列摆出分歧。"
        "每一份都要写「它说了什么」，不能写「同上」——那样对比就退化成复述。"
        "结论同样要标「有资料依据 / AI 假设」。"
        "用户说「这几份资料说法一样吗 / 哪份更可靠 / 有什么分歧」时用它。"
        "请注意：摆出分歧不等于判断谁对，谁对要靠引用原文让用户自己看。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["question", "sides"],
        "properties": {
            "question": {
                "type": "string",
                "minLength": 4,
                "maxLength": 400,
                "description": "要对比的问题",
            },
            "sides": {
                "type": "array",
                "minItems": 2,
                "maxItems": 30,
                "items": _SUMMARIZE_SIDE,
                "description": "每份资料与它在这一问题上的立场",
            },
            "body": {
                "type": "string",
                "minLength": 40,
                "maxLength": 12000,
                "description": "对比正文，可省略",
            },
            "findings": {"type": "array", "maxItems": 40, "items": _FINDING},
            "gaps": {"type": "array", "maxItems": 20, "items": _GAP},
            "project_id": {"type": "integer", "minimum": 1},
            "title": {"type": "string", "maxLength": 160},
        },
    },
}

# ------------------------------------------------------------ save_research_note
# 设计 §3.2 第 20 项。写，AUTO（草稿）。**绝不覆盖用户笔记**：见 handler 文档。
SAVE_RESEARCH_NOTE: dict[str, Any] = {
    "name": "save_research_note",
    "description": (
        "把研究项目的成果存成可读笔记，带版本链（旧版本永远保留、可比较）。"
        "不传 body 时用该项目最近一次草稿。"
        "传 revise_note_id 会在那条笔记上**新增一个版本**；"
        "如果那条笔记里有用户自己的编辑，本工具会拒绝——"
        "这种情况请另存为新笔记，不要试图覆盖用户写的东西。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["project_id", "title"],
        "properties": {
            "project_id": {"type": "integer", "minimum": 1},
            "title": {"type": "string", "minLength": 2, "maxLength": 160},
            "body": {
                "type": "string",
                "maxLength": 100000,
                "description": "成果正文；省略时用最近一次草稿",
            },
            "revise_note_id": {
                "type": "string",
                "maxLength": 64,
                "description": "要追加新版本的笔记 ID（不是覆盖）",
            },
        },
    },
}

# --------------------------------------------------------- list_research_projects
# 设计 §3.2 第 21 项。只读。
LIST_RESEARCH_PROJECTS: dict[str, Any] = {
    "name": "list_research_projects",
    "description": (
        "列出当前空间的研究项目：标题、问题、资料数、结论条数（有依据 / 假设各几条）、"
        "缺口、以及已经存下来的成果笔记与它们的版本数。"
        "用户说「我之前研究到哪了 / 有哪些成果 / 接着上次那个」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "default": 10,
                "description": "最多列出几个项目",
            },
        },
    },
}

# ------------------------------------------------------------ save_work_outcome
# 设计 §3.2 第 24 项（G6）。写，AUTO。
#
# 这个工具是「跨模块协同」的收口动作：一次任务动了三个以上业务域时，
# 把各自的产物登记成一份可回看的成果。它刻意**不接受 domain 参数**——
# 域由 kind 经代码推导（``luojia.domain_catalog.KIND_DOMAIN``），
# 模型说自己产出了一条「学习域的资料」不算数。
_ARTIFACT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "ref"],
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["document", "plan", "step", "practice", "project", "note", "relation"],
            "description": (
                "产物种类：document=资料整理（移动/标签/索引）、"
                "plan=学习路径、step=概念讲解、practice=练习题、"
                "project=研究项目、note=研究成果、relation=已核过的知识联系"
            ),
        },
        "ref": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": (
                "那条产物的编号，照抄工具返回的 id：学习路径给 plan_id、讲解给 step_id、"
                "练习给 set_id、研究给 project_id、成果给 note_id、资料给资料 id、"
                "联系给 relation_id。不要自己编，也不要拿别的工具的结果凑数"
            ),
        },
        "title": {"type": "string", "maxLength": 80, "description": "这条产物的一句话标题"},
    },
}

SAVE_WORK_OUTCOME: dict[str, Any] = {
    "name": "save_work_outcome",
    "description": (
        "把一次跨模块工作的产物收口成一份成果。"
        "当这次任务同时动到了三个以上业务域时（空间资料 / 知识发现 / 智能学习 / 研究工作台），"
        "并且这些域各自留下了落库的产物，就用它登记成一份可回看的成果。"
        "artifacts 里逐条写清种类的编号；系统会回库逐条核对，核不到就整份作废。"
        "少于三个域时不要调用——那不是跨模块成果，直接把结果讲清楚即可。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "summary", "artifacts"],
        "properties": {
            "title": {
                "type": "string",
                "minLength": 2,
                "maxLength": 160,
                "description": "成果标题，概括这次任务做成了什么",
            },
            "summary": {
                "type": "string",
                "minLength": 10,
                "maxLength": 4000,
                "description": (
                    "成果说明：做出了什么、哪部分有资料依据、哪部分是你的推断。"
                    "不要只罗列编号"
                ),
            },
            "artifacts": {
                "type": "array",
                "minItems": 3,
                "maxItems": 30,
                "items": _ARTIFACT,
                "description": "这次任务的产物清单，每条都要能在库里核到",
            },
            "project_id": {
                "type": "integer",
                "minimum": 1,
                "description": "挂到哪个研究项目上；省略时单独存一份成果",
            },
            "course_id": {
                "type": "integer",
                "minimum": 1,
                "description": "收口到哪门课；省略时用当前对话的授权范围",
            },
        },
    },
}

# ------------------------------------------------------------ list_work_outcomes
# 设计 §3.2 第 25 项（G6）。只读。
LIST_WORK_OUTCOMES: dict[str, Any] = {
    "name": "list_work_outcomes",
    "description": (
        "列出当前空间的跨模块成果：标题、覆盖了哪几个域、各有几条产物。"
        "给 outcome_id 时返回那一份的完整清单，并逐条标出对应产物现在还在不在"
        "（available=false 表示已被删除或替换）。"
        "用户说「上次那个整理结果在哪 / 之前那次跨模块的工作」时用它。"
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "outcome_id": {
                "type": "integer",
                "minimum": 1,
                "description": "要看明细的成果编号；省略时只列最近几份",
            },
            "offset": {"type": "integer", "minimum": 0, "default": 0,
                       "description": "跳过的成果数，配合 limit 翻页"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "default": 10,
                "description": "最多列出几份成果",
            },
        },
    },
}

ALL_SCHEMAS: tuple[dict[str, Any], ...] = (
    LIST_COURSES,
    SEARCH_KNOWLEDGE,
    GET_SOURCE_DETAILS,
    SEARCH_HISTORY,
    LIST_DOCUMENTS,
    GET_TASK_STATUS,
    CANCEL_TASK,
    GET_DOCUMENT_QUALITY,
    START_INGEST,
    MOVE_DOCUMENTS,
    TAG_DOCUMENTS,
    DELETE_DOCUMENTS,
    DISCOVER_RELATIONS,
    VERIFY_RELATION,
    GET_GRAPH_SLICE,
    PLAN_LEARNING_PATH,
    EXPLAIN_CONCEPT,
    GENERATE_PRACTICE,
    RECORD_ATTEMPT,
    SUMMARIZE_DOCUMENTS,
    COMPARE_SOURCES,
    SAVE_RESEARCH_NOTE,
    LIST_RESEARCH_PROJECTS,
    SAVE_WORK_OUTCOME,
    LIST_WORK_OUTCOMES,
)

#: 按名字索引，方便测试与文档生成
SCHEMA_BY_NAME: dict[str, dict[str, Any]] = {s["name"]: s for s in ALL_SCHEMAS}
