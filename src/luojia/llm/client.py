"""多协议适配层：把三种协议统一成同一个调用接口。

对外只暴露：
    test_connection(...) -> TestResult
    chat(...)            -> ChatResult
异常处理统一走 errors.describe_exception。

内部按 protocol 分发到 openai / anthropic / gemini 三个实现。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import httpx

from luojia.providers import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_GEMINI,
    PROTOCOL_OPENAI,
    get_provider,
)
# 参数解析实现搬到 luojia.toolargs（见该模块 docstring：让 agent 层不必经由本模块
# 拉起 openai）。这里保留导入即 re-export，`from luojia.llm.client import
# parse_tool_arguments` 的老调用与既有测试导入路径都不受影响。
from luojia.toolargs import parse_tool_arguments  # noqa: F401

ANTHROPIC_VERSION = "2023-06-01"


# ------------------------------------------------------------------ 结果
@dataclass(slots=True)
class TestResult:
    ok: bool
    message: str = ""
    detail: str = ""
    hint: str = ""
    latency_ms: int = 0
    model_reply: str = ""
    resolved_model: str = ""
    requested_model: str = ""
    status_code: int | None = None
    # RC7_FIX4 §P0-B：「API 连通」≠「返回了有效内容」≠「真实任务执行成功」。
    # 空返回时 ok=False（不得显示成「已验证」），但 connected=True 保留「接口确实通了」这一事实。
    connected: bool = True
    # 供应商实际报告的用量；未报告时保持 None，界面显示「用量暂不可获取」，绝不编数。
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @classmethod
    def success(
        cls, message: str, latency_ms: int = 0, model_reply: str = "", resolved_model: str = "",
        *, prompt_tokens: int | None = None, completion_tokens: int | None = None,
    ) -> "TestResult":
        return cls(
            ok=True,
            message=message,
            latency_ms=latency_ms,
            model_reply=model_reply,
            resolved_model=resolved_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )


def _reported_tokens(prompt, completion) -> tuple[int | None, int | None]:
    """只接受供应商真的报了的非负整数；其余一律 None（界面显示「用量暂不可获取」）。"""
    def ok(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return (prompt if ok(prompt) else None), (completion if ok(completion) else None)


@dataclass(slots=True)
class ChatResult:
    content: str
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    finish_reason: str = ""
    # 工具调用列表（Phase 4.3.1-A 起填充；结构见 parse_tool_calls 文档串）。
    # 字段位置与默认值不变，普通问答路径恒为 []，老调用点无需改动。
    tool_calls: list[dict] = field(default_factory=list)
    # ---- Phase 4.3.2-D（StudyAgent 主循环）最小新增，均默认 None，老调用点零改动 ----
    # 原始 assistant 消息快照，**仅用于协议往返**（DeepSeek 思考模式后续请求必须
    # 原样回传）。形状：{"role": "assistant", "content": ..., "tool_calls": [...] | 缺省,
    # "reasoning_content": str | 缺省}。content / tool_calls 为原值；tool_call_id
    # 绝不截断 / 重生成 / 改写，仅在供应商漏给 id 时按与 parse_tool_calls 相同的
    # 策略补 call_<i>。reasoning_content 不进 UI、不进普通日志、不进 trace_json、
    # 不作引用、不作最终回答（由 runner 与测试共同钉死）。
    assistant_message: dict | None = None
    # 服务返回的用量原始 dict。**None = 服务没给 usage（未知），不得伪装成 0**；
    # 有值时通常含 prompt_tokens / completion_tokens / total_tokens。
    # 旧字段 prompt_tokens / completion_tokens 语义不变（缺失仍为 0），
    # Agent 预算统计一律读本字段。
    usage: dict | None = None
    usage_call_id: str | None = None


# ------------------------------------------------------------------ 工具调用
class ToolCallingNotSupported(ValueError):
    """请求了工具调用，但该协议分支还没有工具支持。

    刻意**报错而不是静默忽略**：静默忽略等于「告诉上层工具已就绪、但模型
    永远收不到工具」，表现为 Agent 循环空转或凭空作答——比一次异常难查得多。
    """


# 原始 arguments 的解析（_ARGS_RAW_CAP / _strip_json_fence / parse_tool_arguments）
# 已整体搬迁至 luojia.toolargs，AST 与搬迁前逐字一致；本模块顶部 re-export。


def _as_dict(obj: object) -> dict:
    """SDK 返回的是 pydantic 对象，网关/测试替身可能直接给 dict，这里统一成 dict。"""
    if isinstance(obj, dict):
        return obj
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            data = dump()
        except Exception:  # noqa: BLE001 - 容错解析，绝不因单个字段炸整条链路
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def parse_tool_calls(message: object) -> list[dict]:
    """把 OpenAI 形态的 ``message.tool_calls`` 规范成内部统一结构。

    内部规范（Phase 4.3.0 方案 §3.4，OpenAI ``tool_calls`` 为规范格式）::

        [{"id": "call_3", "type": "function", "name": "search_knowledge",
          "arguments": {"query": "指针 链表"},          # 已解析；失败为 {}
          "arguments_error": None,                      # 或 json_invalid 等错误码
          "arguments_raw": '{"query": "指针 链表"}'}]   # 截断留痕，供排查与回灌

    缺失字段**补齐而不报错**：``id`` 缺失时按序号合成 ``call_<i>``（后续消息
    回填 ``tool_call_id`` 必须有一致 id）；``name`` 缺失留空串，由上层按
    "未知工具"处理——协议层不做语义判断。
    """
    raw_calls = getattr(message, "tool_calls", None)
    if not isinstance(raw_calls, (list, tuple)):
        return []
    calls: list[dict] = []
    for i, item in enumerate(raw_calls):
        call = _as_dict(item)
        function = _as_dict(call.get("function"))
        arguments, error, raw = parse_tool_arguments(function.get("arguments"))
        calls.append({
            "id": str(call.get("id") or f"call_{i}"),
            "type": str(call.get("type") or "function"),
            "name": str(function.get("name") or ""),
            "arguments": arguments,
            "arguments_error": error,
            "arguments_raw": raw,
        })
    return calls


# ------------------------------------------------------------------ 原始消息快照（Phase 4.3.2-D）
def build_assistant_message(message: object) -> dict | None:
    """把 SDK 的 assistant message 对象转成**可直接回填进 messages 再发**的 dict。

    存在的唯一理由：DeepSeek 思考模式要求后续请求把上一条 assistant 消息的
    ``reasoning_content`` **原样带回**，而本模块此前的返回值把 message 拆散后
    就丢了原件（openai SDK 会把未声明字段放进 ``model_extra``，不主动读就拿不到）。

    三条红线（Phase 4.3.2-D 任务书 §4）：

    * ``content`` / ``tool_calls`` 取**原值**，不 strip、不重排、不裁剪；
    * ``tool_call_id`` 绝不截断 / 重生成 / 改写 —— DeepSeek V3.2 的长 id
      （``call_01_xxx…``）动一个字符，回填 ``role=tool`` 时就会 400；
      仅当供应商漏给 id 时按 :func:`parse_tool_calls` 同款策略补 ``call_<i>``，
      保证快照与规范化列表的 id 一致；
    * ``reasoning_content`` 只在真的存在时出现（None / 空串都省略键），
      避免给非思考模型的回放消息塞一个空字段诱发网关 400。

    ``message`` 为 None（空响应）时返回 None。
    """
    if message is None:
        return None
    snapshot: dict = {"role": "assistant", "content": getattr(message, "content", None)}
    raw_calls = getattr(message, "tool_calls", None)
    if isinstance(raw_calls, (list, tuple)) and raw_calls:
        tool_calls: list[dict] = []
        for i, item in enumerate(raw_calls):
            call = _as_dict(item)
            if not call.get("id"):
                call = {**call, "id": f"call_{i}"}
            tool_calls.append(call)
        snapshot["tool_calls"] = tool_calls
    reasoning = getattr(message, "reasoning_content", None)
    if reasoning is None:
        extra = getattr(message, "model_extra", None)
        if isinstance(extra, dict):
            reasoning = extra.get("reasoning_content")
    if reasoning:
        snapshot["reasoning_content"] = reasoning
    return snapshot


def usage_snapshot(response: object) -> dict | None:
    """取响应上的 usage 原始 dict；服务没给 usage 时返回 **None（未知）**。

    与 ChatResult.usage 的语义配套：Agent 预算统计要求「未知」与「0」可区分，
    部分自建网关 / 本地模型不返回 usage，把未知累加成 0 会得出「没花 token」
    的虚假结论。空 dict 同样按未知处理。
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    data = _as_dict(usage)
    return data or None


