"""Task Runtime：统一后台任务系统（Phase 5.2 G1.2）。

对外只有四个概念：

- :func:`luojia.taskruntime.manager.submit` 提交任务
- :func:`luojia.taskruntime.manager.recover` 启动恢复
- :class:`luojia.taskruntime.store.TaskStore` 读任务状态
- :func:`luojia.taskruntime.engine.register` 注册新的任务类型

执行体是独立进程（``luojia.taskruntime.worker``），不随页面生命周期结束。
"""

from luojia.taskruntime import discovery_task, engine, handlers, manager
from luojia.taskruntime.schema import SchemaNotInitialized, ensure_schema, is_initialized
from luojia.taskruntime.store import (
    LEASE_SECONDS,
    MAX_ATTEMPT,
    LeaseLost,
    StateRejected,
    TaskNotFound,
    TaskStore,
    default_db_path,
)

__all__ = [
    "LEASE_SECONDS",
    "MAX_ATTEMPT",
    "LeaseLost",
    "SchemaNotInitialized",
    "StateRejected",
    "TaskNotFound",
    "TaskStore",
    "default_db_path",
    "discovery_task",
    "engine",
    "ensure_schema",
    "handlers",
    "is_initialized",
    "manager",
]
