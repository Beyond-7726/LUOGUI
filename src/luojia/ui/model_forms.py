"""模型管理页面的表单组件。"""

from __future__ import annotations

import streamlit as st

from luojia.llm.client import normalize_base_url
from luojia.providers import (
    PROTOCOL_ANTHROPIC,
    PROTOCOL_GEMINI,
    PROTOCOL_HINTS,
    PROTOCOL_LABELS,
    PROTOCOL_OPENAI,
    PROVIDERS,
    get_provider,
    provider_choices,
)


# ------------------------------------------------------------------ 供应商选择
def provider_picker(key_prefix: str, default_key: str = "deepseek") -> str:
    """供应商下拉 + 该供应商的说明。返回 provider_key。"""
    choices = provider_choices()
    keys = [k for k, _ in choices]
    labels = {k: v for k, v in choices}

    idx = keys.index(default_key) if default_key in keys else 0
    selected = st.selectbox(
        "供应商",
        keys,
        index=idx,
        format_func=lambda k: labels.get(k, k),
        key=f"{key_prefix}_provider",
    )

    p = get_provider(selected)
    badges = [PROTOCOL_LABELS[p.protocol]]
    if p.is_local:
        badges.append("本地运行")
    st.markdown(
        f'<div style="margin:-.35rem 0 .5rem;font-size:.75rem;color:var(--lj-muted);line-height:1.7;">'
        f'{" · ".join(badges)}'
        f'{("　" + p.note) if p.note else ""}'
        f"</div>",
        unsafe_allow_html=True,
    )
    if p.key_url and not p.is_local:
        st.markdown(
            f'<div style="font-size:.74rem;color:var(--lj-muted);margin-bottom:.5rem;">'
            f'获取接口密钥：<a href="{p.key_url}" target="_blank" '
            f'style="color:var(--lj-ink);text-decoration:none;">{p.key_url}</a></div>',
            unsafe_allow_html=True,
        )
    return selected


# ------------------------------------------------------------------ 表单字段
def base_url_input(key_prefix: str, provider_key: str, current: str = "") -> str:
    """Base URL 输入；切换供应商时自动带出默认值。"""
    p = get_provider(provider_key)
    default = current or p.base_url
    value = st.text_input(
        "接口地址（Base URL）",
        value=default,
        key=f"{key_prefix}_base_url_{provider_key}",
        placeholder="https://api.example.com/v1",
        help="接口根地址。多数平台以 /v1 结尾；智谱是 /api/paas/v4；火山方舟是 /api/v3。",
    )
    return value


def model_input(key_prefix: str, provider_key: str, current: str = "") -> str:
    """Model ID 输入；若供应商有候选模型，提供下拉 + 手填两种方式。"""
    p = get_provider(provider_key)
    default = current or p.resolved_default_model()

    if p.models:
        mode = st.radio(
            "选择模型的方式",
            ["从常用模型选择", "手动输入"],
            horizontal=True,
            key=f"{key_prefix}_model_mode_{provider_key}",
            label_visibility="collapsed",
        )
        if mode == "从常用模型选择":
            idx = p.models.index(default) if default in p.models else 0
            chosen = st.selectbox(
                "模型标识（Model ID）",
                p.models,
                index=idx,
                key=f"{key_prefix}_model_select_{provider_key}",
            )
            if current and current not in p.models:
                st.caption(f"当前配置使用的是 `{current}`（不在常用列表中），可切换为手动输入保留它。")
            return chosen

    return st.text_input(
        "模型标识（Model ID）",
        value=default,
        key=f"{key_prefix}_model_text_{provider_key}",
        placeholder=p.resolved_default_model() or "例如 deepseek-chat",
        help="平台文档中的模型名称。火山方舟需填推理接入点 ID（ep- 开头）。",
    )


