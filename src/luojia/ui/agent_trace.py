"""Agent 执行时间线：把 ``trace_json.agent`` 变成界面上可展开的一段过程。

为什么单独一个模块（Phase 4.3.3-B / B1）
--------------------------------------
时间线是**纯展示**：输入是已经落库的 trace，输出是几行文本 + 一段 HTML。
从 ``pages/chat.py`` 拆出来有两个硬理由：

1. **可测**。:func:`build_view` 不碰 Streamlit、不碰数据库、不调模型，
   所有降级规则（空 trace / 非法结构 / 缺字段 / 超长摘要 / 敏感字段）
   都能用普通 pytest 逐条钉死；:func:`render_timeline` 只负责画。
2. **不越权**。runner 的 ``run_task`` 是同步阻塞函数，没有事件回调
   （Phase 4.3.3-A 审查报告 §6 源码确认），所以本模块只读**任务结束后**
   的 trace，绝不编造「正在调用 search_knowledge」这类进程内的假状态。

安全边界
--------
* **白名单读取**：只取 ``steps / tools / ok / ms / brief / ...`` 这些已知键。
  ``reasoning_content``、``assistant_message`` 这类字段哪怕被写进 trace，
  界面上也不会出现 —— 不是靠过滤，是靠根本不读。
* **参数脱敏**：``tools[].args`` 逐值过 :func:`luojia.redact.redact`，
  键名命中密钥类模式的整条丢弃。与日志、落库共用同一份规则（4.3.0 §9.5）。
* **不补原文**：trace 本身不含原文（runner 的 ``_brief_result`` 只留计数），
  这里也不去数据库补 —— 原文的唯一入口是引用卡片的「打开原文」。

调用方
------
``pages/chat.py`` 的 ``_render_assistant`` 直接把 ``payload["agent_trace"]``
丢进 :func:`render_timeline`；返回 ``False`` 表示没东西可画（空/非法），
调用方什么都不做即可。
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Mapping

import streamlit as st

from luojia.redact import redact

#: 四个只读工具的中文名（业务语义不让用户猜）。
TOOL_LABELS: dict[str, str] = {
    "list_courses": "列出课程",
    "search_history": "检索历史对话",
    "search_knowledge": "检索知识库",
    "get_source_details": "查看原文详情",
}

#: runner 的 finish 原因 → 一句人话。键与 ``agent/runner.py:56-66`` 一致。
FINISH_LABELS: dict[str, str] = {
    "answer": "模型主动作答",
    "final": "综合作答",
    "refused": "资料不足，已拒答",
    "model_empty": "模型未返回正文",
    "cancelled": "已取消",
    "model_error": "模型调用失败",
    "deadline": "总时限耗尽",
    "step_budget": "轮数预算耗尽",
    "tool_call_budget": "工具调用预算耗尽",
    "token_budget": "Token 预算耗尽",
    "tool_error_storm": "工具连续失败，提前收口",
    "protocol_error": "工具调用协议异常",
    "scope_invalid": "授权范围失效，未执行",
}

#: 工具被跳过（不是失败）的原因。
SKIP_LABELS: dict[str, str] = {
    "no_name": "缺少函数名",
    "step": "超出单轮上限",
    "budget": "工具调用预算已用尽",
}

#: 摘要 / 参数 / 错误码的最大展示宽度。超了就截断并显式加省略号。
MAX_BRIEF_CHARS = 120
MAX_ARG_CHARS = 60
MAX_ERROR_CHARS = 160
MAX_WARNINGS = 3
MAX_ARGS_SHOWN = 4

#: 键名里出现这些片段就整条不展示（归一化后匹配，与 redact 的值级规则互补）。
_SENSITIVE_KEY_MARKERS = (
    "apikey",
    "authorization",
    "accesstoken",
    "token",
    "secret",
    "password",
    "passwd",
    "cookie",
    "credential",
    "reasoningcontent",
    "privatekey",
)


# ---------------------------------------------------------------- 小工具
def _esc(text: object) -> str:
    return html.escape(str(text or ""), quote=True)


def _clip(text: object, limit: int) -> str:
    """压成单行并截断。``limit`` 个字符里包含省略号本身。"""
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def _as_int(value: object, default: int = 0) -> int:
    """宽松转 int：``None``/垃圾值/负数一律回落到 ``default``。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


