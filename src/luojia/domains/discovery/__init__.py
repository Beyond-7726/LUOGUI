"""Discovery 领域（知识发现）。

与 ``domains.km`` 同样的约定：包根**不 re-export** 任何实现模块，
避免 ``import luojia.domains`` 把 sqlite3 / chromadb 拖进 ``luojia.agent``
的 import 图（``tests/test_agent_safety.py`` 的 AST 尺子盯着这件事）。
"""
