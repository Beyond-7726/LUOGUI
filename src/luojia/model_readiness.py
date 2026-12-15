"""模型就绪状态：只描述「已知 / 未知」，绝不据此禁用预览。

RC7_FIX3 §P0-A / §P0-C 的两条底线：

1. **未知模型名 = 待验证**，不是「不可用」。历史上用过的模型名（例如
   ``deepseek-flash``）只能写进开发日志，不能成为当前模型的准入条件。
2. **「已验证」的含义要收敛**：它只表示「用合成内容做过一次连接测试且通过」，
   **不代表**该模型兼容本应用的所有操作（工具调用、JSON 输出、长文本分段）。
   所以这里只给三态，不给「可用/不可用」这种能力承诺。

调用方拿到 :func:`readiness` 之后只做两件事：展示状态、在执行前再提示一次；
**任何页面都不得因为 ``state != 'verified'`` 而禁用预览按钮**。
"""

from __future__ import annotations

import re

STATE_VERIFIED = "verified"
STATE_FAILED = "failed"
STATE_UNVERIFIED = "unverified"

LABELS = {
    STATE_VERIFIED: "已验证",
    STATE_FAILED: "验证未通过",
    STATE_UNVERIFIED: "待验证",
}

#: 「已验证」的口径说明，避免用户理解成「所有操作都兼容」。
VERIFIED_SCOPE = "已验证只代表用合成内容做的连接测试通过，不代表所有操作都兼容。"


def _cfg_for(db, public, config_id):
    from luojia.model_configs import LLMConfigRepository

    repo = LLMConfigRepository(db)
    target = config_id if config_id is not None else (public or {}).get("config_id")
    if target is not None:
        try:
            cfg = repo.get(int(target))
        except (TypeError, ValueError):
            cfg = None
        # 指定了配置就只认这条：拿「当前配置」顶替会让状态和实际调用对象对不上。
        return cfg
    return repo.get_active()


def readiness(db, public=None, *, config_id=None) -> dict:
    """返回 ``{state,label,detail,provider,model,endpoint,checked_at}``。

    ``public`` 是 ``DailyOrganization.configuration()`` 那类公开摘要；
    传 ``config_id`` 可以指定某条配置（模型管理页用），否则跟随当前配置。
    """
    public = dict(public or {})
    cfg = _cfg_for(db, public, config_id)
    provider = public.get("provider") or (cfg.provider_key if cfg else "")
    model = public.get("model") or (cfg.model_id if cfg else "")
    endpoint = public.get("endpoint") or (cfg.base_url if cfg else "")

    if cfg is None:
        detail = "配置已不存在，无法判断连接状态。" if (public.get("config_id") or config_id) else "还没有选择当前模型，无法判断连接状态。"
        return dict(
            state=STATE_UNVERIFIED, label=LABELS[STATE_UNVERIFIED],
            detail=detail,
            provider=provider, model=model, endpoint=endpoint, checked_at=None,
        )

    if cfg.last_test_ok is None:
        state, detail = STATE_UNVERIFIED, "还没有用合成内容做过连接测试。可以先预览，执行前会再检查一次。"
    elif cfg.last_test_ok:
        state = STATE_VERIFIED
        detail = VERIFIED_SCOPE
        if cfg.last_test_at:
            detail = f"最近一次连接测试通过（{cfg.last_test_at}）。" + VERIFIED_SCOPE
    else:
        state = STATE_FAILED
        detail = cfg.last_test_msg or "最近一次连接测试未通过，原因未记录。"

    return dict(
        state=state, label=LABELS[state], detail=detail,
        provider=provider, model=model, endpoint=endpoint,
        checked_at=cfg.last_test_at,
    )


def preview_notice(status: dict) -> str | None:
    """预览阶段的提示语：只解释，不拦截。"""
    state = (status or {}).get("state")
    if state == STATE_FAILED:
        return (
            "这个模型上次连接测试没通过：" + str((status or {}).get("detail") or "")
            + "　预览不会发送任何资料；确认执行时会再检查一次，失败会显示供应商返回的真实原因。"
        )
    if state == STATE_UNVERIFIED:
        return (
            "这个模型还没有验证过（" + str((status or {}).get("model") or "未命名")
            + "）。预览只在本机构造发送内容，不会发出；确认执行时会先检查地址、模型和授权。"
        )
    return None


def execution_notice(status: dict) -> str | None:
    """执行前的提示语：让用户自己决定是否继续，而不是替用户判定不可用。"""
    state = (status or {}).get("state")
    if state == STATE_VERIFIED:
        return None
    if state == STATE_FAILED:
        return (
            "这个模型上次连接测试未通过，本次调用很可能同样失败。"
            "你仍然可以继续，失败时会显示供应商返回的真实错误。"
        )
    return "这个模型尚未验证，本次调用可能失败或返回不符合格式的内容。你仍然可以继续。"


# ------------------------------------------------------------------ 模型名比对
_ORG_PREFIX = re.compile(r"^[a-z0-9._-]+/")
_VERSION_SUFFIX = re.compile(r"-(latest|preview|stable|exp)$|-\d{4}-\d{2}-\d{2}$|-\d{4,8}$")


def normalize_model_name(name) -> str:
    """把模型名归一成可比形态：去组织前缀、统一分隔符、去版本尾巴。

    ``deepseek-ai/DeepSeek-V3`` / ``deepseek_v3`` / ``DeepSeek-V3-0324`` 归一后都能对上。
    """
    value = str(name or "").strip().lower()
    value = _ORG_PREFIX.sub("", value)
    value = value.replace("_", "-").replace(" ", "-")
    value = _VERSION_SUFFIX.sub("", value)
    return value.strip("-")


def model_aliases_compatible(requested, returned) -> bool:
    """供应商返回的模型名与请求的是否属于同一个模型的不同写法。

    ⚠️ 2026-12-08 真实接口实测：DeepSeek 官方把 ``deepseek-chat`` 与
    ``deepseek-reasoner`` 都回写成 ``deepseek-flash``，两边名字**没有任何包含关系**。
    因此这个函数**不能**用来决定「调用是否有效」——只用于界面提示
    （「供应商返回的是 X」），任何一处都不许拿它当准入条件。

    保留它是因为「同一模型的版本尾巴 / 组织前缀」这类比对仍有展示价值。
    """
    if not isinstance(returned, str) or not returned.strip():
        return False
    a, b = normalize_model_name(requested), normalize_model_name(returned)
    if not a or not b:
        return False
    if a == b:
        return True
    return a in b or b in a