def _is_sensitive_key(name: object) -> bool:
    token = "".join(ch for ch in str(name or "").lower() if ch.isalnum())
    return any(marker in token for marker in _SENSITIVE_KEY_MARKERS)


def _format_args(value: object) -> str:
    """``tools[].args`` → 一行「键=值」。

    值先过 :func:`luojia.redact.redact`（trace 落库前已脱敏一次，这里是
    展示层的第二道，规则同源）；键名命中密钥模式整条丢。下划线开头的内部
    标记只留 ``_raw`` / ``_shape`` —— 它们说明「模型给的参数没解析出来」，
    是有用信息；``_extra_keys`` 只是键名清单，展示出来纯噪声。
    """
    if not isinstance(value, Mapping):
        return ""
    bits: list[str] = []
    for key, raw in value.items():
        name = str(key or "")
        if name.startswith("_") and name not in ("_raw", "_shape"):
            continue
        if _is_sensitive_key(name):
            continue
        bits.append(f"{name}={_clip(redact(raw), MAX_ARG_CHARS)}")
        if len(bits) >= MAX_ARGS_SHOWN:
            break
    return " · ".join(bits)


# ---------------------------------------------------------------- 数据结构
@dataclass(frozen=True, slots=True)
class ToolRow:
    """一次工具调用在时间线上的那一行。"""

    order: int                  # 全局执行顺序（1 基，跨轮连续）
    step: int                   # 属于第几轮
    name: str
    label: str                  # 中文名；不认识就空着，只显示原始 name
    status: str                 # ok / failed / skipped / unknown
    ms: int
    args_text: str
    brief: str
    error_code: str
    skipped: str

    @property
    def state_text(self) -> str:
        if self.status == "failed":
            return f"失败（{self.error_code}）" if self.error_code else "失败"
        if self.status == "skipped":
            reason = SKIP_LABELS.get(self.skipped, self.skipped or "未执行")
            return f"未执行 · {reason}"
        if self.status == "unknown":
            # trace 里没有 ok 字段：如实说「已执行」，不替它宣布成功
            return "已执行"
        return "成功"

    def to_html(self) -> str:
        bits = [
            f'<span class="od">{self.order}</span>',
            f'<span class="nm">{_esc(self.name or "未命名调用")}</span>',
        ]
        if self.label and self.label != self.name:
            bits.append(f'<span class="lb">{_esc(self.label)}</span>')
        bits.append(f'<span class="st">{_esc(self.state_text)}</span>')
        if self.ms:
            bits.append(f'<span class="ms">{self.ms} ms</span>')
        if self.args_text:
            bits.append(f'<span class="ar">{_esc(self.args_text)}</span>')
        if self.brief:
            bits.append(f'<span class="bf">{_esc(self.brief)}</span>')
        return f'<div class="lj-atool {self.status}">' + "".join(bits) + "</div>"


@dataclass(frozen=True, slots=True)
class StepRow:
    """一轮模型请求。工具调用挂在这一轮下面。"""

    step: int
    final: bool
    model_ms: int
    finish: str
    error: str
    tools: tuple[ToolRow, ...] = ()

    def head_text(self) -> str:
        bits = [f"第 {self.step} 轮"]
        if self.final:
            bits.append("综合作答")
        if self.model_ms:
            bits.append(f"模型 {self.model_ms} ms")
        if self.error:
            bits.append(self.error)
        return " · ".join(bits)


