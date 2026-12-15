"""L4 Learning（智能学习）领域 facade。

## 边界

* **不做授权判断**：``course_ids`` 是已经算好的授权范围，本层只拒绝范围外的东西。
* **不生成知识**：讲解正文与题目正文由调用方（Agent）给，本层负责
  **校验、裁决来源、落库、判分、算掌握度**。一让领域层去编内容，
  「引用可核对」这条就再也保证不了。
* **不调模型**：本模块没有任何网络调用。所以「零资料学习」在模型不可用时
  依然能走完路径、练习、记录、掌握度这几步，只是讲解内容需要人工/模型补。

## 零资料也要能完成一次学习

``plan`` 在课程里一份资料都没有时不报错，而是：

1. 把来源标成 ``model``，并在 ``note`` 里明说没有用到资料；
2. 路径仍由目标 + 概念生成（``curriculum.decompose`` 纯函数）；
3. ``practice`` 没有现成题目时退回自测题（``practice.self_check_items``）。

这三步保证验收口径「不导任何资料也能完成一次学习并保存成果」成立，
而不是靠「模型恰好愿意生成」。

## 幂等

``plan`` / ``practice`` 都按「同一目标 / 同一概念」去重：重试不会造出一堆
一样的路径。``attempt`` **故意不去重**——同一道题重做一次是真实事件，
掌握度就该被更新。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from luojia.domains.learning import curriculum, practice as practice_mod, sources
from luojia.domains.learning.sources import LearningError

#: 一条讲解正文的长度上限。超过就不是讲解了，是论文。
MAX_BODY_CHARS = 6000

#: 单次讲解的正文下限。太短说明模型敷衍。
MIN_BODY_CHARS = 20

#: 默认一次出几道题
DEFAULT_ITEM_COUNT = 4

#: 掌握度里保留几位小数
_SCORE_DIGITS = 4


class LearningService:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------- 学习路径
    def plan(
        self,
        *,
        course_ids: Sequence[int],
        goal: str,
        concepts: Sequence[str] = (),
        plan_id: int | None = None,
    ) -> dict[str, Any]:
        """拆目标 → 建路径（或读取已有路径）。"""
        if plan_id is not None:
            return self.detail(course_ids=course_ids, plan_id=int(plan_id))

        text = str(goal or "").strip()
        if not text:
            raise LearningError("请先说明这次想学什么。")
        if len(text) > 300:
            raise LearningError("学习目标最多 300 字，请说得更具体一些。")

        course_id = self._single_course(course_ids)
        resolved = curriculum.decompose(text, concepts=list(concepts))
        if not resolved:
            raise LearningError(
                "没能从这句话里拆出可学的概念。请把目标说得具体些，"
                "或直接列出要学的概念（例如「最优子结构、状态转移方程」）。"
            )

        existing = self._find_plan(course_id, text)
        if existing is not None:
            payload = self.detail(course_ids=course_ids, plan_id=int(existing["id"]))
            payload["reused"] = True
            payload["note"] = "这个目标已经有一条学习路径，直接接着用；如需重排请新建目标。"
            return payload

        material_count = self._material_count(course_ids)
        source_kind = sources.SOURCE_MATERIAL if material_count else sources.SOURCE_MODEL
        steps = curriculum.steps_for(resolved)
        stamp = _now()
        plan_json = {
            "goal": text,
            "concepts": resolved,
            "source_kind": source_kind,
            "material_count": material_count,
            "step_count": len(steps),
        }
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO learning_plans(course_id, goal, source_kind, status, plan_json,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (course_id, text, source_kind, "active", _dumps(plan_json), stamp, stamp),
            )
            new_id = int(cursor.lastrowid)
            self._insert_steps(conn, new_id, steps, stamp)
        payload = self.detail(course_ids=course_ids, plan_id=new_id)
        payload["reused"] = False
        if material_count:
            payload["note"] = (
                f"路径按你的目标和课程里的 {material_count} 份资料排出；"
                "讲解阶段可以引用资料原文，引用会被逐条核对。"
            )
        else:
            payload["note"] = (
                "这个课程里还没有任何资料，所以这次是**不依赖资料**的学习："
                "路径由目标和概念生成，讲解与题目都会标为 model（模型生成，无原文依据）。"
                "随时可以上传资料后重新排查路径。"
            )
        return payload

    # --------------------------------------------------------------- 讲解
    def explain(
        self,
        *,
        course_ids: Sequence[int],
        concept: str,
        body: str,
        cites: Sequence[dict[str, Any]] | None = None,
        claimed_kind: str = "",
        plan_id: int | None = None,
    ) -> dict[str, Any]:
        """收下讲解正文，核引用，落成路径里的一步。"""
        name = str(concept or "").strip()
        if not name:
            raise LearningError("请指明这次讲的是哪个概念。")
        text = str(body or "").strip()
        if len(text) < MIN_BODY_CHARS:
            raise LearningError(f"讲解正文至少 {MIN_BODY_CHARS} 个字，当前 {len(text)} 个。")
        if len(text) > MAX_BODY_CHARS:
            raise LearningError(f"讲解正文最多 {MAX_BODY_CHARS} 字，请分概念讲。")

        verdict = sources.verify(
            self.db,
            course_ids=course_ids,
            cites=list(cites or ()),
            claimed_kind=claimed_kind,
        )
        kind = sources.resolve_kind(verdict, claimed_kind=claimed_kind)

        target = self._plan_for(course_ids=course_ids, plan_id=plan_id, concept=name)
        detail = {
            "body": text,
            "source_kind": kind,
            "source_label": sources.SOURCE_LABEL[kind],
            "disclaimer": sources.disclaimer(kind),
            "sources": [ref.to_dict() for ref in verdict.refs],
            "chars": len(text),
        }
        step = self._attach_step(
            target["id"], kind="explain", concept=name, detail=detail, append_on_conflict=True
        )
        self._bump_source_kind(target["id"], kind)
        return {
            "plan_id": target["id"],
            "step": step,
            "concept": name,
            "source_kind": kind,
            "source_label": sources.SOURCE_LABEL[kind],
            "disclaimer": detail["disclaimer"],
            "sources": detail["sources"],
            "chars": len(text),
        }

    # --------------------------------------------------------------- 练习
    def practice(
        self,
        *,
        course_ids: Sequence[int],
        concept: str = "",
        items: Sequence[dict[str, Any]] | None = None,
        count: int = DEFAULT_ITEM_COUNT,
        plan_id: int | None = None,
    ) -> dict[str, Any]:
        """生成/收下一套题。没有现成题目时退回自测题或原文挖空。"""
        name = str(concept or "").strip()
        target = self._plan_for(course_ids=course_ids, plan_id=plan_id, concept=name or "自测")
        built, fallback = self._prepare_items(
            course_ids=course_ids,
            concept=name,
            items=items,
            count=int(count),
        )
        course_id = int(target["course_id"])
        title = name or "综合练习"
        existing = self._find_practice_set(course_id, target["id"], title)
        if existing is not None:
            return self._practice_payload(
                int(existing["id"]), reused=True,
                note="这个概念的练习题已经生成过，直接接着做；要出新题请换个概念。",
            )
        stamp = _now()
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO practice_sets(course_id, plan_id, title, source_ref, created_at)"
                " VALUES (?,?,?,?,?)",
                (course_id, target["id"], title, "", stamp),
            )
            set_id = int(cursor.lastrowid)
            for item in built:
                conn.execute(
                    "INSERT INTO practice_items(set_id, ordinal, kind, stem, options_json,"
                    " answer, explanation, concept) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        set_id,
                        item.ordinal,
                        item.kind,
                        item.stem,
                        _dumps(list(item.options)),
                        item.answer,
                        item.explanation,
                        item.concept or name,
                    ),
                )
        detail = {
            "set_id": set_id,
            "count": len(built),
            "kinds": sorted({item.kind for item in built}),
            "fallback": fallback,
        }
        self._attach_step(target["id"], kind="practice", concept=name or "综合练习", detail=detail)
        note = ""
        if fallback == "self_check":
            note = (
                "没有资料也没有现成题目，所以出的是自测题：没有标准答案，"
                "做完请自己判断对错（record_attempt 里用 self_correct 记录）。"
            )
        elif fallback == "cloze":
            note = "题目由原文挖空自动生成，答案是原文里的原词，判定是确定性的。"
        return self._practice_payload(set_id, reused=False, note=note)

    # --------------------------------------------------------------- 答题
    def attempt(
        self,
        *,
        course_ids: Sequence[int],
        item_id: int,
        user_answer: str,
        elapsed_ms: int = 0,
        self_correct: bool | None = None,
    ) -> dict[str, Any]:
        """判一道题、记一条答题、更新错题与掌握度、给出下次复习时间。"""
        with self.db.transaction() as conn:
            return self._attempt_locked(conn, course_ids=course_ids, item_id=item_id,
                                        user_answer=user_answer, elapsed_ms=elapsed_ms,
                                        self_correct=self_correct)

    def _attempt_locked(self, conn, *, course_ids, item_id, user_answer, elapsed_ms=0, self_correct=None):
        """Caller owns the transaction for attempts, mistakes and mastery."""
        if type(item_id) is not int or item_id <= 0:
            raise LearningError("题目编号无效。")
        row = self.db.query_one(
            "SELECT i.*, s.course_id AS set_course, s.plan_id AS set_plan, s.source_ref AS set_source"
            " FROM practice_items i JOIN practice_sets s ON s.id = i.set_id WHERE i.id=?",
            (item_id,),
        )
        if row is None:
            raise LearningError(f"题目 {item_id} 不存在或已被删除。")
        course_id = int(row["set_course"])
        self._ensure_course(course_ids, course_id)

        item = practice_mod.PracticeItem(
            ordinal=int(row["ordinal"]),
            kind=str(row["kind"]),
            stem=str(row["stem"]),
            options=tuple(json.loads(row["options_json"] or "[]")),
            answer=str(row["answer"]),
            explanation=str(row["explanation"]),
            concept=str(row["concept"]),
        )
        answer = str(user_answer or "")
        if len(answer) > practice_mod.MAX_ANSWER_CHARS:
            raise LearningError(f"作答最多 {practice_mod.MAX_ANSWER_CHARS} 字。")
        if str(row["set_source"]).startswith("study:v1:") and item.kind == practice_mod.KIND_BLANK:
            # Course terms such as TCP/IP are literal, never alternative answers.
            verdict = practice_mod.Grade(answer.strip().casefold() == item.answer.casefold(), "exact")
        elif str(row["set_source"]).startswith("study:v1:") and item.kind==practice_mod.KIND_SHORT:
            if type(self_correct) is not bool:
                raise LearningError('主观题需要先核对评分。')
            verdict = practice_mod.Grade(self_correct, "self")
        else:
            verdict = practice_mod.grade(item, answer, self_correct=self_correct)

        concept = item.concept or item.stem[:40]
        stamp = _now()
        conn.execute(
            "INSERT INTO practice_attempts(item_id, user_answer, is_correct, elapsed_ms,"
            " created_at) VALUES (?,?,?,?,?)",
            (item_id, answer, 1 if verdict.correct else 0, max(0, int(elapsed_ms)), stamp),
        )
        mistake = self._record_mistake(conn,
            course_id=course_id, concept=concept, item_id=item_id,
            correct=verdict.correct, stamp=stamp,
        )
        mastery, review = self._refresh_mastery(conn, course_id=course_id, concept=concept, stamp=stamp)
        payload = {
            "item_id": item_id,
            "concept": concept,
            "correct": verdict.correct,
            "graded_by": verdict.graded_by,
            "stem": item.stem,
            "reference_answer": item.answer,
            "explanation": item.explanation,
            "matched": verdict.matched,
            "missing": verdict.missing,
            "note": verdict.note,
            "mastery": mastery.to_dict(),
            "next_review_at": review["next_review_at"],
            "interval_days": review["interval_days"],
        }
        if verdict.graded_by == "keyword":
            payload["note"] = (
                (verdict.note + " ").strip()
                + "简答题按要点覆盖自动判分，只能作为参考；漏掉的要点已在 missing 里列出。"
            )
        if mistake is not None:
            payload["mistake"] = mistake
        return payload

    # --------------------------------------------------------------- 读
    def overview(self, *, course_ids: Sequence[int], plan_id: int | None = None) -> dict[str, Any]:
        """路径 + 掌握度 + 错题 + 该复习什么。只读，供界面与模型决策用。"""
        if plan_id is None:
            row = self.db.query_one(
                "SELECT id FROM learning_plans WHERE course_id IN (%s)"
                " ORDER BY updated_at DESC, id DESC LIMIT 1"
                % _marks(course_ids),
                tuple(int(c) for c in course_ids),
            )
            if row is None:
                return {
                    "plan": None,
                    "plans": 0,
                    "mastery": [],
                    "mistakes": [],
                    "review": [],
                    "note": "这个空间还没有学习路径。可以先让 AI 按目标排一条。",
                }
            plan_id = int(row["id"])
        detail = self.detail(course_ids=course_ids, plan_id=int(plan_id))
        course_id = int(detail["course_id"])
        masteries = self._masteries(course_id)
        mistakes = [
            {
                "concept": str(r["concept"]),
                "wrong_count": int(r["wrong_count"]),
                "last_wrong_at": str(r["last_wrong_at"]),
                "resolved": bool(json.loads(r["meta_json"] or "{}").get("resolved_at")),
            }
            for r in self.db.query(
                "SELECT concept, wrong_count, last_wrong_at, meta_json FROM mistake_records"
                " WHERE course_id=? ORDER BY wrong_count DESC, last_wrong_at DESC LIMIT 10",
                (course_id,),
            )
        ]
        return {
            "plan": detail,
            "plans": int(
                self.db.scalar(
                    "SELECT COUNT(*) FROM learning_plans WHERE course_id=?", (course_id,)
                )
            ),
            "mastery": [m.to_dict() for m in masteries],
            "mistakes": mistakes,
            "review": curriculum.review_plan(masteries),
        }

    def detail(self, *, course_ids: Sequence[int], plan_id: int) -> dict[str, Any]:
        """一条路径的完整内容（含每步的 detail_json）。"""
        if type(plan_id) is not int or plan_id <= 0:
            raise LearningError("学习路径编号无效。")
        row = self.db.query_one("SELECT * FROM learning_plans WHERE id=?", (plan_id,))
        if row is None:
            raise LearningError(f"学习路径 {plan_id} 不存在。")
        self._ensure_course(course_ids, int(row["course_id"]))
        plan_json = json.loads(row["plan_json"] or "{}")
        steps = [
            {
                "step_id": int(s["id"]),
                "ordinal": int(s["ordinal"]),
                "kind": str(s["kind"]),
                "title": str(s["title"]),
                "target_concept": str(s["target_concept"]),
                "state": str(s["state"]),
                "detail": json.loads(s["detail_json"] or "{}"),
            }
            for s in self.db.query(
                "SELECT * FROM learning_steps WHERE plan_id=? ORDER BY ordinal", (plan_id,)
            )
        ]
        kind = str(row["source_kind"])
        return {
            "plan_id": int(row["id"]),
            "course_id": int(row["course_id"]),
            "goal": str(row["goal"]),
            "status": str(row["status"]),
            "source_kind": kind,
            "source_label": sources.SOURCE_LABEL.get(kind, kind),
            "concepts": list(plan_json.get("concepts") or []),
            "material_count": int(plan_json.get("material_count") or 0),
            "steps": steps,
            "next_step": curriculum.next_step(steps),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    # ------------------------------------------------------------- 内部：路径
    def _single_course(self, course_ids: Sequence[int]) -> int:
        ids = [int(c) for c in course_ids]
        if not ids:
            raise LearningError("当前对话没有绑定学习空间，无法创建学习路径。")
        if len(ids) > 1:
            raise LearningError("学习路径必须落在一个空间里，请先选定一个空间。")
        return ids[0]

    def _ensure_course(self, course_ids: Sequence[int], course_id: int) -> None:
        allowed = {int(c) for c in course_ids}
        if allowed and int(course_id) not in allowed:
            raise LearningError("这条学习记录不在本次授权范围内，已拒绝。")

    def _material_count(self, course_ids: Sequence[int]) -> int:
        ids = [int(c) for c in course_ids]
        if not ids:
            return 0
        return int(
            self.db.scalar(
                "SELECT COUNT(*) FROM documents WHERE course_id IN (%s)" % _marks(ids),
                tuple(ids),
            )
        )

    def _find_plan(self, course_id: int, goal: str) -> Any:
        return self.db.query_one(
            "SELECT * FROM learning_plans WHERE course_id=? AND goal=?"
            " AND status IN ('draft','active') ORDER BY id DESC LIMIT 1",
            (course_id, goal),
        )

    def _plan_for(
        self, *, course_ids: Sequence[int], plan_id: int | None, concept: str
    ) -> Any:
        """没有 plan_id 时开一条一次性的路径，让单概念学习也能落库。"""
        if plan_id is not None:
            row = self.db.query_one("SELECT * FROM learning_plans WHERE id=?", (int(plan_id),))
            if row is None:
                raise LearningError(f"学习路径 {plan_id} 不存在。")
            self._ensure_course(course_ids, int(row["course_id"]))
            return row

        course_id = self._single_course(course_ids)
        goal = f"学习：{concept}"
        existing = self._find_plan(course_id, goal)
        if existing is not None:
            return existing
        material_count = self._material_count(course_ids)
        kind = sources.SOURCE_MATERIAL if material_count else sources.SOURCE_MODEL
        stamp = _now()
        steps = curriculum.steps_for([concept])
        plan_json = {
            "goal": goal,
            "concepts": [concept],
            "source_kind": kind,
            "material_count": material_count,
            "step_count": len(steps),
        }
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO learning_plans(course_id, goal, source_kind, status, plan_json,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (course_id, goal, kind, "active", _dumps(plan_json), stamp, stamp),
            )
            new_id = int(cursor.lastrowid)
            self._insert_steps(conn, new_id, steps, stamp)
        return self.db.query_one("SELECT * FROM learning_plans WHERE id=?", (new_id,))

    def _insert_steps(self, conn: Any, plan_id: int, steps: Sequence[curriculum.PlanStep], stamp: str) -> None:
        for step in steps:
            conn.execute(
                "INSERT INTO learning_steps(plan_id, ordinal, kind, title, target_concept,"
                " state, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    plan_id,
                    step.ordinal,
                    step.kind,
                    step.title,
                    step.target_concept,
                    "pending",
                    "{}",
                    stamp,
                ),
            )

    def _attach_step(
        self,
        plan_id: int,
        *,
        kind: str,
        concept: str,
        detail: dict[str, Any],
        append_on_conflict: bool = False,
    ) -> dict[str, Any]:
        """把内容挂到路径里。

        优先复用同概念、同类型的既有步骤（路径里本来就排好了「讲-练」）。
        ``append_on_conflict=True`` 时，如果已有步骤的内容**不一样**，就追加一步
        而不是覆盖：同一个概念讲第二遍是「补充」，不是「改正」，
        把第一遍覆盖掉会丢掉用户已经看过的东西。

        追加时 ``ordinal`` 用 ``MAX+1``，靠 UNIQUE 约束 + 重试防并发撞号——
        两次工具调用同时追加同一条路径时，第二次会拿到 IntegrityError。
        """
        stamp = _now()
        payload = _dumps(detail)
        for _attempt in range(3):
            rows = self.db.query(
                "SELECT id, ordinal, title, detail_json FROM learning_steps"
                " WHERE plan_id=? AND kind=? AND target_concept=? ORDER BY ordinal",
                (plan_id, kind, concept),
            )
            # 路径里排好的那一步一开始是 pending、detail 为空。它不算「已有内容」，
            # 否则第一次讲解就会被判成「与已有内容不同」而多出一条补充步骤。
            filled = [row for row in rows if _has_detail(kind, _loads(row["detail_json"]))]
            supplement = False
            reuse = None
            if filled:
                if not append_on_conflict or _same_detail(
                    kind, _loads(filled[-1]["detail_json"]), detail
                ):
                    reuse = filled[-1]
                else:
                    supplement = True
            elif rows:
                reuse = rows[0]
            if reuse is not None:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE learning_steps SET state='done', detail_json=? WHERE id=?",
                        (payload, int(reuse["id"])),
                    )
                    conn.execute(
                        "UPDATE learning_plans SET updated_at=? WHERE id=?", (stamp, plan_id)
                    )
                return {
                    "step_id": int(reuse["id"]),
                    "ordinal": int(reuse["ordinal"]),
                    "kind": kind,
                    "title": str(reuse["title"]),
                    "state": "done",
                    "created": False,
                    "supplement": False,
                }
            ordinal = int(
                self.db.scalar(
                    "SELECT COALESCE(MAX(ordinal), 0) FROM learning_steps WHERE plan_id=?",
                    (plan_id,),
                )
            ) + 1
            if ordinal > curriculum.MAX_STEPS:
                raise LearningError(
                    f"这条路径已经有 {curriculum.MAX_STEPS} 步，请另起一条路径再继续。"
                )
            title = _step_title(kind, concept, supplement=supplement)
            try:
                with self.db.transaction() as conn:
                    cursor = conn.execute(
                        "INSERT INTO learning_steps(plan_id, ordinal, kind, title, target_concept,"
                        " state, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (plan_id, ordinal, kind, title, concept, "done", payload, stamp),
                    )
                    conn.execute(
                        "UPDATE learning_plans SET updated_at=? WHERE id=?", (stamp, plan_id)
                    )
                return {
                    "step_id": int(cursor.lastrowid),
                    "ordinal": ordinal,
                    "kind": kind,
                    "title": title,
                    "state": "done",
                    "created": True,
                    "supplement": supplement,
                }
            except sqlite3.IntegrityError:
                # 撞号了：另一个调用刚占了这个 ordinal。重算再来一次。
                continue
        raise LearningError("这条路径正在被同时修改，请稍后重试。")

    def _bump_source_kind(self, plan_id: int, kind: str) -> None:
        """路径的来源标识只升不降：出现过核过的原文引用，整条路径就算 material。"""
        row = self.db.query_one("SELECT source_kind FROM learning_plans WHERE id=?", (plan_id,))
        if row is None:
            return
        order = {sources.SOURCE_MODEL: 0, sources.SOURCE_EXTERNAL: 1, sources.SOURCE_MATERIAL: 2}
        current = str(row["source_kind"])
        if order.get(kind, 0) <= order.get(current, 0):
            return
        self.db.execute(
            "UPDATE learning_plans SET source_kind=? WHERE id=?", (kind, plan_id)
        )

    # ------------------------------------------------------------- 内部：练习
    def _prepare_items(
        self,
        *,
        course_ids: Sequence[int],
        concept: str,
        items: Sequence[dict[str, Any]] | None,
        count: int,
    ) -> tuple[list[practice_mod.PracticeItem], str]:
        if items:
            return practice_mod.build_items(list(items)), ""

        want = max(1, min(int(count), practice_mod.MAX_ITEMS))
        segments = self._material_segments(course_ids=course_ids, concept=concept, limit=want)
        if segments:
            built = practice_mod.cloze_items(segments, limit=want)
            if built:
                return built, "cloze"
        concepts = [concept] if concept else list(
            curriculum.split_concepts(
                str(self._goal_of(course_ids) or ""), limit=practice_mod.MAX_ITEMS
            )
        )
        return practice_mod.self_check_items(concepts), "self_check"

    def _goal_of(self, course_ids: Sequence[int]) -> str:
        ids = [int(c) for c in course_ids]
        if not ids:
            return ""
        row = self.db.query_one(
            "SELECT goal FROM learning_plans WHERE course_id IN (%s)"
            " ORDER BY updated_at DESC, id DESC LIMIT 1" % _marks(ids),
            tuple(ids),
        )
        return str(row["goal"]) if row is not None else ""

    def _material_segments(
        self, *, course_ids: Sequence[int], concept: str, limit: int
    ) -> list[tuple[str, str, int | None]]:
        """取包含该概念的原文句子，用来出挖空题。没有资料就返回空。"""
        term = str(concept or "").strip()
        ids = [int(c) for c in course_ids]
        if len(term) < 2 or not ids:
            return []
        rows = self.db.query(
            "SELECT content, page_no FROM chunks WHERE course_id IN (%s) AND content LIKE ?"
            " ORDER BY document_id, chunk_index LIMIT 200"
            % _marks(ids),
            tuple(ids) + (f"%{term}%",),
        )
        segments: list[tuple[str, str, int | None]] = []
        for row in rows:
            page = row["page_no"]
            segments.append(
                (term, str(row["content"] or ""), int(page) if isinstance(page, int) else None)
            )
            if len(segments) >= max(limit * 4, 8):
                break
        return segments

    def _find_practice_set(self, course_id: int, plan_id: int, title: str) -> Any:
        return self.db.query_one(
            "SELECT id FROM practice_sets WHERE course_id=? AND plan_id=? AND title=?"
            " ORDER BY id DESC LIMIT 1",
            (course_id, plan_id, title),
        )

    def _practice_payload(self, set_id: int, *, reused: bool, note: str) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT id, ordinal, kind, stem, options_json, concept FROM practice_items"
            " WHERE set_id=? ORDER BY ordinal",
            (set_id,),
        )
        items = [
            {
                "item_id": int(r["id"]),
                "ordinal": int(r["ordinal"]),
                "kind": str(r["kind"]),
                "kind_label": practice_mod.KIND_LABEL.get(str(r["kind"]), str(r["kind"])),
                "stem": str(r["stem"]),
                "options": json.loads(r["options_json"] or "[]"),
                "concept": str(r["concept"]),
            }
            for r in rows
        ]
        return {
            "set_id": set_id,
            "items": items,
            "count": len(items),
            "reused": reused,
            "note": note or "题目不含答案，作答时用 record_attempt 提交。",
        }

    # ------------------------------------------------------------- 内部：掌握
    def _record_mistake(
        self, conn, *, course_id: int, concept: str, item_id: int, correct: bool, stamp: str
    ) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT id, wrong_count, meta_json FROM mistake_records"
            " WHERE course_id=? AND concept=? ORDER BY id DESC LIMIT 1",
            (course_id, concept),
        )
        if correct:
            if row is None:
                return None
            meta = json.loads(row["meta_json"] or "{}")
            if meta.get("resolved_at"):
                return {"wrong_count": int(row["wrong_count"]), "resolved": True}
            meta["resolved_at"] = stamp
            conn.execute(
                "UPDATE mistake_records SET meta_json=? WHERE id=?",
                (_dumps(meta), int(row["id"])),
            )
            return {"wrong_count": int(row["wrong_count"]), "resolved": True}
        if row is None:
            conn.execute(
                "INSERT INTO mistake_records(course_id, concept, item_id, wrong_count,"
                " last_wrong_at, meta_json) VALUES (?,?,?,?,?,?)",
                (course_id, concept, item_id, 1, stamp, "{}"),
            )
            return {"wrong_count": 1, "resolved": False}
        meta = json.loads(row["meta_json"] or "{}")
        meta.pop("resolved_at", None)
        conn.execute(
            "UPDATE mistake_records SET meta_json=?, wrong_count=wrong_count+1, last_wrong_at=?, item_id=?"
            " WHERE id=?",
            (_dumps(meta), stamp, item_id, int(row["id"])),
        )
        return {"wrong_count": int(row["wrong_count"]) + 1, "resolved": False}

    def _refresh_mastery(
        self, conn, *, course_id: int, concept: str, stamp: str
    ) -> tuple[curriculum.Mastery, dict[str, Any]]:
        rows = self.db.query(
            "SELECT a.is_correct FROM practice_attempts a"
            " JOIN practice_items i ON i.id = a.item_id"
            " JOIN practice_sets s ON s.id = i.set_id"
            " WHERE s.course_id=? AND i.concept=? ORDER BY a.created_at, a.id",
            (course_id, concept),
        )
        results = [bool(int(r["is_correct"])) for r in rows]
        result = curriculum.mastery(concept, results)
        interval = curriculum.review_interval_days(streak=result.streak, score=result.score)
        due = _plus_days(interval)
        meta = {
            "streak": result.streak,
            "correct": result.correct,
            "wrong": result.wrong,
            "interval_days": interval,
            "next_review_at": due,
            "level": result.level,
        }
        conn.execute(
            "INSERT INTO mastery_snapshots(course_id, concept, score, evidence_count,"
            " computed_at, meta_json) VALUES (?,?,?,?,?,?)",
            (
                course_id,
                concept,
                round(result.score, _SCORE_DIGITS),
                result.evidence_count,
                stamp,
                _dumps(meta),
            ),
        )
        return result, {"next_review_at": due, "interval_days": interval}

    def _masteries(self, course_id: int) -> list[curriculum.Mastery]:
        """每个概念取最新一条快照。没有快照的概念不出现在这里。"""
        rows = self.db.query(
            "SELECT m.concept, m.score, m.evidence_count, m.meta_json FROM mastery_snapshots m"
            " WHERE m.course_id=? AND m.id = ("
            "   SELECT x.id FROM mastery_snapshots x WHERE x.course_id=m.course_id"
            "   AND x.concept=m.concept ORDER BY x.computed_at DESC, x.id DESC LIMIT 1)"
            " ORDER BY m.score, m.concept",
            (course_id,),
        )
        result: list[curriculum.Mastery] = []
        for row in rows:
            meta = json.loads(row["meta_json"] or "{}")
            result.append(
                curriculum.Mastery(
                    concept=str(row["concept"]),
                    score=float(row["score"]),
                    evidence_count=int(row["evidence_count"]),
                    correct=int(meta.get("correct") or 0),
                    wrong=int(meta.get("wrong") or 0),
                    streak=int(meta.get("streak") or 0),
                )
            )
        return result

    # ------------------------------------------------------------- 内部：成果
    def save_summary(
        self, *, course_ids: Sequence[int], plan_id: int, title: str = ""
    ) -> dict[str, Any]:
        """把一条路径的成果存成可读笔记（复用 ``ResearchNotes`` 的版本链）。

        笔记功能没启用时**不报错**：学习本身已经完成并落库了，
        存不出一份可读笔记不影响「这次学习发生过」这个事实。
        """
        detail = self.detail(course_ids=course_ids, plan_id=int(plan_id))
        body = _summary_text(detail)
        heading = title.strip() or f"学习成果：{detail['goal']}"[:150]
        if len(heading) < 2:
            raise LearningError("成果标题太短。")
        try:
            from luojia.research_notes import ResearchNotes

            notes = ResearchNotes(self.db)
            if not notes.ready():
                return {
                    "saved": False,
                    "reason": "笔记功能还没启用，学习记录已保存在学习路径里，但没能存成可读笔记。",
                    "plan_id": detail["plan_id"],
                }
            digest = hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]
            note_id = notes.create(
                request_key=f"p52-learn-{detail['plan_id']}-{digest}",
                title=heading,
                body=body,
                course_id=int(detail["course_id"]),
            )
        except LearningError:
            raise
        except Exception as exc:  # noqa: BLE001 - 笔记层异常不该把学习判成失败
            return {
                "saved": False,
                "reason": f"没能存成笔记：{exc}",
                "plan_id": detail["plan_id"],
            }
        return {
            "saved": True,
            "note_id": note_id,
            "plan_id": detail["plan_id"],
            "title": heading,
            "chars": len(body),
        }


# ------------------------------------------------------------------ 小工具


def _marks(values: Sequence[Any]) -> str:
    items = list(values)
    if not items:
        raise LearningError("缺少课程范围。")
    return ",".join("?" * len(items))


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loads(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _has_detail(kind: str, detail: dict[str, Any]) -> bool:
    """这一步是否真的有内容。``pending`` 步骤的 ``detail_json`` 是 ``'{}'``。"""
    if kind == "explain":
        return bool(str(detail.get("body") or "").strip())
    return detail.get("set_id") is not None


def _same_detail(kind: str, existing: dict[str, Any], detail: dict[str, Any]) -> bool:
    """已有内容与这次要写的是不是同一份。

    只比「真正标识内容」的那个字段：讲解比正文，练习比套题 id。
    比整个 dict 会因为来源列表顺序之类的小差别判成「不同」，
    于是同一段讲解被当成补充存两遍。
    """
    if kind == "explain":
        return str(existing.get("body") or "") == str(detail.get("body") or "")
    return existing.get("set_id") == detail.get("set_id")


def _step_title(kind: str, concept: str, *, supplement: bool = False) -> str:
    if kind == "explain":
        return f"补充：{concept}" if supplement else f"先弄清：{concept}"
    if kind == "practice":
        return f"练一练：{concept}"
    return f"回顾：{concept}"


def _now() -> str:
    from luojia.taskruntime.store import now_text

    return now_text()


def _plus_days(days: float) -> str:
    moment = datetime.now(timezone.utc) + timedelta(days=float(days))
    return moment.isoformat(timespec="seconds")


def _summary_text(detail: dict[str, Any]) -> str:
    """把路径渲染成一段可读的成果文本。不写 Markdown 表格，用朴素分节。"""
    lines: list[str] = []
    lines.append(f"学习目标：{detail['goal']}")
    lines.append(f"知识来源：{detail['source_label']}")
    concepts = detail.get("concepts") or []
    if concepts:
        lines.append("涉及概念：" + "、".join(str(c) for c in concepts))
    lines.append("")
    for step in detail.get("steps") or []:
        body = (step.get("detail") or {}).get("body")
        header = f"{step['ordinal']}. {step['title']}（{step['state']}）"
        lines.append(header)
        if body:
            lines.append(str(body))
            kind = (step.get("detail") or {}).get("source_kind", "")
            label = sources.SOURCE_LABEL.get(str(kind), "")
            if label:
                lines.append(f"— 来源：{label}")
        lines.append("")
    return "\n".join(lines).strip()


__all__ = [
    "LearningService",
    "LearningError",
    "MAX_BODY_CHARS",
    "MIN_BODY_CHARS",
    "DEFAULT_ITEM_COUNT",
]
