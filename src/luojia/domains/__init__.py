"""L4 业务领域层。

四个域（KM / Discovery / Learning / Research）各自只暴露一个 facade，
内部可以依赖 L5（``db`` / ``repositories`` / ``indexing`` 等），
但**不允许**反过来被 L5 依赖，也不允许 ``taskruntime`` 依赖它们
（任务系统只管调度，不认识业务）。

``__init__`` 刻意不 re-export 任何东西：领域模块会拖进 ``sqlite3`` /
``chromadb``，而 ``luojia.agent`` 有 AST 尺子禁止间接依赖它们。
让调用方必须显式 ``from luojia.domains.km.service import KMService``，
依赖方向就一眼看得见。
"""