@dataclass(frozen=True, slots=True)
class TraceView:
    """一次 Agent 任务的展示视图。字段全部是「已经洗干净」的值。"""

    steps: tuple[StepRow, ...] = ()
    finish: str = ""
    total_ms: int = 0
    total_tools: int = 0
    tools_ok: int = 0
    tools_failed: int = 0
    tools_skipped: int = 0
    tools_unknown: int = 0
    usage_text: str = ""
    warnings: tuple[str, ...] = ()
    budget_note: str = ""

    @property
    def is_empty(self) -> bool:
        """完全没内容可讲（空 dict / 只有 version）—— 调用方应跳过渲染。"""
        return not self.steps and not self.finish and not self.warnings

    @property
    def finish_label(self) -> str:
        return FINISH_LABELS.get(self.finish, self.finish)

    @property
    def summary(self) -> str:
        parts: list[str] = []
        if self.steps:
            parts.append(f"{len(self.steps)} 轮")
        if self.total_tools:
            detail: list[str] = []
            if self.tools_ok:
                detail.append(f"{self.tools_ok} 成功")
            if self.tools_failed:
                detail.append(f"{self.tools_failed} 失败")
            if self.tools_skipped:
                detail.append(f"{self.tools_skipped} 未执行")
            if self.tools_unknown:
                detail.append(f"{self.tools_unknown} 已执行")
            tail = f"（{'、'.join(detail)}）" if detail else ""
            parts.append(f"{self.total_tools} 次工具调用{tail}")
        if self.total_ms:
            parts.append(f"{self.total_ms / 1000:.1f} 秒")
        if self.finish_label:
            parts.append(self.finish_label)
        return " · ".join(parts) or "无执行记录"

    def to_html(self) -> str:
        rows: list[str] = ['<div class="lj-atrace">']
        for step in self.steps:
            rows.append(f'<div class="lj-astep">{_esc(step.head_text())}</div>')
            for tool in step.tools:
                rows.append(tool.to_html())
        rows.append("</div>")
        return "".join(rows)


# ---------------------------------------------------------------- 解析
def _build_tool(raw: Mapping, *, step: int, order: int) -> ToolRow | None:
    """单条工具记录 → ToolRow；认不出的整体丢弃（宁可少画，不画假）。"""
    name = str(raw.get("name") or "").strip()
    skipped = str(raw.get("skipped") or "").strip()
    if not name and not skipped:
        return None  # 既没名字也没跳过原因：垃圾记录
    if skipped:
        status = "skipped"
    elif "ok" not in raw:
        status = "unknown"
    elif raw.get("ok") is False:
        status = "failed"
    else:
        status = "ok"
    return ToolRow(
        order=order,
        step=step,
        name=name,
        label=TOOL_LABELS.get(name, ""),
        status=status,
        ms=_as_int(raw.get("ms")),
        args_text=_format_args(raw.get("args")),
        brief=_clip(redact(raw.get("brief")), MAX_BRIEF_CHARS),
        error_code=_clip(redact(raw.get("error_code")), 60) if raw.get("error_code") else "",
        skipped=skipped,
    )


def _build_step(raw: Mapping, *, index: int, order: int) -> StepRow:
    step_no = _as_int(raw.get("step"), index) or index
    tools_raw = raw.get("tools")
    tools: list[ToolRow] = []
    if isinstance(tools_raw, (list, tuple)):
        for item in tools_raw:
            if not isinstance(item, Mapping):
                continue
            order += 1
            row = _build_tool(item, step=step_no, order=order)
            if row is not None:
                tools.append(row)
    error = _clip(redact(raw.get("model_error")), MAX_ERROR_CHARS) if raw.get("model_error") else ""
    return StepRow(
        step=step_no,
        final=bool(raw.get("final")),
        model_ms=_as_int(raw.get("model_ms")),
        finish=str(raw.get("finish") or ""),
        error=error,
        tools=tuple(tools),
    )


def _usage_text(raw: object) -> str:
    if not isinstance(raw, Mapping):
        return ""
    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    total = _as_int(raw.get("total_tokens"), prompt + completion)
    unknown = _as_int(raw.get("unknown_turns"))
    text = f"prompt {prompt} + completion {completion} = {total} tokens"
    if unknown:
        text += f"（{unknown} 轮 usage 未知，未按 0 计）"
    return text


