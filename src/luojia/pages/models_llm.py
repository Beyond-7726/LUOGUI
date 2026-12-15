"""模型管理：对话模型配置（新增 / 编辑 / 删除 / 切换 / 测试）。"""

from __future__ import annotations

from html import escape

import streamlit as st

from luojia.db import get_db
from luojia.llm import test_connection
from luojia.llm.client import normalize_base_url
from luojia.model_configs import LLMConfigRepository
from luojia.providers import PROVIDERS, PROTOCOL_LABELS, get_provider
from luojia.ui.components import empty_state
from luojia.ui.model_forms import show_test_result


def _flash(msg: str, kind: str = "success") -> None:
    st.session_state.setdefault("_flash", []).append((kind, msg))


def _run_test(cfg, api_key: str) -> None:
    """执行真实连接测试并落库结果。"""
    with st.spinner("正在请求接口…"):
        result = test_connection(
            protocol=cfg.protocol,
            base_url=cfg.base_url,
            api_key=api_key,
            model=cfg.model_id,
            provider=cfg.provider_key,
        )
    repo = LLMConfigRepository(get_db())
    summary = result.message if result.ok else f"{result.message}｜{result.hint}"
    repo.record_test(cfg.id, result.ok, summary)
    st.session_state[f"test_result_{cfg.id}"] = result
    st.rerun()


# ------------------------------------------------------------------ 列表
def render_llm_section() -> None:
    db = get_db()
    repo = LLMConfigRepository(db)
    configs = repo.list_all()

    head_l, head_r = st.columns([1.1, 3])
    with head_l:
        if st.button("＋ 添加模型配置", type="primary", use_container_width=True, key="add_llm"):
            st.session_state.show_add_llm = True
    with head_r:
        active = repo.get_active()
        if active:
            st.markdown(
                f'<div style="padding-top:.45rem;font-size:.82rem;color:var(--lj-muted);">'
                f'当前使用：<b style="color:var(--lj-success)">{escape(active.display_name)}</b>'
                f' · {escape(active.model_id)} · {active.provider_label}</div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div style="padding-top:.45rem;font-size:.82rem;color:var(--lj-warning);">'
                "尚未选择当前使用的模型</div>",
                unsafe_allow_html=True,
            )

    # 新增表单
    if st.session_state.get("show_add_llm"):
        with st.container():
            st.markdown("---")
            _add_form(repo)

    st.markdown("<div style='height:.8rem'></div>", unsafe_allow_html=True)

    if not configs:
        empty_state(
            "⚙️",
            "还没有模型配置。点击「添加模型配置」，选择 DeepSeek、通义千问、Kimi、"
            "Claude 等供应商，填入接口密钥 即可使用。",
        )
        return

    for cfg in configs:
        _render_card(repo, cfg)