# ------------------------------------------------------------------ URL 工具
def normalize_base_url(url: str) -> str:
    """去空格、去尾斜杠、补协议；不改路径。"""
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.lower().startswith(("http://", "https://")):
        local = url.startswith(("127.0.0.1", "localhost", "0.0.0.0", "192.168.", "10."))
        url = ("http://" if local else "https://") + url
    return url


def _join(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


def _split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """Anthropic / Gemini 的 system 是独立字段，需从 messages 中拆出。"""
    system_parts: list[str] = []
    rest: list[dict] = []
    for m in messages:
        if m.get("role") == "system":
            if m.get("content"):
                system_parts.append(str(m["content"]))
        else:
            rest.append(m)
    return "\n\n".join(system_parts), rest


def _is_local_url(base_url: str) -> bool:
    """判断是否指向本机 / 内网地址。"""
    url = (base_url or "").lower()
    return any(
        h in url
        for h in ("127.0.0.1", "localhost", "0.0.0.0", "::1", "192.168.", "10.", "172.16.")
    )


def _make_http_client(base_url: str, timeout: float):
    """构造 httpx 客户端。

    关键：访问本机/内网地址时关闭 trust_env，忽略 HTTP_PROXY 等环境代理。
    否则一旦系统里配了代理，Ollama / vLLM 这类本地服务会全部超时，
    表现为「连接不上但服务明明在跑」——这是很难排查的坑。
    """
    local = _is_local_url(base_url)
    kwargs: dict = {"timeout": timeout}
    if local:
        kwargs["trust_env"] = False
    return httpx.Client(**kwargs)


def _placeholder_key(provider: str) -> str:
    p = get_provider(provider)
    return "ollama" if p.is_local else "not-required"


# ------------------------------------------------------------------ 统一入口
def test_connection(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    provider: str = "custom",
    timeout: float = 45.0,
) -> TestResult:
    started = time.perf_counter()
    handler = {
        PROTOCOL_OPENAI: _test_openai,
        PROTOCOL_ANTHROPIC: _test_anthropic,
        PROTOCOL_GEMINI: _test_gemini,
    }.get(protocol, _test_openai)

    try:
        result = handler(
            base_url=base_url, api_key=api_key, model=model,
            provider=provider, timeout=timeout,
        )
        result.latency_ms = int((time.perf_counter() - started) * 1000)
        result.requested_model = model
        if result.ok and not result.hint:
            result.message = f"{result.message}，耗时 {result.latency_ms} ms"
        return result
    except Exception as exc:  # noqa: BLE001
        from luojia.llm.errors import describe_exception

        err = describe_exception(exc, base_url=base_url, model=model)
        return TestResult(
            ok=False,
            connected=False,
            requested_model=model,
            message=err.title,
            detail=err.detail,
            hint=err.hint,
            latency_ms=int((time.perf_counter() - started) * 1000),
            status_code=err.status_code,
        )


def chat(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    temperature: float = 0.3,
    max_tokens: int = 2048,
    timeout: float = 180.0,
    provider: str = "custom",
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
) -> ChatResult:
    """统一对话入口。

    ``tools`` / ``tool_choice`` 为**可选**工具调用参数（Phase 4.3.1-A）：

    - 不传（或传空列表）时**完全走原路径**，请求体里不会出现 ``tools`` 字段，
      普通 RAG 问答行为逐字节不变；
    - 传入时按 OpenAI Chat Completions 形状透传，返回的 ``tool_calls``
      规范进 :attr:`ChatResult.tool_calls`；
    - 非 OpenAI 兼容协议目前**直接抛** :class:`ToolCallingNotSupported`
      （Anthropic / Gemini 的适配器留待 Phase 4.3.1-B），不静默忽略。
    """
    if (tools or tool_choice) and protocol != PROTOCOL_OPENAI:
        raise ToolCallingNotSupported(
            f"{protocol} 协议尚未实现工具调用（Tool Calling）支持，"
            f"当前仅 OpenAI 兼容协议可用（计划 Phase 4.3.1-B 接入）。"
        )
    if tool_choice and not tools:
        raise ValueError("tool_choice 需要与 tools 一起提供")

    handler = {
        PROTOCOL_OPENAI: _chat_openai,
        PROTOCOL_ANTHROPIC: _chat_anthropic,
        PROTOCOL_GEMINI: _chat_gemini,
    }.get(protocol, _chat_openai)

    kwargs: dict = {
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "timeout": timeout,
        "provider": provider,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice
    from luojia.ai_usage import metered_chat
    return metered_chat(handler, **kwargs)


# ================================================================== OpenAI
def _openai_client(base_url: str, api_key: str, provider: str, timeout: float):
    from openai import OpenAI

    normalized = normalize_base_url(base_url)
    return OpenAI(
        base_url=normalized,
        api_key=api_key or _placeholder_key(provider),
        timeout=timeout,
        max_retries=0,
        http_client=_make_http_client(normalized, timeout),
    )


def _test_openai(*, base_url, api_key, model, provider, timeout) -> TestResult:
    client = _openai_client(base_url, api_key, provider, timeout)
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "你是连通性测试助手，只回答四个字。"},
            {"role": "user", "content": "请回复：连接成功"},
        ],
        temperature=0,
        # 256 而不是 24：推理类模型（如 deepseek-reasoner）的思考内容也计入
        # completion_tokens，上限过小时会把额度全用在思考上、正文为空，
        # 造成「接口通了但没内容」的假阴性（2026-12-09 实测 24 时 completion=24、content 空）。
        max_tokens=256,
    )
    content = ""
    if resp.choices:
        content = (resp.choices[0].message.content or "").strip()
    resolved = getattr(resp, "model", "") or model
    usage = getattr(resp, "usage", None)
    prompt_tokens, completion_tokens = _reported_tokens(
        getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None)
    )
    if not content:
        # 接口通了只说明「连通」；没有可用内容就不是「验证成功」，不能记成已验证。
        return TestResult(
            ok=False,
            connected=True,
            message="接口连通，但未返回可用内容",
            resolved_model=resolved,
            hint="服务可达，但模型未给出内容。推理类模型在输出上限很小时可能只产生思考内容；"
                 "也可能 max_tokens 太小或该模型需要不同参数。请用「真实任务」再确认一次。",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return TestResult.success(
        message="连接成功", model_reply=content[:200], resolved_model=resolved,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )


def _chat_openai(*, base_url, api_key, model, messages, temperature, max_tokens,
                 timeout, provider, tools=None, tool_choice=None) -> ChatResult:
    client = _openai_client(base_url, api_key, provider, timeout)
    started = time.perf_counter()
    extra: dict = {}
    if tools:
        # 只在真的有工具时附加这两个字段：不少国产网关/自建代理对未知请求字段
        # 直接返回 400，多发一个 tools 就能让原本能用的模型整个失效。
        extra["tools"] = tools
        if tool_choice:
            extra["tool_choice"] = tool_choice
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        **extra,
    )
    latency = int((time.perf_counter() - started) * 1000)
    choice = resp.choices[0] if resp.choices else None
    message = getattr(choice, "message", None) if choice else None
    usage = getattr(resp, "usage", None)
    return ChatResult(
        content=((getattr(message, "content", None) or "") if message else "").strip(),
        model=getattr(resp, "model", "") or model,
        prompt_tokens=getattr(usage, "prompt_tokens", 0) if usage else 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) if usage else 0,
        latency_ms=latency,
        finish_reason=(getattr(choice, "finish_reason", "") or "") if choice else "",
        tool_calls=parse_tool_calls(message) if message is not None else [],
        # Phase 4.3.2-D：协议往返快照 + usage 未知语义（见 build_assistant_message）。
        assistant_message=build_assistant_message(message),
        usage=usage_snapshot(resp),
    )


