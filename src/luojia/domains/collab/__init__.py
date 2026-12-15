"""Collab 领域（Phase 5.2 G6）：跨域工作的成果收口与统一查看。

## 为什么不 re-export

与 ``domains.km`` / ``domains.discovery`` / ``domains.learning`` / ``domains.research``
一致：调用方必须写全 ``from luojia.domains.collab.service import CollabService``。
``__init__`` 一旦 re-export，包级门面就把内部函数签名变成了隐式公共契约。

## 模块分工

| 模块 | 性质 | 职责 |
|---|---|---|
| ``service`` | 需要 db | 成果收口（校验 + 落库）、成果列表与明细 |

域与成果种类的归属表在根级纯常量模块 :mod:`luojia.domain_catalog`：
它同时被包内的 :mod:`luojia.agent.ledger` 需要，放这里会造成
agent（L2）反向依赖领域层（L4）。
"""