def _render_card(repo: LLMConfigRepository, cfg) -> None:
    from luojia.model_readiness import readiness

    p = get_provider(cfg.provider_key)
    active_tag = (
        '<span class="lj-badge">使用中</span>' if cfg.is_active
        else '<span class="lj-badge gray">备用</span>'
    )
    # 「连接」与「验证」是两件事，分开展示：
    #   连接 = 最近一次真实请求有没有通；
    #   验证 = 这个配置有没有用合成内容确认过（改过配置就会回到待验证）。
    test_kind = {"可用": "", "失败": "danger", "未测试": "gray"}[cfg.test_badge]
    test_tag = f'<span class="lj-badge {test_kind}">连接：{cfg.test_badge}</span>'
    status = readiness(repo.db, config_id=cfg.id)
    verify_kind = {"verified": "", "failed": "danger", "unverified": "gray"}[status["state"]]
    verify_tag = f'<span class="lj-badge {verify_kind}">验证：{status["label"]}</span>'
    proto_tag = f'<span class="lj-badge blue">{PROTOCOL_LABELS[cfg.protocol]}</span>'

    st.markdown(
        f"""<div class="lj-course" style="align-items:center;">
              <div style="flex:1;min-width:0;">
                <div class="nm">{escape(cfg.display_name)} {active_tag}</div>
                <div class="ds">{cfg.provider_label} · <code>{escape(cfg.model_id)}</code></div>
                <div class="ds" style="color:var(--lj-muted);word-break:break-all;">
                  {escape(cfg.base_url)}　密钥 {escape(cfg.masked_key)}
                </div>
                <div style="margin-top:.35rem;">{proto_tag}{test_tag}{verify_tag}</div>
              </div>
            </div>""",
        unsafe_allow_html=True,
    )

    if status["state"] == "unverified":
        st.caption("待验证：还没有用合成内容做过连接测试。这不影响预览与执行，只影响能不能提前发现配置错误。")
    elif status["state"] == "verified":
        st.caption(status["detail"])

    if cfg.last_test_msg and not cfg.last_test_ok:
        # 「验证未通过」可能只是「接口通了但没有可用内容」，不等于配置错；
        # 具体是哪一种由下面的原文说清，这里不做二次归因。
        st.markdown(
            f'<div class="lj-note warn" style="margin:-.4rem 0 .6rem;font-size:.78rem;">'
            f"上次验证未通过：{escape(cfg.last_test_msg)}</div>",
            unsafe_allow_html=True,
        )

    c = st.columns([1.2, 1.2, 1, 1, 1], gap="small")
    with c[0]:
        if st.button("测试连接", key=f"test_{cfg.id}", use_container_width=True):
            key = cfg.api_key()
            if not key and not p.is_local:
                st.error("该配置没有保存接口密钥，请先编辑填写。")
            else:
                _run_test(cfg, key or "ollama")
    with c[1]:
        if cfg.is_active:
            st.button("当前使用", key=f"act_{cfg.id}", disabled=True, use_container_width=True)
        else:
            if st.button("设为当前", key=f"act_{cfg.id}", use_container_width=True):
                repo.activate(cfg.id)
                _flash(f"已切换到「{cfg.display_name}」")
                st.rerun()
    with c[2]:
        with st.popover("编辑", use_container_width=True):
            _edit_form(repo, cfg)
    with c[3]:
        if st.button("复制", key=f"dup_{cfg.id}", use_container_width=True):
            try:
                repo.duplicate(cfg.id)
                _flash("已复制一份配置")
            except ValueError as exc:
                st.error(str(exc))
            st.rerun()
    with c[4]:
        with st.popover("删除", use_container_width=True):
            _delete_form(repo, cfg)

    result = st.session_state.get(f"test_result_{cfg.id}")
    if result is not None:
        with st.expander("测试结果详情", expanded=True):
            show_test_result(result)

    st.markdown("<div style='height:.5rem'></div>", unsafe_allow_html=True)


# ------------------------------------------------------------------ 新增
def _add_form(repo: LLMConfigRepository) -> None:
    st.markdown("##### 添加对话模型")
    prefix = "add_llm"

    from luojia.ui.model_forms import (
        advanced_inputs,
        api_key_input,
        base_url_input,
        model_input,
        protocol_input,
        provider_picker,
    )

    provider_key = provider_picker(prefix, "deepseek")
    p = get_provider(provider_key)
    protocol = protocol_input(prefix, provider_key)
    base_url = base_url_input(prefix, provider_key)
    model_id = model_input(prefix, provider_key)
    api_key = api_key_input(prefix, has_existing=False, is_local=p.is_local)

    default_name = f"{p.label}"
    display_name = st.text_input(
        "配置名称", value=default_name, key=f"{prefix}_name",
        help="用于区分同一供应商的多个配置，例如「DeepSeek 主力」「DeepSeek 便宜版」。",
    )
    temperature, max_tokens = advanced_inputs(prefix, 0.3, 2048)

    b1, b2 = st.columns([1, 1])
    with b1:
        do_test = st.button("保存前先测试", use_container_width=True, key=f"{prefix}_pretest")
    with b2:
        do_save = st.button("保存", type="primary", use_container_width=True, key=f"{prefix}_save")

    if do_test or do_save:
        if not model_id.strip():
            st.error("请填写模型名称或编号")
            return
        if not base_url.strip():
            st.error("请填写 Base URL")
            return
        if not api_key.strip() and not p.is_local:
            st.error("请填写接口密钥")
            return

        if do_test and not do_save:
            # 只测试，不保存：结果就地渲染，表单内容保持不变
            with st.spinner(f"正在连接 {p.label}…"):
                res = test_connection(
                    protocol=protocol,
                    base_url=base_url,
                    api_key=api_key or "ollama",
                    model=model_id,
                    provider=provider_key,
                )
            show_test_result(res)
            return

        # 保存前自动做一次连接测试，把真实结果记录到配置上，
        # 这样列表里能直接看到「可用 / 失败」，而不是永远显示「未测试」。
        probe = None
        with st.spinner(f"正在验证 {p.label} 连接…"):
            probe = test_connection(
                protocol=protocol,
                base_url=base_url,
                api_key=api_key or "ollama",
                model=model_id,
                provider=provider_key,
            )

        try:
            new_id = repo.create(
                display_name=display_name or p.label,
                base_url=normalize_base_url(base_url),
                model_id=model_id.strip(),
                api_key=api_key,
                provider_key=provider_key,
                protocol=protocol,
                temperature=temperature,
                max_tokens=int(max_tokens),
            )
        except ValueError as exc:
            st.error(str(exc))
            return

        summary = probe.message if probe.ok else f"{probe.message}｜{probe.hint}"
        repo.record_test(new_id, probe.ok, summary)

        st.session_state.show_add_llm = False
        if probe.ok:
            _flash(f"已添加「{display_name or p.label}」并设为当前模型")
        else:
            _flash(
                f"已添加「{display_name or p.label}」，但连接测试未通过：{probe.message}",
                "warning",
            )
        st.rerun()


