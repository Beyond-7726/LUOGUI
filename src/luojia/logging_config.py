"""日志配置：控制台 + 滚动文件，自动脱敏 API Key。

脱敏规则**不在本文件里**，统一来自 :mod:`luojia.redact`
（Phase 4.3.2-A 收口：日志、Agent trace、界面展示共用一份规则，
避免两处各改一半）。
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from luojia.config import LOG_DIR, ensure_dirs
from luojia.redact import redact


class SecretFilter(logging.Filter):
    """在日志落盘前抹掉疑似密钥。

    注意：filter 只能改 ``record.msg``，**改不到 traceback 文本** ——
    ``Formatter`` 是在 filter 之后才把 ``exc_info`` 拼进输出的。
    所以要往日志里写异常文本时，必须先自己 ``redact()``
    （``agent/registry.py`` 就是这么做的）。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        record.msg = redact(msg)
        record.args = ()
        return True


def setup_logging(level: int = logging.INFO) -> None:
    ensure_dirs()
    root = logging.getLogger()
    if getattr(root, "_luojia_configured", False):
        return
    root.setLevel(level)
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(SecretFilter())
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        LOG_DIR / "app.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(SecretFilter())
    root.addHandler(file_handler)

    for noisy in ("httpx", "httpcore", "chromadb", "urllib3", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    root._luojia_configured = True  # type: ignore[attr-defined]
