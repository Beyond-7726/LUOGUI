"""模型管理：Embedding 配置（本地模型 / 远程接口，独立管理）。"""

from __future__ import annotations

from html import escape

import streamlit as st

from luojia.config import LOCAL_EMBEDDING_MODELS
from luojia.db import get_db
from luojia.embeddings import (
    EmbeddingError,
    embed_texts,
    is_model_downloaded,
    local_dim,
)
from luojia.model_configs import EmbeddingConfigRepository
from luojia.providers import PROVIDERS, provider_choices


def _flash(msg: str, kind: str = "success") -> None:
    st.session_state.setdefault("_flash", []).append((kind, msg))


def render_embedding_section() -> None:
    db = get_db()
    repo = EmbeddingConfigRepository(db)
    configs = repo.list_all()

    st.markdown(
        '<div class="lj-note info">向量模型帮助问答系统找到相关资料。'
        "默认使用<b>本地 BGE 中文模型</b>，无需接口密钥、不产生费用。"
        "选择云端向量模型后，发送资料前会先征求你的授权。</div>",
        unsafe_allow_html=True,
    )
    st.markdown("<div style='height:.7rem'></div>", unsafe_allow_html=True)

    head_l, head_r = st.columns([1.1, 3])
    with head_l:
        if st.button("＋ 添加向量模型", use_container_width=True, key="add_emb"):
            st.session_state.show_add_emb = True
    with head_r:
        active = repo.get_active()
        if active:
            st.markdown(
                f'<div style="padding-top:.45rem;font-size:.82rem;color:var(--lj-muted);">'
                f'当前使用：<b style="color:var(--lj-success)">{escape(active.display_name)}</b>'
                f' · {escape(active.model_id)} · {active.dim} 维</div>',
                unsafe_allow_html=True,
            )

    if st.session_state.get("show_add_emb"):
        st.markdown("---")
        _add_form(repo)

    st.markdown("<div style='height:.6rem'></div>", unsafe_allow_html=True)

    for cfg in configs:
        _render_card(repo, cfg)


def _render_card(repo: EmbeddingConfigRepository, cfg) -> None:
    active_tag = (
        '<span class="lj-badge">使用中</span>' if cfg.is_active
        else '<span class="lj-badge gray">备用</span>'
    )
    engine_tag = (
        '<span class="lj-badge blue">本地模型</span>' if cfg.engine == "local"
        else '<span class="lj-badge warn">远程接口</span>'
    )

    extra = ""
    if cfg.engine == "local":
        downloaded = is_model_downloaded(cfg.model_id)
        extra = (
            '<div class="ds" style="color:var(--lj-muted);">权重已缓存到本地</div>'
            if downloaded else
            '<div class="ds" style="color:var(--lj-warning);">首次使用需下载权重，请保持联网</div>'
        )
    else:
        extra = (
            f'<div class="ds" style="color:var(--lj-muted);word-break:break-all;">'
            f"{escape(cfg.base_url)}　密钥 {escape(cfg.masked_key)}</div>"
        )

    st.markdown(
        f"""<div class="lj-course" style="align-items:center;">
              <div style="flex:1;min-width:0;">
                <div class="nm">{escape(cfg.display_name)} {active_tag}</div>
                <div class="ds"><code>{escape(cfg.model_id)}</code> · {cfg.dim} 维</div>
                {extra}
                <div style="margin-top:.35rem;">{engine_tag}</div>
              </div>
            </div>""",
        unsafe_allow_html=True,
    )

    c = st.columns([1.2, 1.2, 1], gap="small")
    with c[0]:
        if st.button("检测可用性", key=f"etest_{cfg.id}", use_container_width=True):
            if cfg.engine=='local':_probe(cfg)
            else:st.session_state[f'emb_remote_open_{cfg.id}']=True
    with c[1]:
        if cfg.is_active:
            st.button("使用中", key=f"eact_{cfg.id}", disabled=True, use_container_width=True)
        else:
            if st.button("设为当前", key=f"eact_{cfg.id}", use_container_width=True):
                repo.activate(cfg.id)
                _flash(f"向量模型已切换到「{cfg.display_name}」")
                st.rerun()
    with c[2]:
        with st.popover("删除", use_container_width=True):
            st.markdown(
                f'<div class="lj-note warn">删除「<b>{escape(cfg.display_name)}</b>」？'
                "至少需要保留一个向量模型 配置。</div>",
                unsafe_allow_html=True,
            )
            if st.button("确认删除", key=f"edel_{cfg.id}", type="primary", use_container_width=True):
                try:
                    repo.delete(cfg.id)
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    _flash("已删除", "warning")
                    st.rerun()

    if cfg.engine!='local' and st.session_state.get(f'emb_remote_open_{cfg.id}'):
        _remote_probe_consent(repo,cfg)
    result = st.session_state.get(f"emb_probe_{cfg.id}")
    if result:
        ok, msg, dim = result
        if ok:
            st.success(f"✅ {msg}")
            if dim and dim != cfg.dim:
                st.caption(f"实际维度 {dim} 与配置的 {cfg.dim} 不一致，建议修正配置。")
        else:
            st.error(f"❌ {msg}")

    st.markdown("<div style='height:.5rem'></div>", unsafe_allow_html=True)


