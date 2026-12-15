"""Safe provider status categories; never expose provider response bodies.

RC7_FIX3 §P0-B：文案只说「发生了什么」，不把供应商侧的兼容性问题写成用户操作错误；
也不回显响应正文（可能含供应商内部信息或用户资料）。
"""
def http_error(status):
    return 'provider_quota_exhausted' if status==402 else 'provider_rate_limited' if status==429 else 'provider_auth_failed' if status in (401,403) else 'provider_http_error'


_MESSAGES = {
    'provider_quota_exhausted':'供应商返回账户额度不足，请检查供应商账户；这不是应用内预算。',
    'provider_rate_limited':'供应商暂时限制请求速率，请稍后再尝试。',
    'provider_auth_failed':'供应商拒绝验证，请检查模型配置里的 API Key 与地址。',
    'provider_http_error':'供应商接口返回错误，本次请求未完成；可在模型管理中「测试连接」查看真实原因。',
    'provider_protocol_failed':'模型返回的格式或身份不符合本次计划，未发布关系。',
    'provider_quote_not_in_sent_excerpt':'模型引用无法与本次原文逐字对应，未发布关系。',
    'model_mismatch':'供应商返回的模型名与请求的不一致（常见于代理或模型别名），本次结果未采用；这不是你的操作错误。',
    'returned_model_scope_mismatch':'供应商返回的模型名与请求的不一致，本次结果未采用；请检查模型名或代理设置。',
    'result_unknown':'请求已经发送，但结果尚未确认；不会自动重发。',
    # RC7_FIX4 §P0-A：授权范围校验的四种失败必须能说清是哪一侧不匹配。
    'actual_model_config_missing':'执行前读不到你当前选择的模型配置，本次请求没有发出。请重新选择模型后再试。',
    'actual_provider_config_missing':'执行前读不到模型所属的供应商，本次请求没有发出。请重新选择模型后再试。',
    'authorization_scope_mismatch':'你当前选择的供应商或模型，与本次授权时确认的范围不一致，请求没有发出。请重新预览并授权。',
    'provider_scope_mismatch':'执行时的模型与授权范围不一致，请求没有发出。请重新预览并授权。',
    'model_config_changed':'预览之后模型配置发生了变化，请求没有发出。请重新预览并授权。',
    'model_config_unavailable':'当前没有可用的对话模型配置，请先到模型管理添加并设为当前。',
}


def display_error(code):
    return _MESSAGES.get(code,'本次模型请求未完成（'+code+'），已有结果保留。')
