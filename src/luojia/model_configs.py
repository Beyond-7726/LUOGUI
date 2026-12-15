"""模型配置仓储：对话模型与 Embedding 配置分离管理。

安全约定
--------
* 数据库只存 secret_ref（随机引用键），不存明文 Key。
* 明文 Key 交给 security 模块存入系统凭据管理器。
* 删除配置时同步清除对应密钥，不留残骸。
* 同一时刻只有一个 is_active=1 的对话模型 / Embedding 配置。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from luojia import security
from luojia.db import Database, get_db
from luojia.providers import get_provider, infer_provider, protocol_of


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ 对话模型
@dataclass(slots=True)
class LLMConfig:
    id: int
    display_name: str
    provider: str
    provider_key: str
    base_url: str
    model_id: str
    protocol: str
    secret_ref: str
    temperature: float
    max_tokens: int
    is_active: int
    last_test_at: str | None
    last_test_ok: int | None
    last_test_msg: str
    created_at: str
    updated_at: str

    @property
    def has_key(self) -> bool:
        return security.has_secret(self.secret_ref)

    @property
    def masked_key(self) -> str:
        return security.mask_secret(security.load_secret(self.secret_ref))

    def api_key(self) -> str | None:
        return security.load_secret(self.secret_ref)

    @property
    def test_badge(self) -> str:
        if self.last_test_ok is None:
            return "未测试"
        return "可用" if self.last_test_ok else "失败"

    @property
    def provider_label(self) -> str:
        return get_provider(self.provider_key).label

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "LLMConfig":
        keys = row.keys()
        provider_key = (
            row["provider_key"]
            if "provider_key" in keys and row["provider_key"]
            else infer_provider(row["base_url"], row["model_id"])
        )
        protocol = (
            row["protocol"]
            if "protocol" in keys and row["protocol"]
            else protocol_of(provider_key)
        )
        return cls(
            id=row["id"],
            display_name=row["display_name"],
            provider=row["provider"],
            provider_key=provider_key,
            base_url=row["base_url"],
            model_id=row["model_id"],
            protocol=protocol,
            secret_ref=row["secret_ref"],
            temperature=float(row["temperature"]),
            max_tokens=int(row["max_tokens"]),
            is_active=int(row["is_active"]),
            last_test_at=row["last_test_at"],
            last_test_ok=row["last_test_ok"],
            last_test_msg=row["last_test_msg"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class LLMConfigRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    # ---------------------------------------------------------- 查询
    def list_all(self) -> list[LLMConfig]:
        rows = self.db.query(
            "SELECT * FROM llm_configs ORDER BY is_active DESC, created_at ASC"
        )
        return [LLMConfig.from_row(r) for r in rows]

    def get(self, config_id: int) -> LLMConfig | None:
        row = self.db.query_one("SELECT * FROM llm_configs WHERE id = ?", (config_id,))
        return LLMConfig.from_row(row) if row else None

    def get_active(self) -> LLMConfig | None:
        row = self.db.query_one("SELECT * FROM llm_configs WHERE is_active = 1 LIMIT 1")
        return LLMConfig.from_row(row) if row else None

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM llm_configs"))

    # ---------------------------------------------------------- 写入
    def create(
        self,
        *,
        display_name: str,
        base_url: str,
        model_id: str,
        api_key: str,
        provider_key: str = "custom",
        protocol: str = "",
        temperature: float = 0.3,
        max_tokens: int = 2048,
        make_active: bool = True,
    ) -> int:
        display_name = (display_name or "").strip()
        base_url = (base_url or "").strip()
        model_id = (model_id or "").strip()
        if not display_name:
            raise ValueError("配置名称不能为空")
        if not base_url:
            raise ValueError("Base URL 不能为空")
        if not model_id:
            raise ValueError("Model ID 不能为空")

        provider = get_provider(provider_key)
        proto = protocol or provider.protocol

        secret_ref = security.make_secret_ref("llm")
        if (api_key or "").strip():
            security.save_secret(secret_ref, api_key)

        now = _now()
        cur = self.db.execute(
            """INSERT INTO llm_configs
               (display_name, provider, provider_key, base_url, model_id,
                protocol, secret_ref, temperature, max_tokens, is_active,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,0,?,?)""",
            (
                display_name,
                provider.key,
                provider.key,
                base_url,
                model_id,
                proto,
                secret_ref,
                float(temperature),
                int(max_tokens),
                now,
                now,
            ),
        )
        new_id = int(cur.lastrowid or 0)
        if make_active or self.count() == 1:
            self.activate(new_id)
        return new_id

    def update(
        self,
        config_id: int,
        *,
        display_name: str | None = None,
        base_url: str | None = None,
        model_id: str | None = None,
        api_key: str | None = None,
        provider_key: str | None = None,
        protocol: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> None:
        current = self.get(config_id)
        if current is None:
            raise ValueError("配置不存在")

        # api_key 为空/None 都表示「保持原密钥」，只有明确新值才覆盖，
        # 避免编辑其他字段时误清密钥。
        if api_key and api_key.strip():
            if current.secret_ref:
                security.save_secret(current.secret_ref, api_key.strip())
            else:
                ref = security.make_secret_ref("llm")
                security.save_secret(ref, api_key.strip())
                self.db.execute(
                    "UPDATE llm_configs SET secret_ref = ? WHERE id = ?", (ref, config_id)
                )

        new_provider_key = provider_key or current.provider_key
        provider = get_provider(new_provider_key)
        new_protocol = protocol or (
            provider.protocol if provider_key else current.protocol
        )

        self.db.execute(
            """UPDATE llm_configs
               SET display_name = ?, provider = ?, provider_key = ?, base_url = ?,
                   model_id = ?, protocol = ?, temperature = ?, max_tokens = ?,
                   updated_at = ?
               WHERE id = ?""",
            (
                (display_name or current.display_name).strip(),
                provider.key,
                provider.key,
                (base_url if base_url is not None else current.base_url).strip(),
                (model_id if model_id is not None else current.model_id).strip(),
                new_protocol,
                float(temperature if temperature is not None else current.temperature),
                int(max_tokens if max_tokens is not None else current.max_tokens),
                _now(),
                config_id,
            ),
        )

    def delete(self, config_id: int) -> None:
        current = self.get(config_id)
        if current is None:
            return
        was_active = current.is_active == 1
        self.db.execute("DELETE FROM llm_configs WHERE id = ?", (config_id,))
        if current.secret_ref:
            security.delete_secret(current.secret_ref)
        if was_active:
            rows = self.db.query("SELECT id FROM llm_configs ORDER BY created_at ASC LIMIT 1")
            if rows:
                self.activate(int(rows[0]["id"]))

    def activate(self, config_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE llm_configs SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                "UPDATE llm_configs SET is_active = 1, updated_at = ? WHERE id = ?",
                (_now(), config_id),
            )

    def record_test(self, config_id: int, ok: bool, message: str) -> None:
        self.db.execute(
            """UPDATE llm_configs
               SET last_test_at = ?, last_test_ok = ?, last_test_msg = ?, updated_at = ?
               WHERE id = ?""",
            (_now(), 1 if ok else 0, (message or "")[:500], _now(), config_id),
        )

    def clear_test(self, config_id: int) -> None:
        self.db.execute(
            """UPDATE llm_configs
               SET last_test_at = NULL, last_test_ok = NULL, last_test_msg = ''
               WHERE id = ?""",
            (config_id,),
        )

    def duplicate(self, config_id: int) -> int:
        """复制一份配置（密钥一并复制），方便基于已有配置改模型名。"""
        src = self.get(config_id)
        if src is None:
            raise ValueError("配置不存在")
        key = src.api_key() or ""
        return self.create(
            display_name=f"{src.display_name} 副本",
            base_url=src.base_url,
            model_id=src.model_id,
            api_key=key,
            provider_key=src.provider_key,
            protocol=src.protocol,
            temperature=src.temperature,
            max_tokens=src.max_tokens,
            make_active=False,
        )


# ------------------------------------------------------------------ Embedding
@dataclass(slots=True)
class EmbeddingConfig:
    id: int
    display_name: str
    engine: str
    protocol: str
    model_id: str
    base_url: str
    secret_ref: str
    dim: int
    is_active: int
    created_at: str
    updated_at: str

    @property
    def has_key(self) -> bool:
        return bool(self.secret_ref) and security.has_secret(self.secret_ref)

    @property
    def masked_key(self) -> str:
        if not self.secret_ref:
            return "不需要"
        return security.mask_secret(security.load_secret(self.secret_ref))

    def api_key(self) -> str:
        return security.load_secret(self.secret_ref) or ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "EmbeddingConfig":
        keys = row.keys()
        return cls(
            id=row["id"],
            display_name=row["display_name"],
            engine=row["engine"],
            protocol=row["protocol"] if "protocol" in keys else "openai",
            model_id=row["model_id"],
            base_url=row["base_url"],
            secret_ref=row["secret_ref"],
            dim=int(row["dim"]),
            is_active=int(row["is_active"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class EmbeddingConfigRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    def list_all(self) -> list[EmbeddingConfig]:
        rows = self.db.query(
            "SELECT * FROM embedding_configs ORDER BY is_active DESC, id ASC"
        )
        return [EmbeddingConfig.from_row(r) for r in rows]

    def get(self, config_id: int) -> EmbeddingConfig | None:
        row = self.db.query_one("SELECT * FROM embedding_configs WHERE id = ?", (config_id,))
        return EmbeddingConfig.from_row(row) if row else None

    def get_active(self) -> EmbeddingConfig | None:
        row = self.db.query_one("SELECT * FROM embedding_configs WHERE is_active = 1 LIMIT 1")
        return EmbeddingConfig.from_row(row) if row else None

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM embedding_configs"))

    def create(
        self,
        *,
        display_name: str,
        engine: str,
        model_id: str,
        dim: int = 0,
        base_url: str = "",
        api_key: str = "",
        protocol: str = "openai",
        make_active: bool = False,
    ) -> int:
        display_name = (display_name or "").strip()
        model_id = (model_id or "").strip()
        if not display_name:
            raise ValueError("配置名称不能为空")
        if not model_id:
            raise ValueError("Model ID 不能为空")
        if engine in ("openai", "remote") and not (base_url or "").strip():
            raise ValueError("远程 Embedding 需要填写 Base URL")

        secret_ref = ""
        if engine in ("openai", "remote") and (api_key or "").strip():
            secret_ref = security.make_secret_ref("emb")
            security.save_secret(secret_ref, api_key)

        now = _now()
        cur = self.db.execute(
            """INSERT INTO embedding_configs
               (display_name, engine, protocol, model_id, base_url, secret_ref,
                dim, is_active, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,0,?,?)""",
            (
                display_name,
                "openai" if engine == "remote" else engine,
                protocol,
                model_id,
                (base_url or "").strip(),
                secret_ref,
                int(dim),
                now,
                now,
            ),
        )
        new_id = int(cur.lastrowid or 0)
        if make_active or self.count() == 1:
            self.activate(new_id)
        return new_id

    def update(
        self,
        config_id: int,
        *,
        display_name: str | None = None,
        model_id: str | None = None,
        dim: int | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        engine: str | None = None,
        protocol: str | None = None,
    ) -> None:
        current = self.get(config_id)
        if current is None:
            raise ValueError("配置不存在")

        new_engine = engine or current.engine
        if api_key and api_key.strip() and new_engine != "local":
            if current.secret_ref:
                security.save_secret(current.secret_ref, api_key.strip())
            else:
                ref = security.make_secret_ref("emb")
                security.save_secret(ref, api_key.strip())
                self.db.execute(
                    "UPDATE embedding_configs SET secret_ref = ? WHERE id = ?",
                    (ref, config_id),
                )

        self.db.execute(
            """UPDATE embedding_configs
               SET display_name = ?, engine = ?, protocol = ?, model_id = ?,
                   base_url = ?, dim = ?, updated_at = ?
               WHERE id = ?""",
            (
                (display_name or current.display_name).strip(),
                new_engine,
                protocol or current.protocol,
                (model_id or current.model_id).strip(),
                (base_url if base_url is not None else current.base_url).strip(),
                int(dim if dim is not None else current.dim),
                _now(),
                config_id,
            ),
        )

    def delete(self, config_id: int) -> None:
        current = self.get(config_id)
        if current is None:
            return
        if self.count() <= 1:
            raise ValueError("至少需要保留一个 Embedding 配置")
        was_active = current.is_active == 1
        self.db.execute("DELETE FROM embedding_configs WHERE id = ?", (config_id,))
        if current.secret_ref:
            security.delete_secret(current.secret_ref)
        if was_active:
            rows = self.db.query("SELECT id FROM embedding_configs ORDER BY id ASC LIMIT 1")
            if rows:
                self.activate(int(rows[0]["id"]))

    def activate(self, config_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE embedding_configs SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                "UPDATE embedding_configs SET is_active = 1, updated_at = ? WHERE id = ?",
                (_now(), config_id),
            )

    def set_dim(self, config_id: int, dim: int) -> None:
        self.db.execute(
            "UPDATE embedding_configs SET dim = ?, updated_at = ? WHERE id = ?",
            (int(dim), _now(), config_id),
        )
