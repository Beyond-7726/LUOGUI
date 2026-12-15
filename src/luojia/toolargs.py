"""tool_call ``arguments`` 的安全解析（纯标准库，零项目依赖）。

**为什么单独成模块**（Phase 4.3.2-A 实测后的解耦，别顺手删掉这层）：
这个函数原本住在 ``llm/client.py``。``agent/registry.py`` 要复用它，而
``import luojia.llm.client`` 会先执行 ``luojia/llm/__init__.py``，后者又拉起
``llm/errors.py`` 的顶层 ``import openai`` —— 实测 ``import luojia.agent`` 因此
从约 0.26s 涨到 **1.70s**（``import openai`` 单独就 1.44s）。

更要紧的是依赖方向：**参数校验层不应该需要模型 SDK**。Registry 拿到的是
一段已经落到本地的 JSON 字符串，跟"用哪家模型"毫无关系；让它经由 ``llm``
包进来，等于把 openai 的导入成本与版本风险塞进了 Agent 的每一次调用路径，
``agent`` 层"不直接依赖模型 SDK"这条守门也会变成只在字面上成立。

所以依赖方向定死为：

    agent/registry.py  ->  luojia.toolargs          （纯解析）
    llm/client.py      ->  luojia.toolargs          （同一实现，单一事实源）

``client.py`` 仍以 ``from luojia.toolargs import ...`` 把这几个名字带进自己的
命名空间，``from luojia.llm.client import parse_tool_arguments`` 的老写法照旧
可用（Phase 4.3.1-A 的 49 项测试导入路径不变）。
"""

from __future__ import annotations

import json

__all__ = ["parse_tool_arguments"]

# 原始 arguments 的留痕上限：够排查，又不会把 trace/日志撑爆
_ARGS_RAW_CAP = 2000


def _strip_json_fence(raw: str) -> str:
    """剥掉 ```json …``` 包裹（部分国产模型与自建网关会把参数放进代码块）。"""
    text = raw.strip()
    if not text.startswith("```"):
        return text
    first, _, rest = text.partition("\n")
    if not rest:                      # 单行畸形写法：```{...}```
        return text.strip("`").strip()
    if rest.rstrip().endswith("```"):
        rest = rest.rstrip()[:-3]
    return rest.strip()


def parse_tool_arguments(raw: object) -> tuple[dict, str | None, str]:
    """安全解析 tool_call 的 ``arguments``。

    返回 ``(参数字典, 错误码, 原始串留痕)``，**任何输入都不抛异常**。
    工具参数是模型生成的：非法 JSON、被 ``max_tokens`` 截断、被塞进代码块、
    无参工具给空串，全是常态。上层要的是"把结构化错误回给模型让它改"，
    不是让整条任务链崩在这里。

    错误码：
        ``None``             解析成功（无参工具的空串也算成功，返回 ``{}``）
        ``json_invalid``     JSON 语法错误或被截断
        ``not_object``       是合法 JSON 但不是对象（如 ``[1, 2]``）
        ``type_unsupported`` 既不是字符串也不是对象
    """
    if raw is None or raw == "":
        return {}, None, ""
    if isinstance(raw, dict):
        return dict(raw), None, json.dumps(raw, ensure_ascii=False)[:_ARGS_RAW_CAP]
    if not isinstance(raw, str):
        return {}, "type_unsupported", str(raw)[:_ARGS_RAW_CAP]

    text = _strip_json_fence(raw)
    if not text:
        return {}, None, raw[:_ARGS_RAW_CAP]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}, "json_invalid", raw[:_ARGS_RAW_CAP]
    if not isinstance(data, dict):
        return {}, "not_object", raw[:_ARGS_RAW_CAP]
    return data, None, raw[:_ARGS_RAW_CAP]
