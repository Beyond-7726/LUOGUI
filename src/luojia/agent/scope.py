"""把"模型想查哪些课"约束在会话授权范围内 —— CourseScope 交集。

为什么不放进 ``retrieval.py``
---------------------------
Phase 4.3.0 方案 §5.3 的伪代码写的是 ``session_scope.narrow_to(...)``，
但真实代码里**并不存在** ``narrow_to``；而 Phase 4.3.2-A 任务书明令
「不得修改 CourseScope 核心实现」。所以交集写在 agent 层，
只用 ``CourseScope`` 的**公开字段与构造器**造新对象，检索侧一行不改。

三条要点（方案 §9.3，逐条有对应测试）
----------------------------------
1. **只交集，不并集** —— 工具参数只能缩小范围，永远扩不大；
2. **越界报错，不静默忽略** —— 静默忽略等于让模型以为"查过了"，
   它会拿一个根本没搜过的范围去组织答案；
3. **INVALID 语义原样透传** —— 指定的课程全失效时必须停下来，
   **绝不回落到全部课程**（这是 ``CourseScope`` 存在的唯一理由，
   也是本项目既有不变量 A）。
"""

from __future__ import annotations

from typing import Iterable, Sequence

from luojia.agent.registry import E_INVALID_VALUE, E_SCOPE_INVALID, E_SCOPE_NOT_ALLOWED, ToolContext, ToolError
from luojia.retrieval import SCOPE_SUBSET, CourseScope


def ensure_searchable(scope: "CourseScope | None") -> "CourseScope":
    """范围可用性闸门：不可用一律抛 ``scope_invalid``。

    ``None`` 也按不可用处理 —— 少了范围时的"安全默认值"必须是**停下来**，
    不能是"那就全库查吧"。默认放大权限的代码，早晚会出事。
    """
    if scope is None:
        raise ToolError(
            E_SCOPE_INVALID,
            "本次任务没有携带课程检索范围，已停止检索。请由界面侧指定范围（全部课程或指定课程）后重试。",
        )
    if scope.is_invalid:
        raise ToolError(
            E_SCOPE_INVALID,
            scope.message
            or "本对话指定的课程均已失效，已停止检索。请重新选择课程，或改为「全部课程」。",
        )
    if not scope.searchable:
        raise ToolError(
            E_SCOPE_INVALID,
            "当前没有任何已建立向量索引的课程，无法检索。请先在知识库中上传资料并完成索引。",
        )
    return scope


def _clean(requested: Iterable[int] | None) -> list[int]:
    """去重保序 + 类型收口。布尔值单独挡掉：JSON 的 ``true`` 会变成课程 1。"""
    if requested is None:
        return []
    if isinstance(requested, (str, bytes)) or not isinstance(requested, Sequence):
        raise ToolError(E_INVALID_VALUE, "course_ids 必须是整数数组。")
    picked: list[int] = []
    for item in requested:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ToolError(E_INVALID_VALUE, "course_ids 的每一项都必须是整数（课程 ID）。")
        if item < 1:
            raise ToolError(E_INVALID_VALUE, "course_ids 的课程 ID 必须从 1 开始。")
        if item not in picked:
            picked.append(item)
    return picked


def narrow_scope(scope: "CourseScope | None", requested: Iterable[int] | None) -> "CourseScope":
    """返回**新**的 CourseScope：会话授权范围 ∩ 模型请求的课程。

    * 模型没给 ``course_ids``（或给了空数组）→ 原样沿用会话范围（不扩大）；
    * 请求里有不在授权范围内的课程 → ``scope_not_allowed`` 报错，不静默丢弃；
    * 会话范围本身不可用 → ``scope_invalid``（在交集之前就判，先看根子）。

    入参 scope 永不被修改（返回的是新对象），所以同一次任务里多次调用互不影响。
    """
    return _narrow_from(ensure_searchable(scope), requested)


def listing_scope(context: "ToolContext | None") -> "CourseScope":
    """列资料用的范围闸门：**只要求范围可用，不要求已建索引**。

    ``ensure_searchable`` 会拒绝「有课程但一门都没索引」的会话——那对检索是对的
    （没索引就搜不出东西），但对「我上传了哪些资料」是错的：用户恰恰要看那些
    还没索引的文件。所以这里复用同一个 INVALID/None 判据，只把 searchable 那一关
    让开。默认仍然是**没有范围就停下**，不放大成全库。
    """
    scope = context.scope if context is not None else None
    if scope is None:
        raise ToolError(
            E_SCOPE_INVALID,
            "本次任务没有携带课程范围，已停止列取资料。请由界面侧指定范围后重试。",
        )
    if scope.is_invalid:
        raise ToolError(
            E_SCOPE_INVALID,
            scope.message or "本对话指定的课程均已失效，已停止列取资料。请重新选择课程。",
        )
    return scope


def narrow_listing_scope(
    context: "ToolContext | None", requested: Iterable[int] | None
) -> "CourseScope":
    """``listing_scope`` + 交集：模型只能缩小到授权范围内的课程。"""
    return _narrow_from(listing_scope(context), requested)


def _narrow_from(base: "CourseScope", requested: Iterable[int] | None) -> "CourseScope":
    """交集本体。两个入口共用同一份越界判据，避免两套规则漂移。"""
    picked = _clean(requested)
    if not picked:
        return base

    allowed = list(base.course_ids)
    allowed_set = set(allowed)
    rejected = [c for c in picked if c not in allowed_set]
    if rejected:
        # 文案与 4.3.2-B3 保持一致（既有用例与提示词都按这句话校准过）；
        # 「检索授权范围」就是会话范围的正式称呼，列资料用的是同一份范围。
        raise ToolError(
            E_SCOPE_NOT_ALLOWED,
            f"课程 {', '.join(str(c) for c in rejected)} 不在本对话的检索授权范围内"
            f"（可能不存在、未建索引，或用户本轮没勾选它），已拒绝检索。"
            "如需更换课程，请让用户在界面上调整课程范围；"
            "可先调用 list_courses 查看可用课程，不要猜测课程 ID。",
            details={"rejected": rejected, "allowed_course_ids": allowed},
        )
    return CourseScope(
        mode=SCOPE_SUBSET,
        requested=list(picked),
        course_ids=list(picked),
        invalid=[],
    )


def effective_scope(context: "ToolContext | None", requested: Iterable[int] | None) -> "CourseScope":
    """handler 用的一站式入口：从上下文取会话范围 → 交集 → 可用性判定。"""
    scope = context.scope if context is not None else None
    return narrow_scope(scope, requested)


def narrow_note(base: "CourseScope", effective: "CourseScope") -> str:
    """范围被缩小 / 有课程失效时给模型的说明。没变化就返回空串。

    为什么要专门提醒：模型以为"查了全部课程"而实际只查了两门，
    就会把"没找到"当成"资料里没有"，这是一个非常隐蔽的错答来源。
    """
    if effective.course_ids == base.course_ids and not base.has_invalid:
        return ""
    parts = [f"本次仅在 {len(effective.course_ids)} 门课程内检索（{effective.label}）"]
    if base.has_invalid:
        parts.append(f"另有 {len(base.invalid)} 门指定课程已失效未参与检索")
    return "；".join(parts) + "。未检索到的内容不代表知识库里没有。"