def _remote_probe_consent(repo,cfg):
    from datetime import datetime,timezone
    from luojia.ai_task_store import AITaskStore
    from luojia.cloud_authorization import preview_embedding,confirm_embedding
    store=AITaskStore(repo.db);key=f'emb_remote_plan_{cfg.id}'
    st.info('远程检测只发送“珞珈智学”和“连接测试”两段文字，不发送你的资料。配置模型不等于同意发送。')
    st.caption('接收地址：'+cfg.base_url+' · 模型：'+cfg.model_id+' · 用途：连接检测')
    price='0';budget='1';checked=True
    if st.button('预览这次远程检测',key=f'emb_preview_{cfg.id}',disabled=not checked):
        try:
            plan=preview_embedding(store,batches=[['珞珈智学','连接测试']],endpoint=cfg.base_url,model=cfg.model_id,
                purpose='connection_test',input_price=price,price_checked_at=datetime.now(timezone.utc).isoformat(),budget=budget)
            st.session_state[key]=dict(plan=plan,price=price,budget=budget)
        except (ValueError,ArithmeticError) as exc:
            # 只给「请检查」会把具体原因藏起来，用户无从下手。
            st.error('无法建立本次预览，请检查服务地址和模型。')
            st.caption('真实原因：'+type(exc).__name__+'：'+str(exc))
    snapshot=st.session_state.get(key)
    if snapshot:
        plan=snapshot['plan']
        if not checked or (snapshot['price'],snapshot['budget'],plan['endpoint'],plan['model'])!=(price,budget,cfg.base_url.rstrip('/'),cfg.model_id):
            st.session_state.pop(key,None);st.caption('设置已变化，请重新预览。');return
        st.caption('仅发送本次预览中的测试文字；记录供应商返回的用量，未提供时标为不可用。')
        consent=st.checkbox('我同意将以上两段测试文字发送至显示的服务，按本次设置检测',key='emb_consent_'+plan['plan_hash'])
        if st.button('授权并发送一次检测',key=f'emb_send_{cfg.id}',disabled=not consent):
            st.session_state.pop(key,None)
            try:
                authorization=confirm_embedding(store,plan=plan,confirmed_plan_hash=plan['plan_hash'],confirmed=True)
                st.session_state[f'emb_last_grant_{cfg.id}']=authorization.grant_id
                _probe(cfg,authorization=authorization)
            except ValueError:st.error('授权已失效，请重新核对。未自动重发。')
    identifier=st.session_state.get(f'emb_last_grant_{cfg.id}')
    if identifier:
        receipt=store.embedding_receipt(identifier)
        labels={'dispatched':'已登记发送，等待结果','completed':'已完成','failed':'未生成有效结果或已停止',
            'usage_unknown':'已返回，用量未报告','outcome_unknown':'请求结果待核对',
            'cancelled_before_send':'发送前已取消','budget_exceeded':'历史任务使用量需要核对'}
        st.caption('本次授权：'+('已撤销' if receipt['revoked_at'] else '仅绑定已确认请求')+'；调用状态：'+
            ('、'.join(labels.get(c['state'],'状态待核对') for c in receipt['calls']) or '尚未发送'))
        if st.button('撤销本次检测授权',key=f'emb_revoke_{cfg.id}',disabled=bool(receipt['revoked_at'])):
            store.revoke_embedding(identifier);st.rerun()


