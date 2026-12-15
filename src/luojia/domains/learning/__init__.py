"""Learning 领域（G4）：学习路径、讲解、练习、掌握度与复习。

## 为什么这个包不 re-export 任何东西

与 ``domains.km`` / ``domains.discovery`` 一致：调用方必须写明
``from luojia.domains.learning.service import LearningService``。
``__init__`` 一旦 re-export，就形成「包级门面」，改一个内部函数签名会悄悄
影响所有 ``from luojia.domains.learning import X`` 的地方，
而 ``import`` 白名单却看不到这些依赖。

## 模块分工

| 模块 | 性质 | 职责 |
|---|---|---|
| ``curriculum`` | 纯函数 | 目标拆解、路径排序、掌握度公式、复习间隔 |
| ``practice`` | 纯函数 | 题目结构校验、判分、零资料兜底出题 |
| ``sources`` | 需要 db | 三种来源标识与引用核验（唯一裁决处） |
| ``service`` | 需要 db | facade：落库、串流程、算掌握度快照 |
"""