# ================================================================== Anthropic
def _anthropic_headers(api_key: str) -> dict[str, str]:
    return {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }


def _test_anthropic(*, base_url, api_key, model, provider, timeout) -> TestResult:
    url = _join(normalize_base_url(base_url), "/v1/messages")
    payload = {
        "model": model,
        "max_tokens": 256,
        "messages": [{"role": "user", "content": "请回复：连接成功"}],
    }
    with _make_http_client(normalize_base_url(base_url), timeout) as client:
        resp = client.post(url, headers=_anthropic_headers(api_key), json=payload)
    if resp.status_code >= 400:
        raise _status_error(resp)
    data = resp.json()
    content = "".join(
        b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"
    ).strip()
    resolved = data.get("model", model)
    usage = data.get("usage") or {}
    prompt_tokens, completion_tokens = _reported_tokens(
        usage.get("input_tokens"), usage.get("output_tokens")
    )
    if not content:
        return TestResult(
            ok=False, connected=True,
            message="接口连通，但未返回可用内容",
            resolved_model=resolved,
            hint="检查该模型是否需要不同的 max_tokens 设置，或用「真实任务」再确认一次。",
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        )
    return TestResult.success(
        message="连接成功", model_reply=content[:200], resolved_model=resolved,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )


def _chat_anthropic(*, base_url, api_key, model, messages, temperature, max_tokens,
                    timeout, provider) -> ChatResult:
    url = _join(normalize_base_url(base_url), "/v1/messages")
    system_text, rest = _split_system(messages)
    payload: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": rest,
    }
    if system_text:
        payload["system"] = system_text

    started = time.perf_counter()
    with _make_http_client(normalize_base_url(base_url), timeout) as client:
        resp = client.post(url, headers=_anthropic_headers(api_key), json=payload)
    latency = int((time.perf_counter() - started) * 1000)
    if resp.status_code >= 400:
        raise _status_error(resp)
    data = resp.json()

    content = "".join(
        b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"
    )
    usage = data.get("usage") or {}
    return ChatResult(
        content=content.strip(),
        model=data.get("model", model),
        prompt_tokens=int(usage.get("input_tokens", 0)),
        completion_tokens=int(usage.get("output_tokens", 0)),
        latency_ms=latency,
        finish_reason=data.get("stop_reason", "") or "",
        usage={'prompt_tokens':usage.get('input_tokens'),'completion_tokens':usage.get('output_tokens')} if usage else None,
    )


