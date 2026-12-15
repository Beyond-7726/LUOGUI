"""启动引导：应用启动时把「该跑但没人在跑」的任务捞起来。

## 为什么单独成一个模块

这段逻辑原来写在 ``app.py`` 的 ``@st.cache_resource`` 函数里。Stray 的后果是
**测试碰不到它**——而它恰好是一个真实缺陷的所在地（见下），只靠人工点应用
永远发现不了「关掉再打开，任务还是不动」。

挪出来后：判定逻辑是纯函数，依赖用参数注入，测试可以用假 recover/ensure
直接打靶；``app.py`` 只剩一行调用。

## 它修的是什么

旧实现只在 ``requeue_expired`` 计数非零时才拉 worker。而 ``requeue_expired``
只处理**租约过期**的 ``running``/``retrying``：

- ``waiting`` 任务从没设过租约，谈不上过期 ⇒ 计数 0
- 于是启动不拉 worker ⇒ 任务永远 ``waiting``
- 用户看到的是「上传后提示已交给后台，重启应用也一直等待中」

判据换成「还有多少任务等着被跑」（``pending``，与 worker 取任务的 SQL 同一口径），
就与「任务是哪种原因没在跑」解耦了。
"""

from __future__ import annotations

from typing import Any, Callable

from luojia.taskruntime import manager


def revive(
    db: Any,
    *,
    recover: Callable[[], dict[str, int]] | None = None,
    ensure: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """恢复中断任务并在有活时拉起 worker。

    返回 ``recover()`` 的计数，外加 ``worker``（本次是否确认有可用 worker）。
    表未初始化时返回 ``{"skipped": True}`` —— **不静默建表**。
    """
    from luojia.taskruntime.schema import is_initialized

    if not is_initialized(db):
        return {"skipped": True}

    counts = (recover or manager.recover)()
    if counts.get("requeued") or counts.get("pending"):
        counts["worker"] = bool((ensure or manager.ensure_worker)())
    return counts


__all__ = ["revive"]
