"""一次授权、长期有效：云外发确认的「自动授权」开关。

为什么要有这个开关：

AI 分析每次都要「预览 → 勾选 → 授权 → 再点开始」，四次点击换一次结果，
用户会干脆不用。但直接删掉确认又不行——那等于把资料默认发到云端。

所以折中成：**确认一次，记住选择**。开关打开后同类分析不再逐次确认，
但发送范围仍然逐字显示在预览里，预算与单次请求的约束一条不减。

默认开启：应用内的 AI 分析面向本机用户自己的资料，逐次确认的收益
远小于它带来的摩擦。用户可以随时在预览页或设置里关闭。
"""

from __future__ import annotations

#: ``app_settings`` 里的键。值为 ``"0"`` 表示逐次确认，其它值表示自动授权。
KEY = "cloud_auto_authorize"


def auto_authorize(db) -> bool:
    """读开关。缺省为开启（见模块说明）。"""
    return str(db.get_setting(KEY, "1")).strip() != "0"


def set_auto_authorize(db, enabled: bool) -> None:
    db.set_setting(KEY, "1" if enabled else "0")


__all__ = ["KEY", "auto_authorize", "set_auto_authorize"]