# ================================================================== Gemini
def _gemini_url(base_url: str, model: str, action: str, api_key: str) -> str:
    base = normalize_base_url(base_url) or "https://generativelanguage.googleapis.com"
    return f"{base}/v1beta/models/{model}:{action}?key={api_key}"


def _gemini_contents(messages: list[dict]) -> list[dict]:
    return [
        {
            "role": "model" if m.get("role") == "assistant" else "user",
            "parts": [{"text": str(m.get("content", ""))}],
        }
        for m in messages
    ]


def _test_gemini(*, base_url, api_key, model, provider, timeout) -> TestResult:
    url = _gemini_url(base_url, model, "generateContent", api_key)
    payload = {
        "contents": [{"role": "user", "parts": [{"text": "请回复：连接成功"}]}],
        "generationConfig": {"maxOutputTokens": 256, "temperature": 0},
    }
    with _make_http_client(normalize_base_url(base_url), timeout) as client:
        resp = client.post(url, json=payload)
    if resp.status_code >= 400:
        raise _status_error(resp)
    data = resp.json()
    content = "".join(
        part.get("text", "")
        for cand in data.get("candidates", [])
        for part in cand.get("content", {}).get("parts", [])
    ).strip()
    resolved = data.get("modelVersion", model)
    meta = data.get("usageMetadata") or {}
    prompt_tokens, completion_tokens = _reported_tokens(
        meta.get("promptTokenCount"), meta.get("candidatesTokenCount")
    )
    if not content:
        return TestResult(
            ok=False, connected=True,
            message="接口连通，但未返回可用内容",
            resolved_model=resolved,
            hint="可能触发了安全过滤，或该模型名不支持 generateContent。请用「真实任务」再确认一次。",
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        )
    return TestResult.success(
        message="连接成功", model_reply=content[:200], resolved_model=resolved,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
    )