def _budget_note(raw: object, events: object) -> str:
    """预算上限 + 收口事件，一句话说清「为什么停在这里」。"""
    bits: list[str] = []
    if isinstance(raw, Mapping):
        steps = raw.get("AGENT_MAX_STEPS")
        calls = raw.get("AGENT_MAX_TOOL_CALLS")
        if steps and calls:
            bits.append(f"上限 {steps} 轮 / {calls} 次调用")
    if isinstance(events, (list, tuple)):
        names = []
        for item in events:
            if isinstance(item, Mapping) and item.get("event"):
                names.append(f"{item.get('event')}（{item.get('trigger') or '—'}）")
        if names:
            bits.append("收口记录 " + "、".join(names[:MAX_WARNINGS]))
    return " · ".join(bits)


def build_view(trace: object) -> TraceView | None:
    """``trace_json.agent`` → :class:`TraceView`；没东西可展示返回 ``None``。

    降级规则（对应任务书 B1 的测试清单）：

    * 不是 dict → ``None``（``from_row`` 已经把坏 JSON 回落成 ``{}``，
      这里再挡一层非 dict 的写入）；
    * ``steps`` 不是 list → 当空；
    * step / tool 不是 dict → 跳过那一条，不影响其余；
    * 缺 ``step`` 序号 → 用位置序号兜底；缺 ``model_ms`` → 0；
    * 全空（连 finish 都没有）→ ``None``。

    **任何输入都不抛异常**：时间线是锦上添花，不能因为它坏掉而让整条消息渲染失败。
    """
    if not isinstance(trace, Mapping):
        return None

    steps_raw = trace.get("steps")
    steps: list[StepRow] = []
    order = 0
    if isinstance(steps_raw, (list, tuple)):
        for index, item in enumerate(steps_raw, start=1):
            if not isinstance(item, Mapping):
                continue
            row = _build_step(item, index=index, order=order)
            order += len(row.tools)
            steps.append(row)

    warnings_raw = trace.get("warnings")
    warnings: tuple[str, ...] = ()
    if isinstance(warnings_raw, (list, tuple)):
        warnings = tuple(
            _clip(redact(w), MAX_BRIEF_CHARS) for w in warnings_raw[:MAX_WARNINGS]
        )

    view = TraceView(
        steps=tuple(steps),
        finish=str(trace.get("finish") or ""),
        total_ms=sum(s.model_ms + sum(t.ms for t in s.tools) for s in steps),
        total_tools=sum(len(s.tools) for s in steps),
        tools_ok=sum(1 for s in steps for t in s.tools if t.status == "ok"),
        tools_failed=sum(1 for s in steps for t in s.tools if t.status == "failed"),
        tools_skipped=sum(1 for s in steps for t in s.tools if t.status == "skipped"),
        tools_unknown=sum(1 for s in steps for t in s.tools if t.status == "unknown"),
        usage_text=_usage_text(trace.get("usage")),
        warnings=warnings,
        budget_note=_budget_note(trace.get("budget"), trace.get("budget_events")),
    )
    return None if view.is_empty else view


# ---------------------------------------------------------------- 渲染
def render_timeline(trace: object, *, expanded: bool = False) -> bool:
    """把 trace 画成可折叠的时间线。返回 ``False`` 表示没画（空/非法）。"""
    view = build_view(trace)
    if view is None:
        return False

    with st.expander(f"Agent 执行过程 · {view.summary}", expanded=expanded):
        st.markdown(view.to_html(), unsafe_allow_html=True)
        for warning in view.warnings:
            st.caption(f"· {warning}")
        footer = " · ".join(part for part in (view.usage_text, view.budget_note) if part)
        if footer:
            st.caption(footer)
    return True


__all__ = [
    "FINISH_LABELS",
    "MAX_BRIEF_CHARS",
    "SKIP_LABELS",
    "TOOL_LABELS",
    "StepRow",
    "ToolRow",
    "TraceView",
    "build_view",
    "render_timeline",
]
