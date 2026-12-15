"""Embedding 引擎：本地 fastembed 与远程 OpenAI 兼容接口双通道。

与对话模型完全独立：两边各有自己的配置、自己的连接测试。
本地模型首次使用会自动下载权重到 data/cache，之后离线可用。
"""

from __future__ import annotations

import os
import threading

import numpy as np

from luojia.config import CACHE_DIR, LOCAL_EMBEDDING_MODELS

# 国内直连 huggingface.co 常常超时。默认走 hf-mirror 镜像，
# 用户如需官方源，可设 LJUOIA_HF_ENDPOINT 或 HF_ENDPOINT 覆盖。
_HF_MIRROR = "https://hf-mirror.com"


def _configure_hf_endpoint() -> str:
    """在导入 huggingface_hub 之前设置下载源。"""
    endpoint = (
        os.getenv("LUOJIA_HF_ENDPOINT")
        or os.getenv("HF_ENDPOINT")
        or _HF_MIRROR
    )
    os.environ.setdefault("HF_ENDPOINT", endpoint)
    # fastembed / huggingface_hub 均读取该变量
    os.environ["HF_ENDPOINT"] = endpoint
    return endpoint


class EmbeddingError(RuntimeError):
    """Embedding 相关错误。"""


_model_lock = threading.Lock()
_loaded: dict[str, object] = {}


def _local_model(model_id: str):
    """按需加载并缓存本地模型（同进程内只加载一次）。"""
    if model_id in _loaded:
        return _loaded[model_id]
    with _model_lock:
        if model_id in _loaded:
            return _loaded[model_id]
        # 必须在 import fastembed 之前设置镜像地址
        _configure_hf_endpoint()
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:  # pragma: no cover
            raise EmbeddingError("未安装 fastembed，无法使用本地 Embedding") from exc

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        model = TextEmbedding(
            model_name=model_id,
            cache_dir=str(CACHE_DIR),
            threads=min(4, (threading.active_count() or 1)),
        )
        _loaded[model_id] = model
        return model


def local_dim(model_id: str) -> int:
    meta = LOCAL_EMBEDDING_MODELS.get(model_id)
    return int(meta["dim"]) if meta else 0


def is_model_downloaded(model_id: str) -> bool:
    """判断权重是否已在本地缓存。

    fastembed 会把部分模型名改写成 Qdrant 官方镜像（例如
    ``BAAI/bge-small-zh-v1.5`` → ``Qdrant/bge-small-zh-v1.5``），
    因此不能只按原模型名匹配，要同时看两段（组织名 + 模型名）。
    """
    if not CACHE_DIR.exists():
        return False

    parts = [p for p in model_id.split("/") if p]
    # 组织名可能被改写，只取最后一段（模型名）作为必要匹配项
    tail = parts[-1] if parts else model_id
    tail_key = tail.lower()

    for path in CACHE_DIR.rglob("*"):
        if not path.is_dir():
            continue
        name = path.name.lower()
        # huggingface 缓存目录形如 models--Qdrant--bge-small-zh-v1.5
        if tail_key in name and name.startswith("models--"):
            # 目录里必须有实际权重文件，避免只有空壳目录
            try:
                has_weight = any(
                    f.suffix in (".onnx", ".bin", ".safetensors", ".gguf")
                    for f in path.rglob("*")
                    if f.is_file()
                )
            except OSError:
                continue
            if has_weight:
                return True
    return False


def embed_local(texts: list[str], model_id: str, batch_size: int = 32) -> list[list[float]]:
    if not texts:
        return []
    try:
        model = _local_model(model_id)
        vectors = model.embed(texts, batch_size=batch_size)
        return [np.asarray(v, dtype=np.float32).tolist() for v in vectors]
    except EmbeddingError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingError(
            f"本地 Embedding 失败（{model_id}）：{exc}。"
            "首次使用需要联网下载模型权重，请检查网络后重试。"
        ) from exc


