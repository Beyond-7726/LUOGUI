"""知识发现批次的后台任务类型（``kind='discovery'``）。

为什么要有这一层：

知识发现以前是「页面里起一个线程」——页面一刷新、一切换，用户就看不到它，
任务中心也查不到（``task_runtime_tasks`` 里没有这一行）。更糟的是批次里
**一组失败就 ``break``**，剩下十几组直接被 cancel，界面停在「1/20」。

这里的约定：

1. **一组一个步骤**。步骤级失败由引擎按 ``allow_partial`` 继续，天然实现
   「单组出错不拖垮整批」，且进度就是「第 k/N 组」，不是假的百分比。
2. **步骤函数不抛异常**。单组失败写进返回值（``state`` / ``error_code``），
   任务本身照常完成。抛异常会让引擎进 ``partial`` 并触发重试，而重发一次
   模型请求意味着再花钱——单组失败没有重试价值。
3. **只执行已授权的 run**。授权仍由 :class:`~luojia.theme_analysis.ThemeAnalysis`
   在界面上完成（预览、预算、确认），这里不越过任何同意门槛；
   ``pair.execute`` 对 ``state!='authorized'`` 的记录直接返回，也不会重发。
"""

from __future__ import annotations

import asyncio
from typing import Any

from luojia.taskruntime import engine
from luojia.taskruntime.engine import Context, Step, TaskPlan


def _runs(payload: dict[str, Any]) -> list[str]:
    runs = payload.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError("这次发现没有可分析的组")
    return [str(item) for item in runs]


def _label_of(run: dict[str, Any]) -> str:
    """「左文件 ↔ 右文件」，进度文案用。取不到就退回文档 id。"""
    try:
        sides = run["plan"]["sides"]
        left = sides[0]["document"]["filename"]
        right = sides[1]["document"]["filename"]
        return f"{left} ↔ {right}"
    except (KeyError, IndexError, TypeError):
        return "资料对照"


def _discovery_plan(payload: dict[str, Any]) -> TaskPlan:
    runs = _runs(payload)
    group_id = str(payload.get("group_id") or "")

    def check(ctx: Context) -> dict[str, Any]:
        from luojia.db import get_db

        db = get_db()
        row = db.query_one(
            "SELECT group_id, state, runs_json FROM theme_analysis_groups WHERE group_id=?",
            (group_id,),
        )
        if row is None:
            raise engine.StepFailed("这次发现的记录不存在（可能已删除）")
        if str(row["state"]) in ("cancelled",):
            raise engine.StepFailed("这次发现已被取消")
        stored = db.query(
            "SELECT run_id FROM pair_analysis_runs WHERE request_key LIKE ? ORDER BY seq",
            ("theme-" + group_id + "-%",),
        )
        if [str(item["run_id"]) for item in stored] != runs:
            raise engine.StepFailed("这次的组与发送计划不一致，请重新预览后再开始")
        db.execute(
            "UPDATE theme_analysis_groups SET state='running' WHERE group_id=? AND state IN ('authorized','running')",
            (group_id,),
        )
        ctx.note(f"准备分析 {len(runs)} 组跨资料对照")
        return {"group_id": group_id, "runs": len(runs)}

    def make_step(ordinal: int, run_id: str):
        def one(ctx: Context) -> dict[str, Any]:
            from luojia.db import get_db
            from luojia.pair_analysis import PairAnalysis

            ctx.raise_if_cancelled()
            pair = PairAnalysis(get_db())
            run = pair.get(run_id)
            if run["state"] != "authorized":
                # 已完成 / 已取消 / 已判未知：不重发，原样记账。
                return {
                    "run_id": run_id,
                    "state": run["state"],
                    "error_code": str(run["error_code"] or ""),
                    "reused": True,
                }
            ctx.note(f"第 {ordinal}/{len(runs)} 组：{_label_of(run)}")
            result = asyncio.run(pair.execute(run_id))
            return {
                "run_id": run_id,
                "state": result["state"],
                "error_code": str(result["error_code"] or ""),
                "reused": False,
            }

        return one

    def finish(ctx: Context) -> dict[str, Any]:
        from luojia.db import get_db

        db = get_db()
        rows = [
            dict(item)
            for item in db.query(
                "SELECT state, error_code FROM pair_analysis_runs WHERE request_key LIKE ? ORDER BY seq",
                ("theme-" + group_id + "-%",),
            )
        ]
        counts: dict[str, int] = {}
        for item in rows:
            counts[str(item["state"])] = counts.get(str(item["state"]), 0) + 1
        db.execute(
            "UPDATE theme_analysis_groups SET state='finished' WHERE group_id=? AND state='running'",
            (group_id,),
        )
        done = counts.get("completed", 0)
        bad = len(rows) - done
        ctx.note(f"分析结束：完成 {done} 组" + (f"，未完成 {bad} 组" if bad else ""))
        return {"counts": counts, "total": len(rows), "completed": done, "failed": bad}

    steps = [Step(name="核对分析批次", fn=check)]
    for ordinal, run_id in enumerate(runs, start=1):
        steps.append(Step(name=f"第 {ordinal} 组分析", fn=make_step(ordinal, run_id)))
    steps.append(Step(name="汇总分析结果", fn=finish))
    return TaskPlan(kind="discovery", steps=steps, allow_partial=True)


engine.register("discovery", _discovery_plan)

__all__ = ["_discovery_plan"]
