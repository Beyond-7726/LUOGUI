"""L6 策略与可观测层的入口。

目前只有自主度裁决（``autonomy``）。后续 G2 的删除确认、G7 的清理策略
都放在这一层，**不放进 agent/**——agent 层负责执行契约，不负责判断该不该做。
"""

from luojia.policy.autonomy import Autonomy, Verdict, decide

__all__ = ["Autonomy", "Verdict", "decide"]