def embed_remote(
    texts: list[str],
    *,
    base_url: str,
    api_key: str,
    model_id: str,
    timeout: float = 60.0,
    authorization=None,
    purpose: str = '',
    document_ids=(),
) -> list[list[float]]:
    if not texts:
        return []
    # The leaf is the mandatory gate: direct calls, indexing, query vectors,
    # background jobs and connection tests cannot bypass it.
    from luojia.cloud_authorization import EmbeddingAuthorization
    from luojia.ai_task_store import AITaskStore
    if type(authorization) is not EmbeddingAuthorization or type(authorization.store) is not AITaskStore:
        raise EmbeddingError('远程向量处理尚未获得本次发送授权，已阻止发送。请使用本地模型，或先核对并授权本次请求。')
    texts=list(texts)  # detach from a concurrently mutated caller list
    call_id=None;sent=False;response=None;valid=False;vectors=None
    try:
        if type(timeout) not in (int,float) or not 0<timeout<=600:raise ValueError('invalid_timeout')
        call_id=authorization.dispatch(texts,endpoint=base_url,model=model_id,purpose=purpose,document_ids=document_ids)
        from openai import OpenAI
        import httpx
        import math
        # No SDK retries, redirect forwarding or inherited HTTP proxy settings.
        with httpx.Client(trust_env=False,follow_redirects=False) as http:
            with OpenAI(base_url=base_url.rstrip('/'),api_key=api_key or 'not-required',
                        timeout=timeout,max_retries=0,http_client=http) as client:
                authorization.store.check_embedding_send(authorization.grant_id,call_id)
                sent=True  # uncertainty begins before invoking the network stack
                response=client.embeddings.create(model=model_id,input=texts,encoding_format='float')
        ordered=sorted(response.data,key=lambda d:d.index)
        vectors=[list(d.embedding) for d in ordered]
        valid=(response.model==model_id and [d.index for d in ordered]==list(range(len(texts)))
            and bool(vectors) and bool(vectors[0]) and all(len(v)==len(vectors[0]) and
                all(type(x) in (int,float) and math.isfinite(x) for x in v) for v in vectors))
    except Exception:
        # Never echo provider text, request contents or credentials into the UI.
        valid=False
    if call_id is not None:
        usage=getattr(getattr(response,'usage',None),'prompt_tokens',None)
        try:
            valid=authorization.store.finish_embedding(authorization.grant_id,call_id,valid=valid,
                usage=usage,model_returned=getattr(response,'model',None),sent=sent)
            from luojia.ai_usage import UsageLedger
            UsageLedger(authorization.store.db).embedding_receipt(authorization.grant_id,
                authorization.store.embedding_receipt(authorization.grant_id))
        except Exception:
            # Durable dispatched receipt/reservation remains; never retry.
            valid=False
    if not valid:
        raise EmbeddingError('远程向量请求被授权检查阻止，或请求结果未能确认。已保留调用记录；不会自动重发，请核对授权、范围及费用。') from None
    return vectors


def embed_texts(
    texts: list[str],
    *,
    engine: str,
    model_id: str,
    base_url: str = "",
    api_key: str = "",
    authorization=None,
    purpose: str = '',
    document_ids=(),
    usage_db=None,
) -> list[list[float]]:
    """统一入口：按配置的引擎类型分发。"""
    if engine == "local":
        if usage_db is None:return embed_local(texts, model_id)
        from luojia.ai_usage import UsageLedger
        from uuid import uuid4
        import time
        ledger=UsageLedger(usage_db);identifier='embedding-local:'+uuid4().hex;started=time.monotonic()
        fields=dict(operation_type='embedding',provider='local',model=model_id,embedding=True)
        ledger.record(identifier,status='running',**fields)
        try:result=embed_local(texts,model_id)
        except BaseException:
            ledger.record(identifier,status='failed',duration_ms=(time.monotonic()-started)*1000,**fields)
            raise
        ledger.record(identifier,status='succeeded' if len(result)==len(texts) else 'partial',
            processed_items=len(result),processed_chars=sum(map(len,texts)) if len(result)==len(texts) else None,
            duration_ms=(time.monotonic()-started)*1000,**fields)
        return result
    if engine in ("openai", "remote"):
        return embed_remote(
            texts, base_url=base_url, api_key=api_key, model_id=model_id,
            authorization=authorization,purpose=purpose,document_ids=document_ids,
        )
    raise EmbeddingError(f"未知的 Embedding 引擎类型：{engine}")


def probe_local(model_id: str) -> tuple[bool, str, int]:
    """本地模型可用性探测：试跑一条短文本。

    返回 (是否可用, 说明, 维度)。首次调用会触发下载，可能较慢。
    """
    try:
        vectors = embed_local(["珞珈智学", "连接测试"], model_id)
    except EmbeddingError as exc:
        return False, str(exc), 0
    except Exception as exc:  # noqa: BLE001
        return False, f"探测失败：{exc}", 0
    if not vectors:
        return False, "模型未返回向量", 0
    dim = len(vectors[0])
    expected = local_dim(model_id)
    if expected and dim != expected:
        return (
            True,
            f"可用，但实际维度 {dim} 与预期 {expected} 不一致，建议修正配置",
            dim,
        )
    return True, f"本地模型可用，维度 {dim}", dim
