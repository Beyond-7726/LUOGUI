"""任务系统对外文案的唯一来源。

界面（``pages/task_center.py``）与 Agent 工具（``tool_handlers.get_task_status``
/ ``cancel_task``）都要把 ``waiting`` 这类状态码翻成中文。两处各写一份字典
迟早会漂移——排查时最怕看到「界面上写已完成、模型说的是已结束」。

所以：**码 → 中文只在这里定义一次**，谁要用谁 import。
这里只有字符串常量，无依赖，任何层都可以安全引用。
"""

from __future__ import annotations

from typing import Final

#: 任务类型名。含尚未实现的领域任务，是为了让 G2 之后新增的类型不用改 UI。
KIND_LABEL: Final[dict[str, str]] = {
    "ingest": "资料索引",
    "selftest": "系统自检",
    "discovery": "知识发现",
    "study": "智能学习",
    "research": "研究分析",
    "ocr": "OCR 识别",
}

#: 任务状态。键必须与 ``schema.STATES`` 一致（有测试钉住）。
STATE_LABEL: Final[dict[str, str]] = {
    "waiting": "等待中",
    "running": "执行中",
    "paused": "已暂停",
    "retrying": "重试中",
    "partial": "部分完成",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

#: 界面配色用的语义标签（只有 UI 用；工具侧不碰样式）。
STATE_TONE: Final[dict[str, str]] = {
    "waiting": "muted",
    "running": "live",
    "paused": "warn",
    "retrying": "warn",
    "partial": "warn",
    "completed": "ok",
    "failed": "bad",
    "cancelled": "muted",
}

#: 步骤状态。
STEP_LABEL: Final[dict[str, str]] = {
    "pending": "待执行",
    "running": "进行中",
    "completed": "已完成",
    "failed": "失败",
    "skipped": "已跳过",
    "cancelled": "已取消",
}


def state_text(state: str) -> str:
    """未知状态原样返回 —— 编一个中文名比露出原始码更糟。"""
    return STATE_LABEL.get(str(state), str(state))


__all__ = [
    "KIND_LABEL",
    "STATE_LABEL",
    "STATE_TONE",
    "STEP_LABEL",
    "state_text",
]
