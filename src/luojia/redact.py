"""密钥脱敏：日志、Agent 留痕、界面展示**共用同一份规则**。

为什么要单独一个模块（Phase 4.3.0 方案 §9.5）
------------------------------------------
原先只有 ``logging_config.SecretFilter`` 一处脱敏，有两个够得着的漏洞：

1. **它看不见不经过 logging 的写入。** ``messages.trace_json`` 与
   ``messages.error`` 是直接写进 SQLite 的，日志 filter 永远碰不到，
   而这两处都会原样显示到界面上。
2. **规则太少。** 原来只有三条（``sk-`` / ``Bearer`` / ``api[_-]?key``），
   匹配不到 Gemini 的 ``AIza…``、URL 上的 ``?key=``（``api`` 不是必需前缀）、
   智谱的 ``id.secret`` 双段形态、自建网关常见的 ``token=``。

所以把规则抽成这一个模块：日志 filter、trace 落库前、UI 展示**调用同一个函数**，
避免两套规则各自漂移（改一处漏一处 —— 这是专家级事故最常见的来源）。

用法
----
    from luojia.redact import redact, redact_obj

    detail = redact(exc_text)          # 单条字符串（异常文本、错误提示）
    safe   = redact_obj(args_dict)     # 整个参数结构（trace 落库前）

刻意**不做**的事：本模块不判断"这段文本是不是密钥"，只做模式替换。
知识库原文里完全可能出现 ``api_key=example`` 这种示例代码，
是否要对某类内容脱敏由**调用方**决定（见 ``agent/registry.py``：
错误信息脱敏，检索到的原文不脱敏 —— 方案 §9.4「不做静默改写」）。
"""

from __future__ import annotations

import re

MASK = "***"

#: ``(规则, 替换式)``。**顺序有意义**：先具体后宽泛，
#: 例如 ``Bearer abc.def`` 必须先被 Bearer 规则处理，才不会落进"双段形态"规则。
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # --- 原有三条（logging_config.SecretFilter 原样搬入，行为保持兼容）---
    (re.compile(r"(sk-[A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]+"), r"\1" + MASK),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"(api[_-]?key[\"'\s:=]+)[A-Za-z0-9_\-]{8,}", re.IGNORECASE), r"\1" + MASK),
    # --- Phase 4.3.2-A 补的四个缺口 ---
    # Google / Gemini：AIza 前缀
    (re.compile(r"(AIza)[A-Za-z0-9_\-]{20,}"), r"\1" + MASK),
    # Key 拼在 URL 查询串上（Gemini 走 ?key=xxx，见 llm/client.py 的 _gemini_url）
    (re.compile(r"([?&](?:api[_-]?)?key=)[^&\s\"'<>]+", re.IGNORECASE), r"\1" + MASK),
    # 自建 / 国产网关常见 token=xxx。要求出现 = 或 :，
    # 否则英文正常句子（"token processing"）会被误伤。
    (re.compile(r"((?:access[_-]?)?token[\"']?\s*[=:]\s*[\"']?)[A-Za-z0-9_\-\.]{8,}", re.IGNORECASE), r"\1" + MASK),
    # 智谱的 ``id.secret`` 双段形态：两段都够长才算，避免把 ``1.2.3``、
    # ``notes.pdf`` 这类正常文本打掉。
    (re.compile(r"\b([A-Za-z0-9]{16,32})\.([A-Za-z0-9_\-]{24,64})\b"), r"\1." + MASK),
)


def redact(value: object) -> str:
    """把任意输入转成字符串并抹掉疑似密钥。**任何输入都不抛异常**。"""
    if isinstance(value, str):
        text = value
    elif value is None:
        return ""
    else:
        text = str(value)
    if not text:
        return text
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_obj(value: object) -> object:
    """递归脱敏：字典的**键和值**、列表的每个元素都过一遍 ``redact``。

    给 trace 落库前用（``agent/trace.py``，Phase 4.3.3）——模型有概率把
    用户任务里写的 Key 复制进工具参数，而参数会以 JSON 形式存进
    ``messages.trace_json``，那条路径不经过日志 filter。
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(k): redact_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v) for v in value]
    return value
