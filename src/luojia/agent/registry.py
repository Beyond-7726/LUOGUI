"""Tool Registry —— 工具注册、Schema 管理、参数校验、调用分发、统一错误格式。

Agent 只能碰到这里注册过的东西，别的一样都碰不到。

三条贯穿全模块的设计取向
----------------------
1. **注册期错误抛异常，调用期错误返回结构化结果。**
   重复注册、Schema 不合规是程序员写错的代码，必须在开发时就炸出来，
   绝不能变成一条"运行很久之后才发现工具一直是空的"的隐疾；
   而"参数是模型生成的"这件事永远不该让整条任务链崩掉 ——
   模型要的是一条读得懂、能改正的错误，不是一个 traceback。

2. **未实现的业务逻辑不可能伪装成功。** ``handler`` 缺省即"未实现"，
   未实现工具既不会出现在 :meth:`ToolRegistry.openai_schemas`
   （模型连它的名字都看不到，构造不出调用），也不能通过
   :meth:`ToolRegistry.dispatch` 真的执行（只会拿到 ``not_implemented``）。
   这是 Phase 4.3.2-A「只注册不实现」能做到零风险的原因。

3. **检索可靠性与授权范围不进 Schema。**
   ``min_score``（相关度阈值）、灰区锚定、``CourseScope`` 都是**运行期上下文**
   （见 :mod:`luojia.agent.scope`）。模型连参数名都不知道，
   比"允许传、传了再校验"硬一个量级 —— 这是方案 §9.2/§9.3 的结构化保证。

错误码约定（对模型可见，写进提示词时要能自解释）
--------------------------------------------
===========================  ==================================================
``unknown_tool``             工具不存在（含模型凭空编造、大小写不一致）
``tool_disabled``            已注册但当前不可用（运营/UI 开关关掉）
``not_implemented``          已注册但业务实现未完成
``json_invalid`` /
``not_object`` /
``type_unsupported``         ``arguments`` 本身不是合法 JSON 对象
``missing_parameter``        缺必填参数
``unknown_parameter``        多传了 Schema 里没有的参数（``additionalProperties: false``）
``type_mismatch``            参数类型不对
``value_out_of_range``       数值越界（min/max）
``text_length_invalid``      字符串长度越界
``pattern_mismatch``         字符串格式不符
``list_size_invalid``        数组元素个数越界
``invalid_value``            其他取值非法（enum 等）
``scope_invalid`` /
``scope_not_allowed``        课程范围不可用 / 越出会话授权（见 agent/scope.py）
``autonomy_confirm_required`` 写操作需要用户先确认（Level 见 ToolSpec.autonomy）
``autonomy_forbidden``       该操作禁止由 Agent 触发
``tool_failed``              工具内部异常（已兜底，不冒泡）
===========================  ==================================================
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import re
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from jsonschema import Draft7Validator

from luojia.agent.guard import detect_injection, note_for
from luojia.policy.autonomy import Autonomy, call_fingerprint, decide as decide_autonomy
from luojia.toolargs import parse_tool_arguments
from luojia.redact import redact, redact_obj

if TYPE_CHECKING:                      # 只为类型标注，运行期不 import 检索层
    from luojia.retrieval import CourseScope

logger = logging.getLogger("luojia.agent")

# ---------------------------------------------------------------- 错误码
E_UNKNOWN_TOOL = "unknown_tool"
E_TOOL_DISABLED = "tool_disabled"
E_NOT_IMPLEMENTED = "not_implemented"
E_JSON_INVALID = "json_invalid"
E_NOT_OBJECT = "not_object"
E_TYPE_UNSUPPORTED = "type_unsupported"
E_MISSING_PARAM = "missing_parameter"
E_UNKNOWN_PARAM = "unknown_parameter"
E_TYPE_MISMATCH = "type_mismatch"
E_RANGE = "value_out_of_range"
E_TEXT_LENGTH = "text_length_invalid"
E_PATTERN = "pattern_mismatch"
E_LIST_SIZE = "list_size_invalid"
E_INVALID_VALUE = "invalid_value"
E_SCOPE_INVALID = "scope_invalid"
E_SCOPE_NOT_ALLOWED = "scope_not_allowed"
E_AUTONOMY_CONFIRM = "autonomy_confirm_required"
E_AUTONOMY_FORBIDDEN = "autonomy_forbidden"
E_TOOL_FAILED = "tool_failed"

#: JSON 语法类错误码 → 给模型看的改正指引（与 llm.client 的解析错误码同名同源）
_PARSE_HINTS = {
    E_JSON_INVALID: "arguments 不是合法 JSON（可能被长度上限截断），请重新生成完整的 JSON 对象",
    E_NOT_OBJECT: "arguments 必须是一个 JSON 对象，例如 {\"query\": \"…\"}",
    E_TYPE_UNSUPPORTED: "arguments 必须是 JSON 对象，不能是数字、布尔或数组",
}

#: JSON Schema 关键字 → 我们的错误码
_KEYWORD_CODES = {
    "required": E_MISSING_PARAM,
    "additionalProperties": E_UNKNOWN_PARAM,
    "type": E_TYPE_MISMATCH,
    "enum": E_INVALID_VALUE,
    "const": E_INVALID_VALUE,
    "minimum": E_RANGE,
    "maximum": E_RANGE,
    "exclusiveMinimum": E_RANGE,
    "exclusiveMaximum": E_RANGE,
    "multipleOf": E_RANGE,
    "minLength": E_TEXT_LENGTH,
    "maxLength": E_TEXT_LENGTH,
    "pattern": E_PATTERN,
    "format": E_PATTERN,
    "minItems": E_LIST_SIZE,
    "maxItems": E_LIST_SIZE,
    "uniqueItems": E_LIST_SIZE,
}

#: 工具名规则（与 OpenAI ``function.name`` 的约束一致，超集会被网关直接 400）
_NAME_RE = re.compile(r"^[a-zA-Z][A-Za-z0-9_]{0,63}$")

#: 参数名黑名单：出现即说明有人想给工具接上本阶段明确禁止的能力
#: （文件、数据库、执行、密钥、检索阈值、范围）。**精确匹配**，
#: 否则会误伤 ``keyword`` 这种正常参数名。
#: 更宽的子串扫描放在 tests/test_agent_safety.py 里对已落地 Schema 做全量检查。
_FORBIDDEN_PARAM_NAMES = frozenset({
    "key", "api_key", "apikey", "secret", "secret_ref", "token", "password",
    "credential", "credentials", "base_url", "url", "uri", "endpoint",
    "path", "file", "file_path", "filepath", "filename", "stored_path", "dir", "folder",
    "sql", "query_sql", "statement", "command", "shell", "script", "code",
    "module", "function", "method", "handler", "context", "kwargs",
    "min_score", "threshold", "score_threshold", "anchor", "anchor_threshold",
    "scope", "course_scope", "provider", "model", "model_config_id",
})


class ToolError(Exception):
    """调用期的**可预期**错误。

    ``dispatch`` 会把它转成 ``{"ok": false, "error_code": …, "message": …}``
    回给模型，不会冒泡崩掉整条任务。

    ``details`` 只放**参数名、课程 ID、限值**这类排查必需信息，
    不要塞参数值原文 —— 值里可能带 Key，也可能是一大段知识库原文。
    """

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})

    def to_result(self) -> dict[str, Any]:
        """转成工具结果。**出口一律脱敏**（方案 §9.5：模型可能把 Key 抄进参数，
        异常文本里就带着它）。"""
        result: dict[str, Any] = {"ok": False, "error_code": self.code, "message": redact(self.message)}
        if self.details:
            result["details"] = redact_obj(self.details)
        return result


class ToolSpecError(ValueError):
    """注册期错误（Schema 不合规、重复注册等）——这是代码 bug，必须抛出来。"""


def _brief_exception(exc: BaseException, limit: int = 200) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= limit else text[:limit] + "…"


def _redacted_traceback(exc: BaseException, limit: int = 2000) -> str:
    """脱敏后的 traceback。

    必须自己脱敏：``logging.Formatter`` 是在 filter **之后**才把 ``exc_info``
    拼进输出的，``SecretFilter`` 管不到 traceback 文本，而栈帧里的局部变量
    完全可能带着模型抄进参数的 Key。
    """
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    text = redact(text)
    return text if len(text) <= limit else text[:limit] + "…（已截断）"


# ---------------------------------------------------------------- 工具描述结构
Handler = Callable[..., dict[str, Any]]


def not_implemented(context: "ToolContext | None" = None, **arguments: Any) -> dict[str, Any]:
    """业务实现未完成时挂在 ``handler`` 上的占位实现。

    它存在的意义是**声明意图**：注册处一眼能看出"这个工具还没有实现"，
    而不是留一个 ``None`` 让人猜是忘了写还是故意不写。

    ``registry`` 用**函数身份**（而不是属性标记）判定未实现，见
    :attr:`ToolSpec.implemented`；因此正常情况下它根本不会被调用到
    （``_require_executable`` 会先返回 ``not_implemented`` 错误）。
    万一有人写了个包装函数绕过身份检查，这里也会抛出明确错误，
    绝不会伪造成功结果。
    """
    raise ToolError(
        E_NOT_IMPLEMENTED,
        "该工具的业务实现尚未完成，未向模型开放执行权限。",
    )


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """一个工具的完整描述：``name / description / parameters_schema / handler / enabled``。

    * ``handler`` 为 ``None`` 或 :func:`not_implemented` 表示**业务实现未完成**
      （见 :attr:`implemented`）；
    * ``enabled`` 是运营/UI 开关（例如 FTS5 不可用时关掉 ``search_history``）。

    两者是**独立的两道闸**：对模型开放的充要条件是 ``enabled and implemented``。
    """

    name: str
    description: str
    parameters_schema: dict[str, Any]
    handler: Handler | None = None
    enabled: bool = True
    #: 写工具的自主度级别；``None`` = 只读工具，不参与裁决。
    #: **这是代码常量，不是模型参数**——Schema 里不出现任何授权字段。
    autonomy: Autonomy | None = None
    _validator: Draft7Validator = field(default=None, init=False, repr=False, compare=False)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self._validator is None:
            object.__setattr__(self, "_validator", Draft7Validator(self.parameters_schema))
        if self.autonomy is not None:
            # 传错类型（例如字符串 "auto"）在注册期就炸：运行期才发现等于
            # 悄悄退化成"没有级别"，而"没有级别"是只读工具的标记，不是默认放行。
            if not isinstance(self.autonomy, Autonomy):
                raise ToolSpecError(
                    f"工具 {self.name} 的 autonomy 必须是 Autonomy 枚举，收到 {type(self.autonomy).__name__}"
                )

    @property
    def implemented(self) -> bool:
        """是否有**真实**业务实现（占位实现算未实现）。"""
        handler = self.handler
        return handler is not None and handler is not not_implemented

    @property
    def open_to_model(self) -> bool:
        """模型是否看得见、调得动这个工具。

        ``FORBIDDEN`` 级别即使实现了也不开放：让模型看见一个必然被拒的工具，
        只会诱导它反复尝试，并把「被策略拒绝」误报成「能力缺失」。
        """
        if self.autonomy == Autonomy.FORBIDDEN:
            return False
        return bool(self.enabled and self.implemented)

    @property
    def property_names(self) -> list[str]:
        """参数名列表（诊断与守门测试用）。"""
        props = self.parameters_schema.get("properties") or {}
        return list(props)

    def openai_schema(self) -> dict[str, Any]:
        """输出 OpenAI ``tools`` 数组里的一项（深拷贝，调用方改不坏我们的 Schema）。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": copy.deepcopy(self.parameters_schema),
            },
        }

    def describe(self) -> dict[str, Any]:
        """给界面/报告看的状态摘要（不含 Schema，避免刷屏）。"""
        return {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "implemented": self.implemented,
            "open_to_model": self.open_to_model,
            "autonomy": None if self.autonomy is None else self.autonomy.value,
            "parameters": self.property_names,
        }


