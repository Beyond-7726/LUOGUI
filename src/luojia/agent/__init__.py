"""珞珈智学 Agent 层（Phase 4.3.2 起）。

Agent 只允许通过本包的 :class:`~luojia.agent.registry.ToolRegistry` 触达本地能力，
而工具本身全部只读、全部本地执行。

本包的**硬性自我约束**（由 ``tests/test_agent_safety.py`` 做 AST 扫描守住）：

* 不出现 ``eval`` / ``exec`` / ``compile`` / ``open`` / ``getattr`` / ``__import__``
  —— 工具是编译期常量，分发是函数直接调用，不存在"按模型给的字符串找东西"；
* 不 import ``sqlite3`` / ``chromadb`` / ``luojia.vector_store`` / ``luojia.embeddings``
  / ``luojia.db`` —— 检索唯一入口是 ``Retriever.search_in_scope``（在检索层内部）；
* 不 import ``luojia.security`` / ``luojia.model_configs`` —— Agent 代码**拿不到密钥**，
  也拿不到模型配置清单（否则等于允许"换个模型配置去试"）；
* 不 import ``os`` / ``pathlib`` / ``subprocess`` / ``socket`` / ``importlib``
  —— 不落盘、不出网、不起进程。

导入策略：本 ``__init__`` **故意不 import** :mod:`luojia.agent.scope`
（它要拉 ``luojia.retrieval`` → chromadb，启动会变慢）。
需要范围交集的地方请显式 ``from luojia.agent.scope import effective_scope``。
"""

from __future__ import annotations

from luojia.agent.guard import detect_injection, note_for, scan_text
from luojia.agent.registry import (
    E_JSON_INVALID,
    E_MISSING_PARAM,
    E_NOT_IMPLEMENTED,
    E_NOT_OBJECT,
    E_SCOPE_INVALID,
    E_SCOPE_NOT_ALLOWED,
    E_TOOL_DISABLED,
    E_TOOL_FAILED,
    E_TYPE_MISMATCH,
    E_UNKNOWN_PARAM,
    E_UNKNOWN_TOOL,
    ToolContext,
    ToolError,
    ToolRegistry,
    ToolSpec,
    ToolSpecError,
    not_implemented,
)
from luojia.agent.schemas import ALL_SCHEMAS, SCHEMA_BY_NAME
from luojia.agent.tools import REGISTRY, IMPLEMENTATION_STATUS, build_registry

__all__ = [
    "ALL_SCHEMAS",
    "IMPLEMENTATION_STATUS",
    "REGISTRY",
    "SCHEMA_BY_NAME",
    "E_JSON_INVALID",
    "E_MISSING_PARAM",
    "E_NOT_IMPLEMENTED",
    "E_NOT_OBJECT",
    "E_SCOPE_INVALID",
    "E_SCOPE_NOT_ALLOWED",
    "E_TOOL_DISABLED",
    "E_TOOL_FAILED",
    "E_TYPE_MISMATCH",
    "E_UNKNOWN_PARAM",
    "E_UNKNOWN_TOOL",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "ToolSpecError",
    "build_registry",
    "detect_injection",
    "note_for",
    "not_implemented",
    "scan_text",
]
