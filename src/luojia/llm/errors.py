"""把 SDK 异常翻译成用户能看懂的中文诊断。

每一类错误都给出：发生了什么 + 大概原因 + 建议动作。
用户自己填 Base URL 时，最常见的错误就是地址写错、路径少了 /v1、
模型名不存在、密钥无效、账户没余额——这几种要能一眼分辨。
"""

from __future__ import annotations

from dataclasses import dataclass

import openai

from luojia.redact import redact


@dataclass(slots=True)
class LLMError:
    """结构化错误信息。"""

    title: str          # 一句话结论
    detail: str         # 技术细节（原始报错）
    hint: str           # 建议动作
    status_code: int | None = None
    raw_type: str = ""

    @property
    def summary(self) -> str:
        return f"{self.title}｜{self.hint}" if self.hint else self.title


def _extract_body(exc: Exception) -> str:
    """从 APIStatusError 中尽量提取服务端返回的 message。"""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            for key in ("message", "msg", "detail"):
                if err.get(key):
                    return str(err[key])
        for key in ("message", "msg", "detail", "error"):
            if body.get(key):
                return str(body[key])
    msg = getattr(exc, "message", None)
    if msg:
        return str(msg)
    return str(exc)


def describe_exception(exc: Exception, base_url: str = "", model: str = "") -> LLMError:
    """把异常映射为带建议的中文诊断。"""
    target = base_url or "接口地址"
    raw = _extract_body(exc)
    raw = raw[:600]
    # 脱敏收口（Phase 4.3.2-A）：_extract_body 的最后兜底是 str(exc)，
    # 连接类/上游包装异常可能带完整请求 URL —— Gemini 把 Key 拼在 URL 上
    # （client._gemini_url），不脱敏就会经 detail 存进 messages.error 并显示到界面。
    raw = redact(raw)

    if getattr(exc,'status_code',None)==402:
        return LLMError(title='供应商账户额度不足（402）',detail=raw,hint='请检查供应商账户余额或调用配额。',status_code=402,raw_type='quota_exhausted')

    if isinstance(exc, openai.AuthenticationError):
        return LLMError(
            title="API Key 无效或未授权（401）",
            detail=raw,
            hint="检查密钥是否完整复制、有无多余空格；确认该密钥属于此 Base URL 对应的平台。",
            status_code=401,
            raw_type="authentication",
        )

    if isinstance(exc, openai.PermissionDeniedError):
        return LLMError(
            title="密钥无权访问该资源（403）",
            detail=raw,
            hint="该 API Key 可能未开通此模型，或账户被限制。请到平台控制台确认权限。",
            status_code=403,
            raw_type="permission",
        )

    if isinstance(exc, openai.NotFoundError):
        return LLMError(
            title="接口或模型不存在（404）",
            detail=raw,
            hint=(
                f"确认 Base URL 是否正确（是否少了 /v1 之类的路径），"
                f"以及 Model ID「{model or '未填'}」是否在平台上存在。"
            ),
            status_code=404,
            raw_type="not_found",
        )

    if isinstance(exc, openai.RateLimitError):
        return LLMError(
            title="请求被限流或额度不足（429）",
            detail=raw,
            hint="可能是调用过快，也可能是账户余额/免费额度已用尽。稍后重试或充值后再试。",
            status_code=429,
            raw_type="rate_limit",
        )

    if isinstance(exc, openai.BadRequestError):
        return LLMError(
            title="请求参数被拒绝（400）",
            detail=raw,
            hint=(
                f"常见原因是模型名不匹配或该模型不支持当前参数。"
                f"请确认 Model ID「{model or '未填'}」拼写正确。"
            ),
            status_code=400,
            raw_type="bad_request",
        )

    if isinstance(exc, openai.APITimeoutError):
        return LLMError(
            title="请求超时",
            detail=raw,
            hint=f"网络到 {target} 太慢或被拦截。可适当调大超时时间，或检查代理设置。",
            status_code=None,
            raw_type="timeout",
        )

    if isinstance(exc, openai.APIConnectionError):
        text = str(exc).lower()
        if "ssl" in text or "certificate" in text:
            hint = "证书校验失败。若使用公司代理或自签证书，请检查系统证书链。"
        elif "name or service not known" in text or "getaddrinfo" in text or "nameresolution" in text:
            hint = f"域名无法解析。请检查 {target} 是否拼写正确、本机网络是否可用。"
        elif "connection refused" in text or "actively refused" in text:
            hint = (
                f"{target} 拒绝连接。若填的是本机地址，请确认服务已启动"
                "（例如 Ollama 需先运行 ollama serve）。"
            )
        elif "127.0.0.1" in target or "localhost" in target:
            hint = "本地服务未启动，或端口不对。请先启动本地推理服务再测试。"
        else:
            hint = f"无法连接到 {target}。检查地址、端口、网络或代理设置。"
        return LLMError(
            title="无法连接到接口地址",
            detail=raw,
            hint=hint,
            status_code=None,
            raw_type="connection",
        )

    if isinstance(exc, openai.InternalServerError):
        return LLMError(
            title="服务端内部错误（5xx）",
            detail=raw,
            hint="对方服务暂时异常，通常与本地配置无关。稍后重试。",
            status_code=getattr(exc, "status_code", None),
            raw_type="server_error",
        )

    if isinstance(exc, openai.APIStatusError):
        code = getattr(exc, "status_code", None)
        return LLMError(
            title=f"接口返回异常状态（{code}）",
            detail=raw,
            hint="对方返回了非 2xx 响应。可对照上面的原始信息判断是参数还是服务端问题。",
            status_code=code,
            raw_type="status",
        )

    if isinstance(exc, ValueError):
        return LLMError(
            title="配置不完整",
            detail=raw,
            hint="请检查 Base URL、API Key、Model ID 是否都已填写。",
            status_code=None,
            raw_type="config",
        )

    return LLMError(
        title="调用失败",
        detail=f"{type(exc).__name__}: {raw}",
        hint="请对照原始信息排查；若信息不足，可尝试更换模型或接口地址。",
        status_code=None,
        raw_type=type(exc).__name__,
    )