def _probe(cfg,*,authorization=None) -> None:
    """实测一次向量化。本地模型首次可能触发下载。"""
    spinner_text = (
        "正在加载本地模型（首次使用需下载权重，可能耗时较久）…"
        if cfg.engine == "local" else "正在请求向量接口…"
    )
    with st.spinner(spinner_text):
        try:
            if cfg.engine!='local' and authorization is None:raise EmbeddingError('本次远程检测尚未授权，未发送。')
            vectors = embed_texts(
                ["珞珈智学", "连接测试"],
                engine=cfg.engine,
                model_id=cfg.model_id,
                base_url=cfg.base_url,
                api_key=cfg.api_key(),
                usage_db=authorization.store.db if authorization is not None else get_db(),
                **(dict(authorization=authorization,purpose='connection_test',document_ids=()) if cfg.engine!='local' else {}),
            )
            dim = len(vectors[0]) if vectors else 0
            if not dim:
                st.session_state[f"emb_probe_{cfg.id}"] = (False, "模型未返回向量", 0)
            elif cfg.dim and dim != cfg.dim:
                st.session_state[f"emb_probe_{cfg.id}"] = (
                    True, f"可用，实际维度 {dim}（配置记录为 {cfg.dim}）", dim,
                )
                EmbeddingConfigRepository(get_db()).set_dim(cfg.id, dim)
            else:
                st.session_state[f"emb_probe_{cfg.id}"] = (
                    True, f"向量化成功，维度 {dim}", dim,
                )
                if not cfg.dim:
                    EmbeddingConfigRepository(get_db()).set_dim(cfg.id, dim)
        except EmbeddingError as exc:
            st.session_state[f"emb_probe_{cfg.id}"] = (False, str(exc), 0)
        except Exception as exc:  # noqa: BLE001
            st.session_state[f"emb_probe_{cfg.id}"] = (False, f"检测失败：{exc}", 0)
    st.rerun()


def _add_form(repo: EmbeddingConfigRepository) -> None:
    st.markdown("##### 添加向量模型 配置")
    engine = st.radio(
        "类型", ["local", "openai"],
        format_func=lambda x: "本地模型（免费、离线可用）" if x == "local" else "远程接口（OpenAI 兼容）",
        horizontal=True, key="add_emb_engine",
    )

    if engine == "local":
        keys = list(LOCAL_EMBEDDING_MODELS.keys())
        model_id = st.selectbox(
            "本地模型", keys,
            format_func=lambda k: f"{LOCAL_EMBEDDING_MODELS[k]['label']} · {LOCAL_EMBEDDING_MODELS[k]['dim']} 维",
            key="add_emb_local_model",
        )
        dim = local_dim(model_id)
        name = st.text_input("配置名称", value=f"本地 {model_id.split('/')[-1]}", key="add_emb_name")
        base_url, api_key, protocol = "", "", "openai"
    else:
        choices = provider_choices()
        keys = [k for k, _ in choices]
        labels = dict(choices)
        provider_key = st.selectbox(
            "供应商", keys, format_func=lambda k: labels.get(k, k), key="add_emb_provider",
        )
        p = PROVIDERS[provider_key]
        name = st.text_input("配置名称", value=f"{p.label} 向量", key="add_emb_name")
        base_url = st.text_input(
            "接口地址（Base URL）", value=p.base_url, key=f"add_emb_url_{provider_key}",
            placeholder="https://api.example.com/v1",
        )
        if p.embedding_models:
            model_id = st.selectbox(
                "模型标识（Model ID）", p.embedding_models, key=f"add_emb_model_{provider_key}",
            )
        else:
            model_id = st.text_input(
                "模型标识（Model ID）", key=f"add_emb_model_text_{provider_key}",
                placeholder="例如 text-embedding-3-small",
            )
        api_key = st.text_input(
            "接口密钥（API Key）", value="", type="password", key=f"add_emb_key_{provider_key}",
        )
        dim = 0
        protocol = "openai"
        st.caption("更换向量模型后，已有资料可能需要重建问答索引。")

    if st.button("保存向量模型 配置", type="primary", use_container_width=True, key="add_emb_save"):
        if not str(model_id).strip():
            st.error("请填写模型名称或编号")
            return
        try:
            new_id = repo.create(
                display_name=name,
                engine=engine,
                model_id=str(model_id),
                dim=int(dim or 0),
                base_url=base_url,
                api_key=api_key,
                protocol=protocol,
            )
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state.show_add_emb = False
            _flash(f"已添加向量模型 配置「{name}」")
            st.session_state[f"emb_new_{new_id}"] = True
            st.rerun()
