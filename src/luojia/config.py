"""珞珈智学 Luojia Study Agent —— 全局路径与常量配置。

运行时数据位置按「桌面应用」惯例放置：

- Windows：``%LOCALAPPDATA%/LuojiaStudy``
- macOS：``~/Library/Application Support/LuojiaStudy``
- Linux：``~/.local/share/LuojiaStudy``

可用环境变量 ``LUOJIA_DATA_DIR`` 覆盖（开发、备份、多实例时有用）。
程序关闭后数据仍在，不依赖任何云端文件存储。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------- 应用信息
APP_NAME = "洛龟"
APP_NAME_EN = "LuoGui"
APP_VERSION = "1.0.0-phase5.1"
# 界面版本独立于决定历史数据目录的兼容版本。
DISPLAY_VERSION = "5.2 · UX15"
APP_SLOGAN = "本地优先的个人知识库 · 让每一份课程资料都能被问到"

# ---------------------------------------------------------------- 目录布局
# 项目根目录 = 本文件的上两级（src/luojia/config.py -> 项目根）
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_data_dir() -> Path:
    """按操作系统惯例返回用户级数据目录。"""
    override = os.getenv("LUOJIA_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()

    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    # Release candidates default to their own trial assets; explicit overrides still win.
    # 每个试运行批次用独立数据目录：换版本不覆盖上一批的用户资料。
    if "-phase5.1" in APP_VERSION:
        directory = "LuojiaStudy-P510"
    elif "-phase5.0" in APP_VERSION:
        directory = "LuojiaStudy-P500"
    elif "-phase4.29-rc7" in APP_VERSION:
        directory = "LuojiaStudy-P429-RC7"
    elif "-r03c-rc" in APP_VERSION or "-phase4.28-rc6" in APP_VERSION:
        directory = "LuojiaStudy-R03C-RC"
    else:
        directory = "LuojiaStudy"
    return (root / directory).resolve()


DATA_DIR = _default_data_dir()

# 旧版本把数据放在项目内的 data/ 下，这里记录一下用于一次性迁移
LEGACY_DATA_DIR = PROJECT_ROOT / "data"

DB_PATH = DATA_DIR / "luojia.db"          # 元数据库（SQLite）
UPLOAD_DIR = DATA_DIR / "uploads"         # 用户原始学习文件
CHROMA_DIR = DATA_DIR / "chroma"          # 向量索引持久化目录
LOG_DIR = DATA_DIR / "logs"               # 运行日志
CACHE_DIR = DATA_DIR / "cache"            # Embedding / 解析缓存
SECRET_FALLBACK = DATA_DIR / ".secret_store.json"  # keyring 不可用时的降级文件

ASSETS_DIR = PROJECT_ROOT / "assets"

# ---------------------------------------------------------------- 业务常量
SUPPORTED_EXTENSIONS = (".pdf", ".pptx", ".docx", ".txt", ".md")

#: 图片型资料。**只有走 OCR 才能变成文字**，所以它们与上面的「可直接解析」
#: 格式分开列：上传入口允许选，但本机没有识别引擎时要在上传那一刻就说明，
#: 而不是等索引跑完再报「没有可提取的文本」。
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")

#: 上传入口接受的完整列表（文档 + 图片）。
UPLOAD_EXTENSIONS = SUPPORTED_EXTENSIONS + IMAGE_EXTENSIONS

FILE_TYPE_LABELS = {
    ".pdf": "PDF 文档",
    ".pptx": "PowerPoint",
    ".docx": "Word 文档",
    ".txt": "纯文本",
    ".md": "Markdown",
    ".png": "图片",
    ".jpg": "图片",
    ".jpeg": "图片",
    ".webp": "图片",
    ".bmp": "图片",
    ".tif": "图片",
    ".tiff": "图片",
}


def is_image(name: str) -> bool:
    """按扩展名判断是不是图片资料。"""
    from pathlib import Path

    return Path(name).suffix.lower() in IMAGE_EXTENSIONS

# 单个文件大小上限（MB），与 .streamlit/config.toml 的 maxUploadSize 保持一致
MAX_UPLOAD_MB = 200

# ---------------------------------------------------------------- 后台任务开关（Phase 5.2 G1.3）
# 上传资料后的索引执行方式：
#   auto       表已初始化且 worker 可用 → 提交后台任务，否则回退同步（默认）
#   background 强制后台；条件不满足时**报错**，不静默降级（便于验收排查）
#   sync       强制同步，等价于 5.1 及以前的行为（回退开关）
# 环境变量 LUOJIA_TASK_INGEST_MODE 优先，方便不改代码做对照实验。
TASK_INGEST_MODES = ("auto", "background", "sync")
TASK_INGEST_MODE_DEFAULT = "auto"


def task_ingest_mode() -> str:
    """当前生效的上传索引执行方式。非法值按默认处理，不抛错。

    不抛错是有意的：这个值来自环境变量，写错一个字母就让整个上传页崩掉
    是不划算的；返回默认值并在任务中心显示实际模式，问题可观测。
    """
    value = (os.getenv("LUOJIA_TASK_INGEST_MODE") or TASK_INGEST_MODE_DEFAULT).strip().lower()
    return value if value in TASK_INGEST_MODES else TASK_INGEST_MODE_DEFAULT

# ---------------------------------------------------------------- 切分参数
CHUNK_SIZE = 700          # 单块目标字符数
CHUNK_OVERLAP = 120       # 相邻块重叠字符数
MIN_CHUNK_CHARS = 60      # 小于该长度的块会被并入上一块

# ---------------------------------------------------------------- 检索参数
DEFAULT_TOP_K = 5
CHROMA_COLLECTION_PREFIX = "luojia_course_"   # 每个课程一个 collection

# RAG 召回与判定
RAG_TOP_K = 5                  # 全库检索默认召回片段数
RAG_MAX_TOP_K = 20             # 界面允许的上限
# 低于此相似度视为不相关。0.50 来自实测（tests/rag_threshold_probe.py）：
# 资料内问题 top1 中位 0.67，资料外问题 top1 上限 0.46。
# 早期设 0.35，结果无关问题也被塞进上下文，模型白调一次才拒答。
RAG_MIN_SCORE = 0.50
# 低于阈值但接近时（差 0.10 以内）提示"可能只差一点"，避免误判为资料缺失。
# 差得远就不提示了，否则每个无关问题都会收到"调低阈值"的噪音建议。
RAG_NEAR_MISS_MARGIN = 0.10
RAG_CONTEXT_CHAR_BUDGET = 6000 # 拼进 prompt 的片段总字符预算，防止超长
RAG_HISTORY_TURNS = 4          # 带入上下文的历史轮数（不含引用块，避免膨胀）

# 混合检索（BM25 + 向量，RRF 融合）
# 默认关闭：向量检索已经够用，多一套索引就多一份出错的可能。
# 打开后**阈值语义不变**——0.50 仍然是对"向量相似度"的要求，
# BM25 只负责在已过阈值的候选里重排，不会把低分片段"捞"进上下文。
RAG_HYBRID_ENABLED = False
RAG_RRF_K = 60                 # RRF 平滑常数，论文常用 60
RAG_HYBRID_POOL_FACTOR = 4     # 向量候选池 = top_k × 该系数，给重排留余量

# ---------------------------------------------------------------- 灰区锚定（Phase 4.2.3）
# 为什么需要它
# ------------
# 4.2.2 实测：资料外问题 4/6 被误接受，最高分 0.5585，离 0.50 阈值只有
# −0.059 的余量。但**不能因此抬高阈值**——那会连带拒掉资料内的问题。
#
# 观察到的规律：误接受的题分数都挤在 0.50~0.60 这个窄带里，
# 而资料内问题的 top1 大多在 0.65 以上。所以按分数分段处理：
#
#   ≥ 0.65        高置信，直接收（不校验，避免误伤改写提问）
#   0.50~0.65     灰区，要求"字面锚定"——问题里的词得真在片段里出现
#   < 0.50        仍按原阈值拒绝
#
# 锚定用「问题汉字的 2-gram 在片段中的覆盖率」，不依赖任何词表。
#
# 门槛怎么定的（实测数据，不是拍脑袋）
# ------------------------------------
# 加上 IDF 加权后，逐档扫描 0.15~0.30（57 题、9 门课、174 片段）：
#
#   0.15  挡外 5/6  召回 0.961  MRR 0.8971
#   0.16  挡外 6/6  召回 0.961  MRR 0.8971   ← 挡住最后一道的临界点
#   0.20  挡外 6/6  召回 0.961  MRR 0.8971
#   0.21  挡外 6/6  召回 0.961  MRR 0.8971   ← 开始误拒的临界点
#   0.22  挡外 6/6  召回 0.941  MRR 0.8775   （误拒 r-01）
#
# 0.16~0.21 是一整段"零代价"平台期，取中位 0.18，两边各留约 0.02 余量。
# 最初用的是 0.15，正好放过了 n-06（覆盖率 0.158），差 0.008 就差一道题——
# 这也说明不该把门槛压在区间边缘上。
RAG_ANCHOR_ENABLED = True
RAG_ANCHOR_BAND_LOW = 0.50     # 灰区下界（低于它照旧拒绝）
RAG_ANCHOR_BAND_HIGH = 0.65    # 灰区上界（高于它直接收）
RAG_ANCHOR_MIN_COVERAGE = 0.18 # 灰区内要求的最低锚定覆盖率（IDF 加权后）
RAG_ANCHOR_NGRAM = 2           # 锚定用的 n-gram 长度

# ---------------------------------------------------------------- 模型默认值
DEFAULT_CHAT_TEMPERATURE = 0.3
DEFAULT_MAX_TOKENS = 2048

# ---------------------------------------------------------------- Agent 主循环预算（Phase 4.3.2-D）
# Agent 是自主循环，「模型停不下来 / 工具结果太大 / 网络太慢」都会被放大成
# 真实费用与等待。九项预算各自封顶；runner 一律经 agent_limit() 读取 ——
# 常量改坏也会被钳制在硬上下限内。上限不是建议值而是硬限制，
# 用来防「一个手误变成一次跑飞」。
AGENT_MAX_STEPS = 6            # 单任务模型请求轮次上限（含预算耗尽后的一次最终综合请求）
AGENT_MAX_TOOL_CALLS = 12      # 单任务全程工具调用总次数
AGENT_MAX_CALLS_PER_STEP = 2   # 单轮最多执行的工具调用数，超出的调用结构化错误回填
AGENT_TOOL_TIMEOUT = 30.0      # 单次工具调用期望上限（秒）。handler 是同步的，
                               # 真超时无法强杀（不引入后台线程），只能如实记录进 warnings
AGENT_MODEL_TIMEOUT = 120.0    # 单次模型请求超时（秒）
AGENT_TOTAL_DEADLINE = 240.0   # 整个任务的总时限（秒），每轮模型调用前检查
AGENT_TOKEN_BUDGET = 24000     # 输入+输出 token 预算；usage 未知不得按 0 计入
# Phase 4.4-B4：深度学习任务的 token 天花板。**只抬这一项**，轮次 / 调用次数 /
# 总时限三项硬保护一律不动 —— 要解决的是「跨课程多轮检索 + 生成提纲这类任务
# 在第 5~6 轮被 token 预算收口」，不是「允许它无限检索」。
# 普通任务仍走上面那个 24000：预算不是配额，但更高的天花板意味着更晚收口，
# 也就意味着更大的一次性花费，所以必须由调用方**显式选择**，不做全局默认。
AGENT_DEEP_TOKEN_BUDGET = 40000
AGENT_RESULT_CHAR_CAP = 6000   # 回填消息的单条工具结果字符上限，超出截断并如实标注
AGENT_MAX_REFS = 240           # 一个 ToolContext（= 一个用户任务）可登记的 refs 上限

#: 上述预算常量的硬上下限 (lower, upper)，配合 agent_limit()。
AGENT_LIMITS: dict[str, tuple[float, float]] = {
    "AGENT_MAX_STEPS": (1, 20),
    "AGENT_MAX_TOOL_CALLS": (1, 60),
    "AGENT_MAX_CALLS_PER_STEP": (1, 8),
    "AGENT_TOOL_TIMEOUT": (5.0, 300.0),
    "AGENT_MODEL_TIMEOUT": (15.0, 600.0),
    "AGENT_TOTAL_DEADLINE": (30.0, 1800.0),
    "AGENT_TOKEN_BUDGET": (2000, 200000),
    "AGENT_DEEP_TOKEN_BUDGET": (2000, 200000),
    "AGENT_RESULT_CHAR_CAP": (500, 20000),
    "AGENT_MAX_REFS": (10, 2000),
}


def agent_limit(name: str) -> int | float:
    """读取一项 Agent 预算常量，恒被钳制在 AGENT_LIMITS 的硬上下限内。

    为什么钳制放在读取时而不是写入时：这些常量是模块级、可被改文件的
    途径修改的（桌面打包后就是本地文件），读取时钳制是唯一保证经过的点。
    未登记的名字直接抛 KeyError 而不是默认 0 —— 预算名拼错静默得 0，
    等于把「主循环只跑 0 轮」这种塌方伪装成正常配置。
    """
    try:
        low, high = AGENT_LIMITS[name]
    except KeyError:
        raise KeyError(
            f"预算项 {name} 未在 AGENT_LIMITS 登记硬上下限；新增预算必须显式登记"
        ) from None
    try:
        value = globals()[name]
    except KeyError:
        raise KeyError(f"预算常量 {name} 不存在") from None
    return max(low, min(high, value))

# 内置的 OpenAI 兼容供应商预设，方便「模型管理」页一键填充
PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "protocol": "openai",
        "example_model": "gpt-4o-mini",
    },
    "deepseek": {
        "label": "DeepSeek 深度求索",
        "base_url": "https://api.deepseek.com/v1",
        "protocol": "openai",
        "example_model": "deepseek-chat",
    },
    "dashscope": {
        "label": "阿里云百炼 / 通义千问",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "protocol": "openai",
        "example_model": "qwen-plus",
    },
    "moonshot": {
        "label": "Moonshot 月之暗面",
        "base_url": "https://api.moonshot.cn/v1",
        "protocol": "openai",
        "example_model": "moonshot-v1-8k",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "protocol": "openai",
        "example_model": "glm-4-flash",
    },
    "ollama": {
        "label": "Ollama（本地）",
        "base_url": "http://127.0.0.1:11434/v1",
        "protocol": "openai",
        "example_model": "qwen2.5:7b",
    },
    "custom": {
        "label": "自定义 / 其他兼容接口",
        "base_url": "",
        "protocol": "openai",
        "example_model": "",
    },
}

# 本地 Embedding 模型（fastembed，首次使用自动下载，之后离线可用）
# 名称必须是 fastembed 支持列表中的 model 字段，维度与其 dim 一致
LOCAL_EMBEDDING_MODELS: dict[str, dict[str, object]] = {
    "BAAI/bge-small-zh-v1.5": {
        "label": "BGE Small 中文（推荐，约 92MB）",
        "dim": 512,
    },
    "jinaai/jina-embeddings-v2-base-zh": {
        "label": "Jina v2 中文（精度更高，约 655MB）",
        "dim": 768,
    },
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2": {
        "label": "MiniLM 多语言（约 225MB）",
        "dim": 384,
    },
    "sentence-transformers/all-MiniLM-L6-v2": {
        "label": "MiniLM 英文轻量（约 92MB）",
        "dim": 384,
    },
}
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"


def ensure_dirs() -> None:
    """创建所有运行时目录（幂等）。"""
    for path in (DATA_DIR, UPLOAD_DIR, CHROMA_DIR, LOG_DIR, CACHE_DIR):
        path.mkdir(parents=True, exist_ok=True)


def migrate_legacy_data() -> str | None:
    """把旧版项目内 data/ 的数据搬到新的用户级目录（仅执行一次）。

    只在「新目录里还没有数据库」且「旧目录里有数据库」时触发，
    复制而不移动，旧数据保留作为保险。

    返回迁移说明文本；未发生迁移时返回 None。
    """
    import shutil

    # Historical data import requires separate approval for every trial batch.
    if '-phase4.29-rc7' in APP_VERSION or '-phase5.0' in APP_VERSION or '-phase5.1' in APP_VERSION:return None
    if DATA_DIR == LEGACY_DATA_DIR:
        return None
    if DB_PATH.exists():
        return None

    legacy_db = LEGACY_DATA_DIR / "luojia.db"
    if not legacy_db.exists():
        return None

    ensure_dirs()
    copied = 0
    for name in ("luojia.db", "luojia.db-wal", "luojia.db-shm"):
        src = LEGACY_DATA_DIR / name
        if src.exists():
            shutil.copy2(src, DATA_DIR / name)
            copied += 1
    for sub in ("uploads", "chroma", "cache"):
        src = LEGACY_DATA_DIR / sub
        if src.is_dir() and not any((DATA_DIR / sub).glob("*")):
            shutil.copytree(src, DATA_DIR / sub, dirs_exist_ok=True)

    return f"已从旧数据目录 {LEGACY_DATA_DIR} 迁移 {copied} 个数据库文件到 {DATA_DIR}"