# ---------------------------------------------------------------- 上下文
@dataclass(slots=True)
class ToolContext:
    """一次 Agent 任务里传给工具的运行期上下文。

    **只带授权范围，不带任何能力句柄。** 刻意不包含：数据库连接、向量库句柄、
    模型配置与 API Key、任何本地路径。工具因此拿不到越出会话授权的手段
    （方案 §9.3）。后续阶段如需只读仓储，会新增字段，但上面这几类**永远不放**。
    """

    scope: "CourseScope | None" = None
    #: 一次任务内 search_knowledge 分配的 ref 句柄白名单（Phase 4.3.2-B3 填充）。
    #: Registry 本身不解释它，只负责随上下文传递。
    refs: tuple[str, ...] = ()
    #: ``ref → 最小来源标识``（``chunk_uid`` / ``course_id`` / ``document_id`` /
    #: ``filename``（仅上传时的文件名，非路径）/ ``page_no`` / ``locator``）。
    #: 4.3.2-B3 的最小扩展：``refs`` 只是白名单字符串，后续 get_source_details
    #: 需要知道 cN 到底指向哪个片段，而工具**不接收也不返回任何文件系统路径**
    #: （方案 §9.3、stored_path 事故铁律）。这里同样永远不放数据库连接、
    #: 绝对路径、密钥。Registry 依然不解释它，只负责随上下文传递。
    ref_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 本次任务中**已由用户确认**的凭据（Phase 5.2 G2）。
    #: 元素是 ``"<工具名>#<参数指纹>"``（见 ``policy.autonomy.call_fingerprint``），
    #: **不是**工具名本身——裸工具名对 CONFIRM 级不生效，因为那等于"整个任务
    #: 内放行该工具"（用户确认删 3、5，模型不能再删 7、9）。
    #: 由界面/会话在用户点确认后写入，模型无法写入。空集表示"什么都没确认"，
    #: 此时 CONFIRM 级工具一律拒绝——默认拒绝，不是默认放行。
    confirmed_tools: frozenset[str] = frozenset()

    @property
    def has_scope(self) -> bool:
        return self.scope is not None


