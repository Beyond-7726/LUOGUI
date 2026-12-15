"""StudyAgent 对外装配门面（Phase 4.3.2-D，任务书 §4 依赖倒置的另一半）。

runner 只认注入的 ``ModelCall`` 协议，不 import openai / llm 层；
本模块在 **agent 包外** 把真实世界接上：

1. :func:`build_model_call` —— 把 :func:`luojia.llm.client.chat` 包装成
   ``ModelCall``：``ChatResult → ModelTurn``（含协议往返快照 assistant_message
   与 usage 未知语义）；openai/httpx 异常经 ``describe_exception`` 分类后
   映射成 :class:`~luojia.agent.runner.ModelCallError`。**分类知识全部留在
   包外**，runner 只认 kind（auth 终止 / rate_limit 退避重试一次 / 其余终止）。
2. :func:`run_agent_task` —— 建任务专属 ToolContext、解析当前对话模型、
   调 :func:`~luojia.agent.runner.run_task`、按需把结果落到
   ``messages``（复用既有 ``add_answer`` + ``trace_json={"agent": ...}``
   寄生通道，零 DDL，任务书 §10）。

为什么门面在包外：agent 包的 AST 尺子禁 import ``luojia.db`` /
``luojia.model_configs`` / ``luojia.security`` / ``luojia.llm``（Agent 拿不到
密钥与库），而装配必然要碰这些 —— 所以装配放包外，包内保持可静态证明的干净。

落库口径（与既有 RAG 完全同构，UI 不需要第二套渲染）：
* ``status=ok/refused/no_result`` → 拼 :class:`luojia.rag.RagAnswer` 走
  ``add_answer``，状态由 found/refused 两个旗标推导，映射见 :func:`to_rag_answer`；
* ``status=failed``（含取消）→ ``add_answer(None, error=...)``，正文留空、
  不伪造答案。AgentRun.citations 里保留的已登记条目**不进库**：
  引用快照含原文片段，而 §10 规定 trace 不存原文；完整条目在返回值里，
  界面如需展示属 4.3.3 的渲染需求，再议落库形态。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    # 只为类型注解服务：`from __future__ import annotations` 之下注解不在运行时
    # 求值，rag（→ retrieval → chromadb）与 model_configs（→ security→keyring）
    # 都不会被门面 import 拖进来，真正的用到再 import（见两处函数体内 import）。
    from luojia.rag import RagAnswer
    from luojia.retrieval import CourseScope

from luojia.agent.registry import ToolContext
from luojia.agent.runner import (
    DEFAULT_SYSTEM_PROMPT,
    STATUS_FAILED,
    STATUS_NO_RESULT,
    STATUS_OK,
    STATUS_REFUSED,
    AgentRun,
    ModelCall,
    ModelCallError,
    ModelTurn,
    run_task,
)
from luojia.agent.tools import REGISTRY as DEFAULT_REGISTRY
from luojia.config import AGENT_DEEP_TOKEN_BUDGET, AGENT_MODEL_TIMEOUT
from luojia.llm.client import ToolCallingNotSupported
from luojia.llm.client import chat as llm_chat
from luojia.llm.errors import LLMError, describe_exception


#: 深度学习任务的预算覆盖（Phase 4.4-B4）。**只覆盖 token 一项**，其余七项沿用
#: ``config`` 默认，并在 ``runner._resolve_budgets`` 里被 :data:`AGENT_LIMITS`
#: 的硬上下限重新钳制（传进来的值不能突破上限）。
#:
#: 为什么做成"显式传参"而不是改默认值：``AGENT_TOKEN_BUDGET`` 是**收口门槛**
#: 而不是硬上限 —— 超线后仍会补发一次最终综合请求，而那次请求的 prompt 已经
#: 包含了全部工具结果。抬到 40000 意味着单任务最坏花费从约 43k 涨到约 58k
#: token（4.4-B 实测数据见开发日志 §7）。这个代价必须由发起方按任务性质选择，
#: 不能替所有任务默认接受。
#:
#: 用法：``run_agent_task(..., budgets=DEEP_STUDY_BUDGETS)``。
DEEP_STUDY_BUDGETS: dict[str, Any] = {
    "AGENT_TOKEN_BUDGET": AGENT_DEEP_TOKEN_BUDGET,
}


class AgentTaskError(RuntimeError):
    """门面层的任务前置条件不满足（语义对齐 :class:`luojia.rag.RagError`）。

    只在「根本不该开始跑」时抛：任务为空、模型未配置。跑起来之后的
    一切失败都收敛进 :class:`~luojia.agent.runner.AgentRun`，不抛。
    """


#: 门面独有的终止原因：授权范围整体失效，任务**没有开跑**（不进 runner，
#: 省一轮必败的工具错误；口径对齐 rag 的 scope_invalid「不检索也不生成」）。
FINISH_SCOPE_INVALID = "scope_invalid"


# ---------------------------------------------------------------- 错误分类
#: describe_exception 的 raw_type → runner 的 kind（任务书 §8 分类契约）。
_RAW_TYPE_TO_KIND = {
    "authentication": "auth",
    "permission": "auth",
    "rate_limit": "rate_limit",
    "bad_request": "bad_request",
    "not_found": "bad_request",   # 模型名/Base URL 路径写错：重试同样会错
    "config": "bad_request",      # 配置不完整、tool_choice 用法错误等
    "timeout": "timeout",
    "connection": "network",
    "server_error": "server",
}


def classify_llm_error(err: LLMError) -> str:
    """把 :class:`~luojia.llm.errors.LLMError` 归到 ModelCallError 的 kind。

    LLMError **没有 kind 字段**，所以分类必须在这层做。判定顺序：
    先看 ``status_code``（HTTP 状态是供应商给的硬事实），再看
    ``raw_type``（describe_exception 按异常类型分的），都认不出归 unknown。
    """
    code = err.status_code
    if code is not None:
        if code in (401, 403):
            return "auth"
        if code == 429:
            return "rate_limit"
        if 400 <= code < 500:
            return "bad_request"
        if code >= 500:
            return "server"
    return _RAW_TYPE_TO_KIND.get(err.raw_type or "", "unknown")


def _error_message(err: LLMError) -> str:
    """给 ModelCallError 的 message：title + detail（detail 出口已 redact）。"""
    return f"{err.title}｜{err.detail}" if err.detail else err.title


# ---------------------------------------------------------------- ModelCall
def build_model_call(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    temperature: float = 0.3,
    max_tokens: int = 2048,
    provider: str = "custom",
) -> ModelCall:
    """把 :func:`luojia.llm.client.chat` 包成 runner 的 :data:`ModelCall`。

    逐字段搬运的只有三个语义敏感点，其余是透传：

    * ``assistant_message``：协议往返快照（DeepSeek 思考模式的
      reasoning_content 靠它原样回传；不进 UI / 日志 / trace 由 runner 保证）；
    * ``usage``：``None`` 原样传 ``None`` —— **未知不是零**（§7）；
    * 异常：一律收敛成 :class:`ModelCallError`，runner 只按 kind 决定
      终止还是退避重试一次。``ToolCallingNotSupported``（非 openai 协议
      请求工具）显式转 ``bad_request``，不走 describe_exception 的
      ValueError→「配置不完整」措辞。
    """

    def call_model(
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> ModelTurn:
        try:
            result = llm_chat(
                protocol=protocol,
                base_url=base_url,
                api_key=api_key,
                model=model,
                messages=list(messages),
                temperature=temperature,
                max_tokens=max_tokens,
                # runner 每轮按剩余时限压缩 timeout；没给或非法值回落到预算值
                timeout=timeout if timeout and timeout > 0 else AGENT_MODEL_TIMEOUT,
                provider=provider,
                tools=tools,
                tool_choice=tool_choice,
            )
        except ToolCallingNotSupported as exc:
            raise ModelCallError("bad_request", str(exc)) from exc
        except ModelCallError:  # 理论上到不了（内层只抛自己造的），防御性透传
            raise
        except Exception as exc:  # noqa: BLE001 - openai/httpx/网关异常千奇百怪
            err = describe_exception(exc, base_url=base_url, model=model)
            raise ModelCallError(classify_llm_error(err), _error_message(err)) from exc
        return ModelTurn(
            content=result.content or "",
            tool_calls=list(result.tool_calls),
            finish_reason=result.finish_reason or "",
            assistant_message=result.assistant_message,
            usage=result.usage,  # None 保持 None：服务没给 usage 就是未知
            model=result.model or model,
        )

    return call_model


def resolve_model_call(db: Any = None) -> ModelCall:
    """按当前激活的对话模型配置构造 ModelCall。

    ``model_configs`` 惰性 import（对齐 ``rag._resolve_llm`` 的写法）：
    它会拉起 security→keyring，不该因为「想 import 本模块看看」就被拖进来。
    """
    from luojia.model_configs import LLMConfigRepository

    config = LLMConfigRepository(db).get_active()
    if config is None:
        raise AgentTaskError(
            "尚未配置对话模型，请先到「模型管理 → 对话模型」添加并设为当前模型"
        )
    return build_model_call(
        protocol=config.protocol,
        base_url=config.base_url,
        api_key=config.api_key() or "",
        model=config.model_id,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        provider=config.provider_key or "custom",
    )


# ---------------------------------------------------------------- 结果落库
@dataclass(slots=True)
class AgentTaskResult:
    """门面返回值：runner 的结构化结果 + 落库后的消息 id（未落库为 None）。"""

    run: AgentRun
    message_id: int | None = None


def to_rag_answer(task_text: str, run: AgentRun) -> RagAnswer:
    """``AgentRun → RagAnswer``：复用既有落库与界面渲染，零第二套语义。

    ``append_answer`` 的状态是由 found/refused 两个旗标**推导**的，映射表：

    ==============  ======  ========  ==========================
    run.status      found   refused   说明
    ==============  ======  ========  ==========================
    ok              True    False     正常回答（含「未标注来源」警告）
    refused         True    True      模型判定资料不足（引用已清空）
    no_result       False   False     最终请求没返回正文（含空正文收口）
    ==============  ======  ========  ==========================

    failed **不进本函数**（调用方走 ``add_answer(None, error=...)``）。
    token 统计取 trace 汇总的已知部分；usage 未知轮次（unknown_turns）由
    ``trace.agent.usage`` 如实承载 —— RagAnswer 的旧字段没有「未知」形态，
    这里填 0 只是保持旧落库形状，不是「统计到 0」的断言。
    """
    from luojia.rag import Citation, RagAnswer

    return RagAnswer(
        question=task_text,
        answer=run.answer,
        citations=[Citation.from_dict(c) for c in run.citations if isinstance(c, dict)],
        found=run.status != STATUS_NO_RESULT,
        refused=run.status == STATUS_REFUSED,
        model=run.model,
        latency_ms=run.latency_ms,
        prompt_tokens=int(run.usage.get("prompt_tokens") or 0),
        completion_tokens=int(run.usage.get("completion_tokens") or 0),
        warnings=list(run.warnings),
        no_result_message=(
            run.answer
            or "本次任务未能生成可用回答（模型未返回正文）。可展开「详情」查看执行记录。"
        )
        if run.status == STATUS_NO_RESULT
        else "",
    )


def persist_agent_run(
    run: AgentRun,
    *,
    task_text: str,
    session_id: int,
    db: Any = None,
    store: Any = None,
) -> int:
    """把一次 Agent 任务落到 ``messages``，返回消息 id。

    ``trace_json={"agent": run.trace}`` 走 4.3.2-D 给 ``add_answer`` 新加的
    合并参数（零 DDL）；failed（含取消）走 ``answer=None`` 语义：正文空、
    状态 failed、错误进 ``error`` 列，**不伪造答案**。
    """
    from luojia.chat_store import ChatStore

    store = store or ChatStore(db)
    if run.status == STATUS_FAILED:
        return store.add_answer(
            session_id,
            None,
            error=run.error or "Agent 任务失败",
            trace_json={"agent": run.trace},
        )
    return store.add_answer(
        session_id,
        to_rag_answer(task_text, run),
        trace_json={"agent": run.trace},
    )


# ---------------------------------------------------------------- 任务入口
def run_agent_task(
    task_text: str,
    *,
    scope: "CourseScope | None",
    db: Any = None,
    session_id: int | None = None,
    store: Any = None,
    history: list[dict[str, Any]] | None = None,
    budgets: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
    backoff_seconds: float = 2.0,
    system_prompt: str | None = None,
    registry: Any = None,
    call_model: ModelCall | None = None,
    now: Callable[[], float] = time.monotonic,
) -> AgentTaskResult:
    """跑一个 Agent 任务并按需落库。除前置条件外**不抛业务异常**。

    * ``scope``：会话的三态授权范围（与 RAG 同一个 CourseScope）。
      ``None`` 或 INVALID 一律**不开跑**——INVALID 回落到全库正是 4.2.1
      修掉的静默扩大范围问题，这里连「工具逐次报 scope_invalid」的机会
      都不给（每调一次工具就烧一次 token 去撞同一堵墙，没有意义）；
    * ``session_id``：给了就落库（``add_answer`` 复用既有状态推导与
      meta 结构），没给只返回结果（测试 / 后台预演路径）；
    * ``call_model`` / ``registry``：注入点，测试传脚本 Fake 与临时
      注册表，零 token、零真实库；
    * 其余参数语义见 :func:`luojia.agent.runner.run_task`。
    """
    task_text = (task_text or "").strip()
    if not task_text:
        raise AgentTaskError("任务内容不能为空")

    if scope is None or scope.is_invalid or getattr(scope,'document_ids',None) is not None:
        detail = '文档级范围尚不允许课程级Agent工具，未调用模型。' if getattr(scope,'document_ids',None) is not None else (scope.message if scope is not None else "未提供课程授权范围")
        run = AgentRun(
            status=STATUS_FAILED,
            error=detail,
            finish=FINISH_SCOPE_INVALID,
            trace={
                "version": 1,
                "finish": FINISH_SCOPE_INVALID,
                "steps": [],
                "scope": scope.to_dict() if scope is not None else None,
            },
        )
        message_id = None
        if session_id is not None:
            message_id = persist_agent_run(
                run, task_text=task_text, session_id=session_id, db=db, store=store
            )
        return AgentTaskResult(run=run, message_id=message_id)

    if call_model is None:
        call_model = resolve_model_call(db)

    # 一个任务一个 ToolContext：refs 跨任务隔离没有任何全局缓存兜底，
    # 这是 runner docstring 里写死的纪律，装配层必须遵守。
    context = ToolContext(scope=scope)
    from luojia.ai_usage import UsageLedger
    from luojia.db import get_db
    with UsageLedger(db or get_db()).scope('research',task_id=str(session_id) if session_id else None) as usage_context:
        run = run_task(
            task_text,
            context=context,
            registry=registry if registry is not None else DEFAULT_REGISTRY,
            call_model=call_model,
            budgets=budgets,
            cancel=cancel,
            backoff_seconds=backoff_seconds,
            system_prompt=system_prompt if system_prompt is not None else DEFAULT_SYSTEM_PROMPT,
            history=history,
            now=now,
            enforce_token_budget=False,
        )
    run.trace['usage_call_ids']=list(usage_context['ids'])
    message_id = None
    if session_id is not None:
        message_id = persist_agent_run(
            run, task_text=task_text, session_id=session_id, db=db, store=store
        )
    return AgentTaskResult(run=run, message_id=message_id)


__all__ = [
    "AgentTaskError",
    "AgentTaskResult",
    "DEEP_STUDY_BUDGETS",
    "FINISH_SCOPE_INVALID",
    "STATUS_FAILED",
    "STATUS_NO_RESULT",
    "STATUS_OK",
    "STATUS_REFUSED",
    "build_model_call",
    "classify_llm_error",
    "persist_agent_run",
    "resolve_model_call",
    "run_agent_task",
    "to_rag_answer",
]
