"""KM（Knowledge Management）域。

* :mod:`luojia.domains.km.page_quality` —— 逐页质量（纯函数，只依赖 ``quality``）
* :mod:`luojia.domains.km.ocr` —— OCR 能力探测与降级（不启动进程）
* :mod:`luojia.domains.km.service` —— facade（会拖进数据库层，必须显式导入）

前两个刻意不 import 数据库，所以界面与报告可以直接用；``service`` 留到最后
由工具层/页面显式导入，避免 ``import luojia.domains.km`` 就把 sqlite3 带进
Agent 包（``tests/test_agent_safety.py`` 的 AST 尺子会红）。
"""
