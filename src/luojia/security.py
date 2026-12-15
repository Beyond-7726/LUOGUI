"""API Key 安全存储。

策略（从优到劣依次降级）：
1. 系统凭据管理器 —— Windows 凭据管理器 / macOS 钥匙串 / Linux Secret Service（keyring）。
2. 本地受保护文件 —— 使用机器绑定密钥派生的 Fernet 加密后落盘，文件权限收紧。

无论哪种方式，数据库里只保存「引用键」(secret_ref)，绝不出现明文 Key；
前端只展示掩码（sk-****abcd），日志中统一走 mask_secret()。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import platform
import uuid
from pathlib import Path

from luojia.config import SECRET_FALLBACK

logger = logging.getLogger(__name__)

_SERVICE_NAME = "luojia-study-agent"


# ------------------------------------------------------------------ 掩码
def mask_secret(secret: str | None) -> str:
    """把 API Key 变成可安全展示的形式：sk-******a1b2。"""
    if not secret:
        return "未设置"
    s = secret.strip()
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:3]}{'*' * 6}{s[-4:]}"


# ------------------------------------------------------------------ keyring
def _keyring_backend():
    try:
        import keyring
        from keyring.backends import fail

        backend = keyring.get_keyring()
        if isinstance(backend, fail.Keyring):
            return None
        return keyring
    except Exception:  # pragma: no cover - 环境相关
        return None


# ------------------------------------------------------------------ 文件加密兜底
def _machine_key() -> bytes:
    """由机器标识派生 32 字节密钥（best effort，非密码学强隔离）。"""
    seed_parts = [
        platform.node(),
        platform.machine(),
        str(uuid.getnode()),
        os.getenv("USERNAME") or os.getenv("USER") or "",
        "luojia-study-agent",
    ]
    digest = hashlib.sha256("|".join(seed_parts).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _load_fallback() -> dict[str, str]:
    if not SECRET_FALLBACK.exists():
        return {}
    try:
        raw = json.loads(SECRET_FALLBACK.read_text(encoding="utf-8"))
        return {k: _decrypt(v) for k, v in raw.items()}
    except Exception:
        logger.warning("本地密钥文件读取失败，已忽略", exc_info=True)
        return {}


def _save_fallback(data: dict[str, str]) -> None:
    SECRET_FALLBACK.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: _encrypt(v) for k, v in data.items()}
    SECRET_FALLBACK.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(SECRET_FALLBACK, 0o600)
    except OSError:
        pass


def _fernet():
    from cryptography.fernet import Fernet  # 由 keyring/chromadb 间接提供

    return Fernet(_machine_key())


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt(value: str) -> str:
    return _fernet().decrypt(value.encode("ascii")).decode("utf-8")


# ------------------------------------------------------------------ 对外接口
def storage_backend_name() -> str:
    return "系统凭据管理器" if _keyring_backend() else "本地加密文件"


def save_secret(ref: str, secret: str) -> None:
    """按 ref 保存密钥（幂等覆盖）。"""
    secret = (secret or "").strip()
    if not secret:
        return
    kr = _keyring_backend()
    if kr:
        try:
            kr.set_password(_SERVICE_NAME, ref, secret)
            return
        except Exception:
            logger.warning("系统凭据写入失败，降级为本地加密文件", exc_info=True)
    data = _load_fallback()
    data[ref] = secret
    _save_fallback(data)


def load_secret(ref: str) -> str | None:
    if not ref:
        return None
    kr = _keyring_backend()
    if kr:
        try:
            value = kr.get_password(_SERVICE_NAME, ref)
            if value:
                return value
        except Exception:
            logger.warning("系统凭据读取失败，尝试本地文件", exc_info=True)
    return _load_fallback().get(ref)


def delete_secret(ref: str) -> None:
    if not ref:
        return
    kr = _keyring_backend()
    if kr:
        try:
            kr.delete_password(_SERVICE_NAME, ref)
        except Exception:
            pass
    data = _load_fallback()
    if ref in data:
        data.pop(ref, None)
        _save_fallback(data)


def make_secret_ref(prefix: str = "llm") -> str:
    """生成不可猜测的引用键。"""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def has_secret(ref: str) -> bool:
    return bool(load_secret(ref))
