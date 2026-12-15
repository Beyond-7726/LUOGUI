"""模型供应商注册表：把「不同网站、不同模型」统一描述。

核心思想
--------
不同厂商的接口协议并不相同，主要分三类：

1. openai    —— OpenAI 兼容协议。绝大多数国内平台都提供这层
                （DeepSeek、通义千问、Kimi、智谱、豆包、硅基流动、Ollama、vLLM…）。
                请求走 /chat/completions，鉴权用 Authorization: Bearer。

2. anthropic —— Anthropic Messages 协议（Claude 官方）。
                请求走 /v1/messages，鉴权用 x-api-key + anthropic-version。

3. gemini    —— Google Gemini 协议。
                请求走 /v1beta/models/{model}:generateContent，鉴权用 ?key=。

用户新增配置时先从「供应商」里选一个，系统自动带出正确的协议、地址、
常用模型列表；也可以选「自定义」自己填，并由用户显式指定协议类型。

这样做的意义：用户不需要知道什么「OpenAI 兼容」。他只知道
「我要用 DeepSeek」「我要用通义千问」，选完就能用。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ------------------------------------------------------------------ 协议常量
PROTOCOL_OPENAI = "openai"
PROTOCOL_ANTHROPIC = "anthropic"
PROTOCOL_GEMINI = "gemini"

PROTOCOL_LABELS = {
    PROTOCOL_OPENAI: "OpenAI 兼容协议",
    PROTOCOL_ANTHROPIC: "Anthropic Messages 协议",
    PROTOCOL_GEMINI: "Google Gemini 协议",
}

PROTOCOL_HINTS = {
    PROTOCOL_OPENAI: "请求 /chat/completions，Header 携带 Authorization: Bearer <key>",
    PROTOCOL_ANTHROPIC: "请求 /v1/messages，Header 携带 x-api-key 与 anthropic-version",
    PROTOCOL_GEMINI: "请求 /v1beta/models/<model>:generateContent，密钥放在 URL 参数 key",
}


@dataclass(slots=True)
class Provider:
    """一个模型供应商的描述。"""

    key: str
    label: str
    protocol: str
    base_url: str
    models: list[str] = field(default_factory=list)
    default_model: str = ""
    key_url: str = ""                       # 申请 API Key 的页面
    note: str = ""
    supports_embedding: bool = False
    embedding_models: list[str] = field(default_factory=list)
    # 该厂商的 Base URL 是否必须由用户填写
    requires_base_url: bool = False
    # 是否本地运行（不需要联网、Key 可留空）
    is_local: bool = False
    # 该供应商的接口是否接受 `thinking` 开关。**按供应商声明，不按模型名判断**：
    # 自定义 / 其他兼容接口默认不带这个字段，免得被当成未知参数拒掉。
    supports_thinking_toggle: bool = False

    def resolved_default_model(self) -> str:
        if self.default_model:
            return self.default_model
        return self.models[0] if self.models else ""


# ------------------------------------------------------------------ 注册表
PROVIDERS: dict[str, Provider] = {
    "deepseek": Provider(
        key="deepseek",
        label="DeepSeek 深度求索",
        protocol=PROTOCOL_OPENAI,
        base_url="https://api.deepseek.com/v1",
        models=["deepseek-chat", "deepseek-reasoner"],
        default_model="deepseek-chat",
        key_url="https://platform.deepseek.com/api_keys",
        note="性价比高，中文能力强，适合日常问答与推理。",
        supports_thinking_toggle=True,
    ),
    "qwen": Provider(
        key="qwen",
        label="通义千问（阿里云百炼）",
        protocol=PROTOCOL_OPENAI,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        models=[
            "qwen-max",
            "qwen-plus",
            "qwen-turbo",
            "qwen-long",
            "qwen2.5-72b-instruct",
        ],
        default_model="qwen-plus",
        key_url="https://bailian.console.aliyun.com/?apiKey=1",
        note="阿里云百炼平台的兼容模式，需在控制台开通并创建 API Key。",
        supports_embedding=True,
        embedding_models=["text-embedding-v3", "text-embedding-v2"],
    ),
    "moonshot": Provider(
        key="moonshot",
        label="Kimi（Moonshot 月之暗面）",
        protocol=PROTOCOL_OPENAI,
        base_url="https://api.moonshot.cn/v1",
        models=["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k", "kimi-k2-0905-preview"],
        default_model="moonshot-v1-8k",
        key_url="https://platform.moonshot.cn/console/api-keys",
        note="长文本处理能力强，适合整章资料阅读。",
    ),
    "zhipu": Provider(
        key="zhipu",
        label="智谱 GLM",
        protocol=PROTOCOL_OPENAI,
        base_url="https://open.bigmodel.cn/api/paas/v4",
        models=["glm-4-plus", "glm-4-flash", "glm-4-air", "glm-4-long", "glm-z1-flash"],
        default_model="glm-4-flash",
        key_url="https://open.bigmodel.cn/usercenter/apikeys",
        note="注意路径是 /api/paas/v4，不是常见的 /v1。",
        supports_embedding=True,
        embedding_models=["embedding-3", "embedding-2"],
    ),
    "doubao": Provider(
        key="doubao",
        label="豆包（火山方舟）",
        protocol=PROTOCOL_OPENAI,
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        models=[],   # 方舟使用「推理接入点 ID」，需用户自行填写
        default_model="",
        key_url="https://console.volcengine.com/ark",
        note="Model ID 需填方舟控制台创建的「推理接入点 ID」（形如 ep-2024xxxx）。",
        supports_embedding=True,
        embedding_models=[],
    ),
    "siliconflow": Provider(
        key="siliconflow",
        label="硅基流动 SiliconFlow",
        protocol=PROTOCOL_OPENAI,
        base_url="https://api.siliconflow.cn/v1",
        models=[
            "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-72B-Instruct",
            "Qwen/Qwen2.5-7B-Instruct",
            "THUDM/glm-4-9b-chat",
        ],
        default_model="Qwen/Qwen2.5-7B-Instruct",
        key_url="https://cloud.siliconflow.cn/account/ak",
        note="聚合多家开源模型，一个 Key 可用多种模型。",
        supports_embedding=True,
        embedding_models=["BAAI/bge-m3", "BAAI/bge-large-zh-v1.5"],
    ),
    "openai": Provider(
        key="openai",
        label="OpenAI",
        protocol=PROTOCOL_OPENAI,
        base_url="https://api.openai.com/v1",
        models=["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "o3-mini"],
        default_model="gpt-4o-mini",
        key_url="https://platform.openai.com/api-keys",
        note="国内需自备网络代理。",
        supports_embedding=True,
        embedding_models=["text-embedding-3-small", "text-embedding-3-large"],
    ),
    "anthropic": Provider(
        key="anthropic",
        label="Anthropic Claude",
        protocol=PROTOCOL_ANTHROPIC,
        base_url="https://api.anthropic.com",
        models=[
            "claude-sonnet-4-5-20250929",
            "claude-haiku-4-5-20251001",
            "claude-opus-4-1-20250805",
        ],
        default_model="claude-sonnet-4-5-20250929",
        key_url="https://console.anthropic.com/settings/keys",
        note="使用 Anthropic 原生协议，非 OpenAI 兼容，本应用已内置适配。",
    ),
    "gemini": Provider(
        key="gemini",
        label="Google Gemini",
        protocol=PROTOCOL_GEMINI,
        base_url="https://generativelanguage.googleapis.com",
        models=["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
        default_model="gemini-2.5-flash",
        key_url="https://aistudio.google.com/app/apikey",
        note="使用 Gemini 原生协议，本应用已内置适配。国内需自备网络代理。",
        supports_embedding=True,
        embedding_models=["text-embedding-004"],
    ),
    "ollama": Provider(
        key="ollama",
        label="Ollama（本地运行）",
        protocol=PROTOCOL_OPENAI,
        base_url="http://127.0.0.1:11434/v1",
        models=["qwen2.5:7b", "qwen2.5:14b", "llama3.1:8b", "deepseek-r1:7b"],
        default_model="qwen2.5:7b",
        key_url="https://ollama.com/download",
        note="完全本地、免费、无需联网。需先安装 Ollama 并 ollama pull 模型。API Key 可随意填。",
        is_local=True,
        supports_embedding=True,
        embedding_models=["nomic-embed-text", "bge-m3"],
    ),
    "custom": Provider(
        key="custom",
        label="自定义（其他任意平台）",
        protocol=PROTOCOL_OPENAI,
        base_url="",
        models=[],
        default_model="",
        note="填写平台文档给出的 Base URL 与模型名，并选择它使用的协议类型。",
        requires_base_url=True,
        supports_embedding=True,
    ),
}

# 界面上展示顺序（常用的排前面）
PROVIDER_ORDER = [
    "deepseek",
    "qwen",
    "moonshot",
    "zhipu",
    "siliconflow",
    "doubao",
    "openai",
    "anthropic",
    "gemini",
    "ollama",
    "custom",
]


def get_provider(key: str) -> Provider:
    return PROVIDERS.get(key) or PROVIDERS["custom"]


def provider_choices() -> list[tuple[str, str]]:
    """返回 [(key, 显示名)]，供下拉框使用。"""
    return [(k, PROVIDERS[k].label) for k in PROVIDER_ORDER if k in PROVIDERS]


def label_of(key: str) -> str:
    return get_provider(key).label


def protocol_of(key: str) -> str:
    return get_provider(key).protocol


def infer_provider(base_url: str, model_id: str = "") -> str:
    """根据 Base URL 反推供应商，用于给老配置补上 provider 字段。"""
    url = (base_url or "").lower()
    for key, provider in PROVIDERS.items():
        if key == "custom" or not provider.base_url:
            continue
        host = provider.base_url.lower().split("://")[-1].split("/")[0]
        if host and host in url:
            return key
    return "custom"