def _chat_gemini(*, base_url, api_key, model, messages, temperature, max_tokens,
                 timeout, provider) -> ChatResult:
    url = _gemini_url(base_url, model, "generateContent", api_key)
    system_text, rest = _split_system(messages)
    payload: dict = {
        "contents": _gemini_contents(rest),
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
    }
    if system_text:
        payload["systemInstruction"] = {"parts": [{"text": system_text}]}

    started = time.perf_counter()
    with _make_http_client(normalize_base_url(base_url), timeout) as client:
        resp = client.post(url, json=payload)
    latency = int((time.perf_counter() - started) * 1000)
    if resp.status_code >= 400:
        raise _status_error(resp)
    data = resp.json()

    content = ""
    finish = ""
    for cand in data.get("candidates", []):
        finish = cand.get("finishReason", "") or ""
        for part in cand.get("content", {}).get("parts", []):
            content += part.get("text", "")

    usage = data.get("usageMetadata") or {}
    return ChatResult(
        content=content.strip(),
        model=data.get("modelVersion", model),
        prompt_tokens=int(usage.get("promptTokenCount", 0)),
        completion_tokens=int(usage.get("candidatesTokenCount", 0)),
        latency_ms=latency,
        finish_reason=finish,
        usage={'prompt_tokens':usage.get('promptTokenCount'),'completion_tokens':usage.get('candidatesTokenCount'),'total_tokens':usage.get('totalTokenCount')} if usage else None,
    )


# ================================================================== 错误桥接
def _status_error(resp: httpx.Response) -> Exception:
    """把 httpx 的非 2xx 响应转成 openai 风格异常，复用统一错误翻译。"""
    import openai

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {"error": {"message": (resp.text or "")[:300]}}

    message = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = str(err.get("message", ""))
        elif isinstance(err, str):
            message = err
        if not message:
            message = str(body.get("message", ""))[:300]
    message = message or f"HTTP {resp.status_code}"

    mapping = {
        400: openai.BadRequestError,
        401: openai.AuthenticationError,
        403: openai.PermissionDeniedError,
        404: openai.NotFoundError,
        422: openai.BadRequestError,
        429: openai.RateLimitError,
    }
    cls = mapping.get(resp.status_code)
    if cls is None:
        cls = openai.InternalServerError if resp.status_code >= 500 else openai.APIStatusError
    return cls(message, response=resp, body=body)  # type: ignore[arg-type]
