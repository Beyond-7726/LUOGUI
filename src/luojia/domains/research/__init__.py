"""Research 领域（G5）：研究项目、多资料综合、缺口发现、成果版本比较。

## 为什么不 re-export

与 ``domains.km`` / ``domains.discovery`` / ``domains.learning`` 一致：
调用方必须写全 ``from luojia.domains.research.service import ResearchService``，
避免包级门面把内部函数签名变成隐式公共契约。

## 模块分工

| 模块 | 性质 | 职责 |
|---|---|---|
| ``bibliography`` | 纯函数 | 文献元数据校验、去重、格式化（只保格式与来源，不保真伪） |
| ``findings`` | 纯函数 | 结论分档（有依据 / 假设）、缺口分档（缺失 / 不确定）、合并 |
| ``diff`` | 纯函数 | 成果版本的行级比较与一句话摘要 |
| ``service`` | 需要 db | facade：项目聚合、引用核验、落库、保存成果 |
"""