# ------------------------------------------------------------------ 编辑
def _edit_form(repo: LLMConfigRepository, cfg) -> None:
    from luojia.ui.model_forms import (
        advanced_inputs,
        api_key_input,
        base_url_input,
        model_input,
        protocol_input,
        provider_picker,
    )

    st.markdown("##### 编辑配置")
    prefix = f"edit_{cfg.id}"

    provider_key = provider_picker(prefix, cfg.provider_key)
    protocol = protocol_input(prefix, provider_key)
    base_url = base_url_input(prefix, provider_key, current=cfg.base_url)
    model_id = model_input(prefix, provider_key, current=cfg.model_id)
    api_key = api_key_input(prefix, has_existing=cfg.has_key, is_local=get_provider(provider_key).is_local)
    display_name = st.text_input("配置名称", value=cfg.display_name, key=f"{prefix}_name")
    temperature, max_tokens = advanced_inputs(prefix, cfg.temperature, cfg.max_tokens)

    b1, b2 = st.columns(2)
    with b1:
        do_test = st.button("测试当前填写", use_container_width=True, key=f"{prefix}_pretest")
    with b2:
        do_save = st.button("保存修改", type="primary", use_container_width=True, key=f"{prefix}_save")

    if do_test:
        key = api_key.strip() or cfg.api_key() or "ollama"
        with st.spinner("正在请求接口…"):
            res = test_connection(
                protocol=protocol, base_url=base_url, api_key=key,
                model=model_id, provider=provider_key,
            )
        # 不 rerun：保留用户当前填写，结果就地展示
        show_test_result(res)

    if do_save:
        try:
            repo.update(
                cfg.id,
                display_name=display_name,
                base_url=normalize_base_url(base_url),
                model_id=model_id.strip(),
                api_key=api_key,
                provider_key=provider_key,
                protocol=protocol,
                temperature=temperature,
                max_tokens=int(max_tokens),
            )
        except ValueError as exc:
            st.error(str(exc))
        else:
            repo.clear_test(cfg.id)
            _flash("配置已更新")
            st.rerun()


# ------------------------------------------------------------------ 删除
def _delete_form(repo: LLMConfigRepository, cfg) -> None:
    st.markdown("##### 删除配置")
    st.markdown(
        f'<div class="lj-note warn">将删除「<b>{escape(cfg.display_name)}</b>」及其保存的接口密钥，'
        "不可恢复。已有的知识库与向量索引不受影响。</div>",
        unsafe_allow_html=True,
    )
    confirm = st.text_input("输入配置名称以确认", key=f"delc_{cfg.id}", placeholder=cfg.display_name)
    if st.button(
        "永久删除", key=f"delb_{cfg.id}", type="primary",
        disabled=confirm.strip() != cfg.display_name, use_container_width=True,
    ):
        repo.delete(cfg.id)
        _flash(f"已删除「{escape(cfg.display_name)}」", "warning")
        st.rerun()