def protocol_input(key_prefix: str, provider_key: str) -> str:
    """协议类型。内置供应商自动确定；自定义时由用户选择。"""
    p = get_provider(provider_key)
    if provider_key != "custom":
        st.markdown(
            f'<div style="font-size:.78rem;color:var(--lj-muted);margin:.2rem 0 .6rem;">'
            f'协议：<b style="color:var(--lj-success)">{PROTOCOL_LABELS[p.protocol]}</b>'
            f'<span style="color:var(--lj-muted);">（由供应商自动确定）</span></div>',
            unsafe_allow_html=True,
        )
        return p.protocol

    options = [PROTOCOL_OPENAI, PROTOCOL_ANTHROPIC, PROTOCOL_GEMINI]
    chosen = st.selectbox(
        "协议类型",
        options,
        index=0,
        format_func=lambda x: PROTOCOL_LABELS[x],
        key=f"{key_prefix}_protocol",
        help="选择该平台文档中描述的接口协议。多数国内平台使用 OpenAI 兼容协议。",
    )
    st.caption(PROTOCOL_HINTS[chosen])
    return chosen


def api_key_input(key_prefix: str, *, has_existing: bool, is_local: bool) -> str:
    """API Key 输入。编辑时留空表示保持原值。"""
    if is_local:
        st.markdown(
            '<div style="font-size:.78rem;color:var(--lj-muted);margin-bottom:.5rem;">'
            "本地模型服务通常不校验 API Key，可留空。</div>",
            unsafe_allow_html=True,
        )
        return st.text_input(
            "接口密钥（可留空）",
            value="",
            type="password",
            key=f"{key_prefix}_key",
            placeholder="ollama",
        )

    placeholder = "留空则保持原密钥不变" if has_existing else "sk-..."
    return st.text_input(
        "接口密钥（API Key）",
        value="",
        type="password",
        key=f"{key_prefix}_key",
        placeholder=placeholder,
        help="保存在系统凭据管理器，不写入数据库、不显示在页面、不进入日志。",
    )


def advanced_inputs(key_prefix: str, temperature: float, max_tokens: int) -> tuple[float, int]:
    with st.expander("高级参数", expanded=False):
        temp = st.slider(
            "Temperature（随机性）",
            min_value=0.0,
            max_value=2.0,
            value=float(temperature),
            step=0.05,
            key=f"{key_prefix}_temp",
            help="越低越稳定严谨，越高越发散。学习问答建议 0.2–0.5。",
        )
        tokens = st.number_input(
            "Max Tokens（单次回复上限）",
            min_value=256,
            max_value=32768,
            value=int(max_tokens),
            step=256,
            key=f"{key_prefix}_maxtok",
        )
    return temp, tokens


# ------------------------------------------------------------------ 测试结果
def show_test_result(result) -> None:
    """把 TestResult 渲染成清晰的反馈块。

    RC7_FIX4 §P0-B/§3.3：「接口连通」≠「返回了有效内容」≠「真实任务成功」。
    三者必须分开说，否则一次空返回会被误读成完整验证通过。
    """
    connected = bool(getattr(result, "connected", True))
    has_content = bool(result.ok and getattr(result, "model_reply", ""))
    if result.ok:
        st.success(f"✅ {result.message}")
    elif connected:
        # 接口确实通了，但没拿到可用内容：这是警告，不是失败排查。
        st.warning(f"⚠️ {result.message}")
    else:
        st.error(f"❌ {result.message}")

    cols = st.columns(3)
    with cols[0]:
        st.metric("连通", "是" if connected else "否")
    with cols[1]:
        st.metric("有效内容", "是" if has_content else "否")
    with cols[2]:
        st.metric("真实任务", "未测")
    st.caption(
        f"请求模型：{getattr(result, 'requested_model', '') or '—'}"
        f"　返回模型：{result.resolved_model or '—'}　耗时 {result.latency_ms} ms"
    )
    prompt_tokens = getattr(result, "prompt_tokens", None)
    completion_tokens = getattr(result, "completion_tokens", None)
    if prompt_tokens is None and completion_tokens is None:
        st.caption("用量暂不可获取：供应商本次没有返回 token 统计。")
    else:
        total = (prompt_tokens or 0) + (completion_tokens or 0)
        st.caption(
            f"Prompt {prompt_tokens if prompt_tokens is not None else '—'}"
            f" · Completion {completion_tokens if completion_tokens is not None else '—'}"
            f" · Total {total}"
        )
    if result.model_reply:
        st.markdown(
            f'<div class="lj-note info" style="margin-top:.4rem;">'
            f"模型回复：{result.model_reply}</div>",
            unsafe_allow_html=True,
        )
    if result.hint:
        st.caption(result.hint)
    if result.detail:
        with st.expander("查看原始错误信息"):
            st.code(result.detail, language="text")
