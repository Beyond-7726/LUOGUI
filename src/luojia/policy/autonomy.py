"""L6 策略层：工具自主度裁决。

## 为什么必须有这一层

任务书 §7.3 要求「普通 AI 请求不得反复要求用户授权」，同时要求
「删除等不可逆操作必须确认」。这两条不矛盾，但它们**不能由模型自己决定**：

- 如果「是否需要确认」是工具参数，模型可以传 ``confirm=true`` 自我授权；
- 如果每个写工具各写一套判断，迟早出现「两个工具对同一操作给出相反结论」。

所以把级别写进 **ToolSpec 声明**（代码常量），把裁决放这里（纯函数），
模型两头都碰不到。Schema 里也不出现任何「是否允许」类参数——
`tests/test_agent_safety.py` 会扫描禁用参数名，`policy` 不参与模型可见契约。

## 三级语义

| 级别 | 含义 | 谁决定 |
|---|---|---|
| ``AUTO`` | 可撤销、只产草稿、或只影响本机索引，直接执行 | 代码声明 |
| ``CONFIRM`` | 不可逆或影响用户数据，必须本次任务内已被用户确认 | 用户在界面确认 |
| ``FORBIDDEN`` | 结构上不允许 Agent 触发（不出现在模型 tools 里） | 代码声明 |

``CONFIRM`` 的确认凭据放在 :class:`luojia.agent.registry.ToolContext`
（运行期上下文，由 UI 构造），模型无法写入。

## 确认粒度：一次调用一个凭据

Phase 5.2 G1.3 的凭据是「工具名」，``confirmed_tools={"delete_documents"}``
就等于在整个任务里放行了这个工具。G2 引入第一个真正不可逆的工具
（``delete_documents``）后，这个粒度是不够的：

> 用户看完确认卡片，确认「删掉第 3、5 份」。模型随后在同一个任务里再调一次
> ``delete_documents([7, 9, 11])``——凭据还在，照样放行。

用户从未看过第二次调用的卡片，却承担了它的后果。所以 CONFIRM 的凭据改成
**一次调用一个**：``"<工具名>#<参数指纹>"``。指纹由:func:`call_fingerprint`
从「规范化后的参数」算出，用户确认哪一次就只放行哪一次。裸工具名对 CONFIRM
**不再生效**（对 AUTO 无影响，AUTO 根本不看凭据）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, Mapping


class Autonomy(str, Enum):
    """工具的自主度级别。继承 ``str`` 便于直接进 JSON / 日志。"""

    AUTO = "auto"
    CONFIRM = "confirm"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True, slots=True)
class Verdict:
    """一次裁决结果。``reason`` 会原样进工具错误信息，所以要能被人看懂。"""

    allowed: bool
    level: Autonomy
    reason: str = ""


def _canonical(value: Any) -> Any:
    """把参数整理成稳定的可比较形态。

    * 字典按键排序（模型生成参数时键序不稳定）；
    * 标量数组排序——``document_ids: [5, 3]`` 与 ``[3, 5]`` 对删除来说是同一批，
      排序能避免「用户明明确认了，却因为模型换了个顺序而指纹对不上」；
    * 只对「全是标量」的数组排序：混合结构（理论上不该出现）保持原序，
      免得把有顺序语义的东西排乱。
    """
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        items = [_canonical(v) for v in value]
        if all(isinstance(v, (str, int, float, bool)) or v is None for v in items):
            return sorted(items, key=lambda v: (type(v).__name__, str(v)))
        return items
    return value


def call_fingerprint(tool_name: str, arguments: Mapping[str, Any] | None) -> str:
    """一次调用的稳定指纹：``<工具名>`` + 规范化参数的 SHA-256 前 16 位。

    用哈希而不是把参数拼进凭据串：凭据会被写进界面状态与日志，
    参数里可能带着用户想删的资料名，没必要到处留一份。
    """
    payload = json.dumps(_canonical(dict(arguments or {})), ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(f"{tool_name}\x00{payload}".encode("utf-8")).hexdigest()
    return digest[:16]


def decide(
    tool_name: str,
    level: Autonomy | None,
    *,
    confirmed: Iterable[str] = (),
    fingerprint: str | None = None,
) -> Verdict:
    """裁决一次工具调用。

    ``level is None`` 表示**只读工具**：不需要授权，直接放行。
    只读工具也走这条路，是为了让「读不需要审批」成为显式结论，
    而不是靠调用方记得跳过裁决。
    """
    if level is None or level == Autonomy.AUTO:
        return Verdict(True, level or Autonomy.AUTO)

    if level == Autonomy.FORBIDDEN:
        return Verdict(
            False, level, f"「{tool_name}」属于禁止由 Agent 触发的操作，请用户在界面手动完成"
        )

    # CONFIRM：只认「工具名#指纹」。裸工具名在这里**故意不生效**——
    # 它代表「整个任务内放行该工具」，正是上面 docstring 里那个越权场景。
    tokens = set(confirmed)
    if fingerprint and f"{tool_name}#{fingerprint}" in tokens:
        return Verdict(True, level)
    if tool_name in tokens:
        # 用户确认过这个工具，但不是**这一次调用**（或调用方没算指纹）。
        # 单独给一句话：模型看到「需要确认」和「这次没被确认」会做出
        # 不同的下一步动作，含糊其辞会让它反复重试同一次调用。
        return Verdict(
            False,
            level,
            f"「{tool_name}」需要按单次操作确认，仅凭工具名不足以放行；"
            "请让用户在下一次操作上确认。",
        )

    return Verdict(
        False,
        level,
        f"「{tool_name}」会改动你的资料，需要你先确认；"
        "当前任务未获得确认，本次不执行。请向用户说明将要做什么并请其在界面确认。",
    )


__all__ = ["Autonomy", "Verdict", "call_fingerprint", "decide"]