# ---------------------------------------------------------------- 注册表
class ToolRegistry:
    """按名字注册/分发工具的注册表。

    工具表是**编译期常量的集合**：注册进去的是本模块内的函数对象引用，
    分发只做 ``spec.handler(context, **args)`` 的直接调用。
    全项目不出现 ``eval``/``exec``/``getattr(模块, 模型给的字符串)``/
    ``importlib.import_module(模型输入)``/``subprocess`` —— 由
    ``tests/test_agent_safety.py`` 的 AST 扫描守住。
    """

    def __init__(self, tools: Iterable[ToolSpec] = ()) -> None:
        self._tools: dict[str, ToolSpec] = {}
        for spec in tools:
            self.register(spec)

    # ---------------------------------------------------------- 注册
    def register(self, spec: ToolSpec, *, replace: bool = False) -> ToolSpec:
        """注册一个工具。注册期问题一律抛 :class:`ToolSpecError`。

        校验项（每一项都对应一条本阶段红线，不是随手加的格式要求）：

        * 名字符合 ``^[a-zA-Z][A-Za-z0-9_]{0,63}$``；
        * 有 description；
        * ``parameters_schema`` 是合法 Draft-7 Schema 且 ``type == "object"``；
        * **必须 ``additionalProperties: false``**（方案 §5.1 第 2 条：
          没有这条，越权参数就得靠事后校验兜，而校验总会有漏项）；
        * 参数名不得命中能力黑名单（文件/数据库/执行/密钥/阈值/范围）；
        * 同名重复注册需显式 ``replace=True``。
        """
        if not isinstance(spec, ToolSpec):
            raise ToolSpecError(f"register 需要 ToolSpec，收到 {type(spec).__name__}")
        self._check_spec(spec)
        if spec.name in self._tools and not replace:
            raise ToolSpecError(
                f"工具 {spec.name} 已注册；覆盖注册需显式传 replace=True（避免后注册的静默顶掉前面的实现）"
            )
        self._tools[spec.name] = spec
        return spec

    @staticmethod
    def _check_spec(spec: ToolSpec) -> None:
        if not _NAME_RE.match(spec.name or ""):
            raise ToolSpecError(f"工具名不合法：{spec.name!r}（须匹配 {_NAME_RE.pattern}）")
        if not (spec.description or "").strip():
            raise ToolSpecError(f"工具 {spec.name} 缺少 description（模型据此决定是否调用）")

        schema = spec.parameters_schema
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ToolSpecError(f"工具 {spec.name} 的 parameters_schema 必须是 type=object 的 Schema")
        try:
            Draft7Validator.check_schema(schema)
        except Exception as exc:  # noqa: BLE001 - jsonschema 的异常类型不外泄给调用方
            raise ToolSpecError(f"工具 {spec.name} 的 parameters_schema 不是合法 Schema：{exc}") from exc
        if schema.get("additionalProperties") is not False:
            raise ToolSpecError(
                f"工具 {spec.name} 必须声明 additionalProperties: false"
                "（否则模型可以塞进任意字段，越权只能靠事后校验兜）"
            )
        props = schema.get("properties") or {}
        if "properties" not in schema:
            raise ToolSpecError(
                f"工具 {spec.name} 的 parameters_schema 必须显式声明 properties"
                "（无参数也要写空对象，避免整个 Schema 漏写却静默通过）"
            )
        for prop in props:
            if str(prop).lower() in _FORBIDDEN_PARAM_NAMES:
                raise ToolSpecError(
                    f"工具 {spec.name} 的参数 {prop} 命中禁用名单："
                    "工具不得接收路径 / 密钥 / SQL / 执行 / 检索阈值 / 课程范围类参数"
                )

    def unregister(self, name: str) -> None:
        """移除工具（测试与 4.3.2-B 覆写实现时用）。不存在则忽略。"""
        self._tools.pop(name, None)

    def set_enabled(self, name: str, enabled: bool) -> ToolSpec:
        """开/关一个工具（UI 与运营开关）。工具不存在时抛 :class:`ToolSpecError`。

        关掉后模型侧立即看不到该工具（``openai_schemas`` 会过滤），
        已经在飞的调用会得到 ``tool_disabled`` —— 这是"禁用状态"的正确语义：
        明确告诉模型它不可用，而不是让它以为调用成功了。
        """
        spec = self._tools.get(name)
        if spec is None:
            raise ToolSpecError(f"未注册的工具：{name}")
        new_spec = dataclasses.replace(spec, enabled=bool(enabled))
        self._tools[name] = new_spec
        return new_spec

    # ---------------------------------------------------------- 查询
    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def names(self, *, only_enabled: bool = False) -> list[str]:
        return [s.name for s in self._tools.values() if s.enabled or not only_enabled]

    def specs(self, *, only_open: bool = False) -> list[ToolSpec]:
        """按注册顺序返回工具描述；``only_open=True`` 只要对模型开放的。"""
        return [s for s in self._tools.values() if not only_open or s.open_to_model]

    def openai_schemas(self) -> list[dict[str, Any]]:
        """输出可直接塞进 ``chat(tools=…)`` 的数组。

        **只含 ``enabled and implemented`` 的工具**，顺序即注册顺序。
        未实现/被禁用的工具不出现在这里 —— 模型连名字都拿不到，
        自然构造不出调用，比"能调用但被拒"更省一轮 token。
        """
        return [s.openai_schema() for s in self._tools.values() if s.open_to_model]

    def status(self) -> list[dict[str, Any]]:
        """全部工具的状态摘要（含未开放的那些），给诊断面板/交付报告用。"""
        return [s.describe() for s in self._tools.values()]

    # ---------------------------------------------------------- 校验
    def validate(self, name: str, arguments: object) -> dict[str, Any]:
        """校验参数并补齐 Schema 里的 ``default``，返回可安全展开的参数字典。

        不通过时抛 :class:`ToolError`（带 ``error_code`` 与中文 ``message``）。

        顺序很讲究：**先查工具状态，再解析 JSON，最后查 Schema**。
        工具不存在时没必要去解析一段可能很长的参数文本（也不给模型额外信息）。

        补齐 default 放在校验**之后**：这样 ``violations`` 描述的一定是
        模型真正发出来的东西，trace 里也能区分"模型传的"和"我们补的"。
        """
        spec = self._require_executable(name)
        args, err_code, _raw = parse_tool_arguments(arguments)
        if err_code:
            raise ToolError(err_code, f"工具 {name} 的参数无法解析：{_PARSE_HINTS.get(err_code, '参数格式错误')}。")

        violations = _collect_violations(spec, args)
        if violations:
            first = violations[0]
            extra = f"（另有 {len(violations) - 1} 处参数问题）" if len(violations) > 1 else ""
            raise ToolError(
                first["error_code"],
                f"工具 {name} 的参数不符合约定：{first['message']}{extra}",
                details={"violations": violations[:5]},
            )
        return _merge_defaults(spec.parameters_schema, args)

    def _require_executable(self, name: str) -> ToolSpec:
        """工具存在 + 已启用 + 有真实实现，否则抛 :class:`ToolError`。"""
        spec = self._tools.get(name) if isinstance(name, str) else None
        if spec is None:
            open_names = "、".join(s.name for s in self._tools.values() if s.open_to_model)
            known = open_names or "（当前没有任何对模型开放的工具）"
            raise ToolError(
                E_UNKNOWN_TOOL,
                f"工具 {name!r} 不存在。可用工具：{known}。请从中选择，不要自行编造工具名。",
            )
        if not spec.enabled:
            raise ToolError(
                E_TOOL_DISABLED,
                f"工具 {spec.name} 当前已停用，请勿调用；如需该能力请在界面侧重新启用后重试。",
            )
        if not spec.implemented:
            raise ToolError(
                E_NOT_IMPLEMENTED,
                f"工具 {spec.name} 的业务实现尚未完成，当前未向模型开放执行权限，"
                "请勿再尝试调用它。",
            )
        if spec.autonomy == Autonomy.FORBIDDEN:
            # FORBIDDEN 本该不在 openai_schemas 里；这里再挡一次是因为
            # 「模型看不见」和「调不动」必须是两道独立的闸，不能互为前提。
            raise ToolError(
                E_AUTONOMY_FORBIDDEN,
                f"工具 {spec.name} 属于禁止由 Agent 触发的操作，请用户在界面手动完成。",
            )
        return spec

    def _check_autonomy(
        self, spec: ToolSpec, context: ToolContext | None, arguments: dict[str, Any] | None = None
    ) -> None:
        """按 ``spec.autonomy`` 裁决是否允许本次执行。

        确认凭据只来自 ``context.confirmed_tools``（运行期上下文），
        **不接受任何来自模型参数的"已确认"标志**——这正是它不写进 Schema 的原因。

        ``arguments`` 只用来算**这次调用**的指纹（G2）。CONFIRM 级的工具
        必须逐次确认：``confirmed_tools`` 里放的是 ``"<工具名>#<指纹>"``，
        不是工具名本身。理由见 :mod:`luojia.policy.autonomy` 的模块 docstring——
        用户确认了「删 3、5」，模型不能顺手再删 7、9、11。

        用 ``isinstance`` 而不是直接取属性：既有的调用点里存在 duck-typed 的
        上下文替身（测试与分析脚本），少一个字段不该让工具静默失败；
        不是 ``ToolContext`` 就按"什么都没确认"处理，**默认仍然是拒绝**。
        """
        confirmed = context.confirmed_tools if isinstance(context, ToolContext) else frozenset()
        fingerprint = (
            call_fingerprint(spec.name, arguments or {})
            if spec.autonomy == Autonomy.CONFIRM
            else None
        )
        verdict = decide_autonomy(
            spec.name, spec.autonomy, confirmed=confirmed, fingerprint=fingerprint
        )
        if verdict.allowed:
            return
        code = E_AUTONOMY_CONFIRM if verdict.level == Autonomy.CONFIRM else E_AUTONOMY_FORBIDDEN
        # ``details`` 只在 CONFIRM 被拒时带调用内容：界面要拿它渲染确认卡片，
        # 用户必须看见「到底要动哪几份资料」才有意义。走 ``to_result()`` 时
        # 会再过一遍 redact（int 列表不受影响，标签名可能被打码——那种情况下
        # 指纹对不上，执行会被再次拒绝，方向是安全的）。
        details = None
        if verdict.level == Autonomy.CONFIRM:
            details = {"tool": spec.name, "arguments": arguments or {}, "fingerprint": fingerprint}
        raise ToolError(code, verdict.reason, details=details)

    # ---------------------------------------------------------- 分发
    def dispatch(
        self,
        name: str,
        arguments: object = None,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        """按名分发一次工具调用。**永远返回 dict，永远不抛异常。**

        返回值形态：

        * 成功：``{"ok": true, "tool": name, …handler 的字段…, "note": …, "truncated": …}``
        * 失败：``{"ok": false, "tool": name, "error_code": …, "message": 中文可行动提示}``

        ``arguments`` 可以直接收模型给的原始串（含 ```json 包裹、被截断的
        半截 JSON 都能安全处理），也可以收已解析好的 dict。
        """
        try:
            spec = self._require_executable(name)
            args = self.validate(name, arguments)
            self._check_autonomy(spec, context, args)
            result = spec.handler(context, **args)          # 固定约定，不做签名猜测
            payload = _normalize_result(result, spec.name)
        except ToolError as exc:
            return _tag(exc.to_result(), name)
        except Exception as exc:  # noqa: BLE001 - 工具内部异常不能崩掉整条任务链
            logger.warning(
                "工具 %s 执行失败：%s\n%s", name, redact(_brief_exception(exc)), _redacted_traceback(exc)
            )
            return _tag(
                {
                    "ok": False,
                    "error_code": E_TOOL_FAILED,
                    "message": (
                        f"工具 {name} 执行失败：{redact(_brief_exception(exc))}。"
                        "请换一种查询方式或改用其他工具，不要用完全相同的参数重试。"
                    ),
                },
                name,
            )

        # 注入标记：只打标、只说明（agent/guard.py 里写了为什么不改写）
        suspects = detect_injection(*args.values())
        if suspects:
            payload["injection_suspect"] = True
            note = note_for(suspects)
            payload["note"] = f"{payload['note']} {note}".strip() if payload.get("note") else note
        return payload

    def dispatch_many(
        self,
        calls: Iterable[Mapping[str, Any]],
        *,
        context: ToolContext | None = None,
    ) -> list[dict[str, Any]]:
        """按模型给的顺序依次分发（OpenAI 一轮可能返回多个 tool_calls）。

        返回 ``[{"tool_call_id": …, **结果}]``。刻意**不去重、不并行**：
        国产网关对并行工具调用支持参差，且顺序执行让 trace 与计费可解释。
        """
        out: list[dict[str, Any]] = []
        for call in calls:
            call_id = str(call.get("id") or call.get("tool_call_id") or "")
            result = self.dispatch(
                str(call.get("name") or ""),
                call.get("arguments"),
                context=context,
            )
            if call_id:
                result["tool_call_id"] = call_id
            out.append(result)
        return out


# ---------------------------------------------------------------- 内部工具函数
def _tag(result: dict[str, Any], name: Any) -> dict[str, Any]:
    """给结果打上工具名。非字符串名字也转成字符串 —— 下游要把它塞进
    JSON 消息，None 会变成 null，模型看不出自己叫错了什么。"""
    result.setdefault("tool", name if isinstance(name, str) else str(name))
    return result


def _normalize_result(result: Any, name: str) -> dict[str, Any]:
    """把 handler 返回值收进统一信封。

    非 dict 说明 handler 写错了（比如忘了 return）—— 这属于**实现缺陷**，
    但缺陷发生在运行期，只能降级成 ``tool_failed`` 而不是把异常抛给模型链。
    刻意不"好心"包成 ``{"data": …}``：那会让缺 return 的 bug 伪装成成功结果。
    """
    if not isinstance(result, dict):
        raise ToolError(
            E_TOOL_FAILED,
            f"工具 {name} 的处理器返回了非对象结果（{type(result).__name__}），"
            "这是实现缺陷，请反馈给应用开发者。",
        )
    payload = dict(result)
    if not isinstance(payload.get("ok"), bool):
        payload["ok"] = True
    # 方案 §5.1 第 4 条：每个工具都要让模型知道结果有没有被裁过
    payload.setdefault("note", "")
    payload.setdefault("truncated", False)
    return _tag(payload, name)


def _collect_violations(spec: ToolSpec, args: dict[str, Any]) -> list[dict[str, Any]]:
    """跑校验，把 jsonschema 的英文报错逐条翻成中文 + 我们的错误码。

    只报**参数名与限值**，不回显参数值：值里可能带 Key，也可能是一大段原文。
    """
    validator: Draft7Validator = spec._validator
    errors = sorted(validator.iter_errors(args), key=lambda e: list(e.absolute_path))
    violations: list[dict[str, Any]] = []
    for err in errors:
        code = _KEYWORD_CODES.get(err.validator, E_INVALID_VALUE)
        param = _param_name(err)
        violations.append(
            {
                "param": param,
                "code": err.validator,
                "error_code": code,
                "message": _violation_text(err, param, code),
            }
        )
    return violations


def _param_name(err: Any) -> str:
    path = list(err.absolute_path)
    if path:
        return ".".join(str(p) for p in path)
    if err.validator == "required":
        missing = [k for k in (err.validator_value or []) if isinstance(err.instance, dict) and k not in err.instance]
        return str(missing[0]) if missing else ""
    if err.validator == "additionalProperties" and isinstance(err.instance, dict):
        allowed = set((err.schema or {}).get("properties") or {})
        extra = [k for k in err.instance if k not in allowed]
        return str(extra[0]) if extra else ""
    return ""


_TYPE_CN = {
    "string": "字符串", "integer": "整数", "number": "数字", "boolean": "布尔值",
    "array": "数组", "object": "对象", "null": "null",
}


def _violation_text(err: Any, param: str, code: str) -> str:
    """中文提示：说清"哪里不对 + 应满足什么"，模型才可能自己改对。"""
    where = f"参数 `{param}`" if param else "参数"
    keyword = err.validator
    limit = err.validator_value
    if keyword == "required":
        return f"缺少必填参数 `{param}`，请补全后重试"
    if keyword == "additionalProperties":
        allowed = ", ".join((err.schema or {}).get("properties") or {}) or "无"
        return f"{where} 不是该工具支持的参数，请去掉它（该工具接受的参数：{allowed}）"
    if keyword == "type":
        expected = limit if isinstance(limit, (list, tuple)) else [limit]
        want = " 或 ".join(_TYPE_CN.get(str(t), str(t)) for t in expected)
        return f"{where} 类型不对，应为{want}，实际是 {type(err.instance).__name__}"
    if keyword in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        bound = {"minimum": "不小于", "maximum": "不大于",
                 "exclusiveMinimum": "大于", "exclusiveMaximum": "小于"}[keyword]
        return f"{where} 超出允许范围，应{bound} {limit}"
    if keyword == "multipleOf":
        return f"{where} 应为 {limit} 的整数倍"
    if keyword in ("minLength", "maxLength"):
        bound = "至少" if keyword == "minLength" else "最多"
        return f"{where} 长度不符，应{bound} {limit} 个字符（不要回显原文，也不要塞长段资料）"
    if keyword in ("pattern", "format"):
        return f"{where} 格式不符（要求 {limit}）；若不确定正确写法，请改用上一步工具返回的原样取值"
    if keyword in ("minItems", "maxItems"):
        bound = "至少" if keyword == "minItems" else "最多"
        return f"{where} 元素个数不符，应{bound} {limit} 个"
    if keyword == "uniqueItems":
        return f"{where} 内不得有重复值"
    if keyword in ("enum", "const"):
        return f"{where} 取值非法，只允许：{', '.join(str(v) for v in (limit if isinstance(limit, (list, tuple)) else [limit]))}"
    return redact(str(err.message))[:200]


def _merge_defaults(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """补齐 Schema 里声明的 ``default``（现有工具的参数都是扁平对象，无需递归）。"""
    merged = dict(args)
    for prop, rule in (schema.get("properties") or {}).items():
        if isinstance(rule, dict) and "default" in rule and prop not in merged:
            merged[prop] = copy.deepcopy(rule["default"])
    return merged
