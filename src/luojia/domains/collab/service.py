"""Collab 领域（Phase 5.2 G6）：跨域成果的收口与查看。

## 这个域为什么存在

G3~G5 的四个域各自会落库，但「一次任务跨了四个域」这件事没有任何地方记录。
用户看到的是一堆分散的产物：一条学习路径、一套练习、一个研究项目、一条笔记，
彼此之间没有关系，也没有一句话说清它们属于同一次工作。

本域只做两件事：**收口**（把跨域产物登记成一份成果）与**查看**（按域分组列出）。

## 零 DDL：复用 ``research_projects`` 作成果容器

用户 2026-12-10 批准的 DDL 包是 11 张表 + 2 个可空列，**不多不少**。
G6 要存一份「成果清单」，但再建第 12 张表就越界了。所以复用
``research_projects``：它本来就是「一次研究的容器」（标题 + 问题 + 状态 + JSON 元数据），
成果包需要的字段它全有，只差一个标记。标记写进 ``meta_json["collab"]``：

* 成果包行 ``status='done'`` —— ``open_project`` 只在 ``open/active`` 里找复用对象，
  所以它永远不会被当成「同一问题的旧项目」捡走；
* ``ResearchService.projects()`` 反过来把带 ``collab`` 标记的行**排除**，
  两个视图各看各的，同一张表不打架。

代价是过滤要在 Python 侧做（``meta_json`` 上没有索引）。这个代价可接受：
成果包是「一次任务一条」，一个人的库里不会有几万条；而多建一张表的代价是
一次越界的结构变更。

## 收口的四条硬规矩

1. **≥3 个域**（:data:`luojia.domain_catalog.MIN_DOMAINS`）。两个域叫「顺手一起做了」，
   三个域才叫跨模块协同；
2. **每条成果都要能在库里核到**。核不到就整份作废，不降级、不跳过——
   与 G4「引用不得放宽」同一条：一旦允许跳过，清单就成了模型的自述；
3. **域由种类决定，不由模型声明**。模型只能写 ``kind``，写不出 ``domain``；
4. **成果要落在授权范围里**。跨到别的空间去的产物一律拒收。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from luojia.domain_catalog import (
    DOMAINS,
    DOMAIN_LABEL,
    KIND_DOMAIN,
    KIND_LABEL,
    MAX_ARTIFACTS,
    MIN_DOMAINS,
)

#: 成果标记键。``research_projects.meta_json`` 里有这个键的行就是成果包。
OUTCOME_KEY = "collab"

#: 成果包的 ``status``。刻意不用 ``open``/``active``：那两个值会被
#: ``ResearchService.open_project`` 当成「同一问题可复用」的候选。
OUTCOME_STATUS = "done"

#: 标题与摘要的长度上下限
MIN_TITLE_CHARS = 2
MAX_TITLE_CHARS = 160
MIN_SUMMARY_CHARS = 10
MAX_SUMMARY_CHARS = 4000

#: 种类 → (表, 主键列)。**ref 只能在这张表里核**，别的表一律不认。
KIND_TABLE: dict[str, tuple[str, str]] = {
    "document": ("documents", "id"),
    "plan": ("learning_plans", "id"),
    "step": ("learning_steps", "id"),
    "practice": ("practice_sets", "id"),
    "project": ("research_projects", "id"),
    "note": ("research_note_versions", "note_id"),
    "relation": ("knowledge_relation_versions", "relation_id"),
}


class CollabError(RuntimeError):
    """可以直接展示给用户的业务错误。不含路径、SQL、堆栈。"""


class CollabService:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------------ 收口
    def save_outcome(
        self,
        *,
        course_ids: Sequence[int],
        title: str,
        summary: str,
        artifacts: Sequence[Mapping[str, Any]],
        project_id: int | None = None,
    ) -> dict[str, Any]:
        """把一次跨域工作的产物登记成一份成果。

        参数：
        * ``title`` 概括这次任务，``summary`` 说明做出了什么、哪部分有依据；
        * ``artifacts``：``[{kind, ref, title}]``，每条都会被核；
        * ``project_id``：给了就挂到那个研究项目上，不给就新建一个成果包。
        """
        heading = str(title or "").strip()
        if not MIN_TITLE_CHARS <= len(heading) <= MAX_TITLE_CHARS:
            raise CollabError(
                f"成果标题需要 {MIN_TITLE_CHARS}~{MAX_TITLE_CHARS} 字，请概括这次任务。"
            )
        text = str(summary or "").strip()
        if not MIN_SUMMARY_CHARS <= len(text) <= MAX_SUMMARY_CHARS:
            raise CollabError(
                f"成果说明需要 {MIN_SUMMARY_CHARS}~{MAX_SUMMARY_CHARS} 字，"
                "请写清做出了什么、哪些有资料依据、哪些是你的推断。"
            )
        allowed = [int(c) for c in course_ids]
        if not allowed:
            raise CollabError("当前对话没有绑定学习空间，无法收口成果。")

        items = self._parse_artifacts(artifacts)
        domains = _ordered_domains(items)
        if len(domains) < MIN_DOMAINS:
            covered = "、".join(DOMAIN_LABEL.get(name, name) for name in domains) or "（无）"
            raise CollabError(
                f"这次成果只覆盖了 {len(domains)} 个域（{covered}）。"
                f"跨模块成果至少要 {MIN_DOMAINS} 个域：请把这次真正用到的域"
                "（空间资料 / 知识发现 / 智能学习 / 研究工作台）里可保存的产物都列出来；"
                "如果这次本来就不足三个域，就不要收口，直接把结果讲清楚。"
            )

        # Serialize verify/dedupe/write across connections and roll back as one unit.
        if self.db.conn.in_transaction:
            raise CollabError("请等待当前数据库操作结束后再保存成果。")
        with self.db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            verified = [self._verify(item, allowed) for item in items]
            target_course = self._single_course(allowed, verified)
            if project_id is not None:
                row = self._project_row([target_course], int(project_id))
                outcome_id = int(row["id"])
                try:
                    meta = json.loads(row['meta_json'] or '{}')
                except (TypeError, ValueError):
                    raise CollabError('研究项目元数据已损坏，未改写记录。') from None
                if not isinstance(meta, dict):
                    raise CollabError('研究项目元数据格式无效，未改写记录。')
                mark = meta.get(OUTCOME_KEY)
                if mark is not None:
                    if (not isinstance(mark, dict) or mark.get("title") != heading
                            or mark.get("fingerprint") != _fingerprint(text, items)):
                        raise CollabError("该项目已有不同的成果清单，不能自动覆盖。请另存一份成果。")
                    return self._payload(row, verified, domains, reused=True)
                meta[OUTCOME_KEY] = _manifest(heading, text, verified, domains, container=False)
                conn.execute("UPDATE research_projects SET meta_json=?,updated_at=? WHERE id=?",
                             (_dumps(meta), _now(), outcome_id))
                row = self._project_row([target_course], outcome_id)
            else:
                row = self._find_outcome([target_course], heading, text, items)
                if row is not None:
                    return self._payload(row, verified, domains, reused=True)
                stamp = _now()
                meta = {"question": text[:400], OUTCOME_KEY:
                        _manifest(heading, text, verified, domains, container=True)}
                cursor = conn.execute(
                    "INSERT INTO research_projects(course_id,title,question,status,meta_json,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (target_course, heading, text[:400], OUTCOME_STATUS, _dumps(meta), stamp, stamp))
                row = self._project_row([target_course], int(cursor.lastrowid))
            return self._payload(row, verified, domains, reused=False)

    def _parse_artifacts(
        self, raw: Sequence[Mapping[str, Any]] | None
    ) -> list[dict[str, Any]]:
        batch = list(raw or ())
        if not batch:
            raise CollabError("成果清单是空的：请至少在 artifacts 里列一条产出。")
        if len(batch) > MAX_ARTIFACTS:
            raise CollabError(f"成果清单最多 {MAX_ARTIFACTS} 条，当前 {len(batch)} 条。")
        items: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for index, entry in enumerate(batch, start=1):
            if not isinstance(entry, Mapping):
                raise CollabError(f"第 {index} 条成果格式无效：必须是对象。")
            kind = str(entry.get("kind") or "").strip()
            if kind not in KIND_TABLE:
                raise CollabError(
                    f"第 {index} 条成果的种类「{kind}」不认识。"
                    "可用种类：" + "、".join(sorted(KIND_TABLE))
                )
            ref = str(entry.get("ref") or "").strip()
            if not ref or len(ref) > 64:
                raise CollabError(f"第 {index} 条成果缺少有效的 ref（那条产出的编号）。")
            key = (kind, ref)
            if key in seen:
                continue  # 重复条目静默合并：同一份资料既移动又打标签是常见情形
            seen.add(key)
            items.append(
                {
                    "kind": kind,
                    "ref": ref,
                    "title": str(entry.get("title") or "").strip()[:80],
                }
            )
        return items

    # --------------------------------------------------------------- 引用核验
    def _verify(self, item: Mapping[str, Any], allowed: Sequence[int]) -> dict[str, Any]:
        """核一条成果：库里有这行、且落在授权范围内。核不过就整份作废。"""
        kind = str(item["kind"])
        ref = str(item["ref"])
        table, column = KIND_TABLE[kind]
        row = self.db.query_one(
            f"SELECT * FROM {table} WHERE {column}=?" +
            (" ORDER BY revision DESC LIMIT 1" if kind in ("note", "relation") else ""), self._params(kind, ref)
        )
        if row is None:
            raise CollabError(
                f"成果里的{_kind_label(kind)} #{ref} 在库里找不到。"
                "请照抄工具返回的编号，不要自己编，也不要拿别的工具的结果凑数。"
            )
        course_id = self._course_of(kind, row)
        if course_id is None or int(course_id) not in {int(c) for c in allowed}:
            raise CollabError(
                f"成果里的{_kind_label(kind)} #{ref} 不在本次授权范围内，已拒绝。"
            )
        return {
            "kind": kind,
            "kind_label": _kind_label(kind),
            "domain": KIND_DOMAIN[kind],
            "domain_label": DOMAIN_LABEL.get(KIND_DOMAIN[kind], KIND_DOMAIN[kind]),
            "ref": ref,
            "title": str(item.get("title") or "")[:80],
            "course_id": course_id,
        }

    def _params(self, kind: str, ref: str) -> tuple[Any, ...]:
        """按种类把 ref 转成查询参数。

        ``id`` 类主键是整数，``note`` / ``relation`` 是字符串——
        这里必须显式转换：SQLite 会拿 ``'3'`` 去和整数列比较而静默不匹配，
        于是「明明存在」被判成「找不到」（这条在 G5 的教训里已经出现过一次）。
        """
        if kind in ("note", "relation"):
            return (ref,)
        try:
            value = int(ref)
        except (TypeError, ValueError):
            raise CollabError(
                f"成果里的{_kind_label(kind)}编号「{ref}」不是数字，已拒绝。"
            ) from None
        if value <= 0:
            raise CollabError(f"成果里的{_kind_label(kind)}编号必须是正整数。")
        return (value,)

    def _course_of(self, kind: str, row: Any) -> int | None:
        """把一行成果归到空间。归不出来的返回 ``None``（核验时拒绝）。"""
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        if "course_id" in keys and kind != "note":
            value = row["course_id"]
            return int(value) if isinstance(value, int) else None
        if kind == "step":
            plan = self.db.query_one(
                "SELECT course_id FROM learning_plans WHERE id=?", (int(row["plan_id"]),)
            )
            return int(plan["course_id"]) if plan is not None else None
        if kind == "note":
            catalog = self.db.query_one(
                "SELECT course_id FROM research_note_catalog WHERE note_id=?",
                (str(row["note_id"]),),
            )
            if catalog is None or not isinstance(catalog["course_id"], int):
                return None
            return int(catalog["course_id"])
        if kind == "relation":
            return self._relation_course(row)
        return None

    def _relation_course(self, row: Any) -> int | None:
        """联系版本本身没有 course_id，从 payload 两侧的资料反推。

        两侧必须都落在同一个空间里，且都在授权范围内——否则就等于通过一条
        跨空间联系把别的空间的资料「带进」这份成果。
        """
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            raise CollabError("这条知识联系的记录已损坏，无法核对。") from None
        sides = payload.get("sides") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and payload.get('status') != 'active':
            raise CollabError('这条知识联系不再有效，不能收进成果。')
        if not isinstance(sides, list) or not sides:
            raise CollabError("这条知识联系没有可核对的双方原文，不能收进成果。")
        ids: list[int] = []
        for side in sides:
            document = side.get("document") if isinstance(side, dict) else None
            value = document.get("id") if isinstance(document, dict) else None
            if not isinstance(value, int):
                raise CollabError("这条知识联系缺少资料编号，不能收进成果。")
            ids.append(int(value))
        rows = self.db.query(
            "SELECT course_id FROM documents WHERE id IN (%s)"
            % ",".join("?" * len(set(ids))),
            tuple(sorted(set(ids))),
        )
        if len(rows) != len(set(ids)):
            raise CollabError("这条知识联系引用的资料已不存在，不能收进成果。")
        courses = {int(item["course_id"]) for item in rows}
        if len(courses) != 1:
            raise CollabError("这条知识联系跨了多个空间，不能收进一份成果。")
        return courses.pop()

    # --------------------------------------------------------------- 落库细节
    def _project_row(self, allowed: Sequence[int], project_id: int) -> Any:
        if project_id <= 0:
            raise CollabError("研究项目编号无效。")
        row = self.db.query_one("SELECT * FROM research_projects WHERE id=?", (project_id,))
        if row is None:
            raise CollabError(f"研究项目 {project_id} 不存在。")
        if int(row["course_id"]) not in {int(c) for c in allowed}:
            raise CollabError("这个研究项目不在本次授权范围内，已拒绝。")
        return row

    def _find_outcome(
        self,
        allowed: Sequence[int],
        title: str,
        summary: str,
        items: Sequence[Mapping[str, Any]],
    ) -> Any:
        """同一份成果重复提交时复用原行，不刷出第二条。

        判据是「标题 + 清单」而不是标题：标题容易撞（「算法复习」可以有很多次）。
        """
        digest = _fingerprint(summary, items)
        rows = self.db.query(
            "SELECT * FROM research_projects WHERE course_id IN (%s) AND status=?"
            " ORDER BY id DESC" % ",".join("?" * len(allowed)),
            tuple(int(c) for c in allowed) + (OUTCOME_STATUS,),
        )
        for row in rows:
            mark = _meta(row).get(OUTCOME_KEY)
            if not isinstance(mark, dict) or mark.get("container") is not True:
                continue
            if str(row["title"]) != title:
                continue
            if str(mark.get("fingerprint") or "") == digest:
                return row
        return None

    def _single_course(
        self, allowed: Sequence[int], verified: Sequence[Mapping[str, Any]]
    ) -> int:
        """成果必须落在一个空间里。

        给定多个授权空间时，用成果本身的空间投票——所有条目都指向同一个空间
        才允许；指向多个空间说明这次工作跨了空间，应当分开收口。
        """
        ids = [int(c) for c in allowed]
        if len(ids) == 1:
            return ids[0]
        courses = {item["course_id"] for item in verified if item.get("course_id") is not None}
        if len(courses) == 1:
            only = courses.pop()
            if only in ids:
                return int(only)
        raise CollabError(
            "这份成果跨了多个空间，无法落在同一个空间里。请分别收口："
            "一次任务的成果要属于同一门课。"
        )

    # ------------------------------------------------------------------ 读
    def outcomes(self, *, course_ids: Sequence[int], limit: int = 10, offset: int = 0) -> dict[str, Any]:
        ids = [int(c) for c in course_ids]
        if not ids:
            raise CollabError("当前对话没有绑定学习空间。")
        if type(limit) is not int or not 1 <= limit <= 30 or type(offset) is not int or offset < 0:
            raise CollabError("成果列表的 limit 必须为 1~30，offset 必须为非负整数。")
        size = limit
        rows = self.db.query(
            "SELECT * FROM research_projects WHERE course_id IN (%s)"
            " ORDER BY updated_at DESC, id DESC" % ",".join("?" * len(ids)),
            tuple(ids),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            mark = _meta(row).get(OUTCOME_KEY)
            if not isinstance(mark, dict):
                continue
            items.append(_outcome_payload(row, mark))
        total = len(items)
        items = items[offset:offset + size]
        return {"total": total, "offset": offset, "has_more": offset + len(items) < total,
            "outcomes": items,
            "count": len(items),
            "note": (
                "这些是跨模块成果。要看某一份的完整清单，把它的 outcome_id 给 list_work_outcomes "
                "的 outcome_id 参数。"
                if items
                else "这个空间还没有跨模块成果。一次任务用到三个以上域时，可以让 AI 收口成一份。"
            ),
        }

    def outcome_detail(self, *, course_ids: Sequence[int], outcome_id: int) -> dict[str, Any]:
        row = self._project_row([int(c) for c in course_ids], int(outcome_id))
        mark = _meta(row).get(OUTCOME_KEY)
        if not isinstance(mark, dict):
            raise CollabError(
                "这个编号是一个研究项目，不是跨模块成果。"
                "研究项目请用 list_research_projects 查看。"
            )
        payload = _outcome_payload(row, mark)
        artifacts = []
        for item in payload["artifacts"]:
            entry = dict(item)
            try:
                self._verify(entry, [int(c) for c in course_ids])
                entry["available"] = True
            except CollabError:
                # Keep a historical identifier, never reveal newly out-of-scope metadata.
                entry = {"kind": entry.get("kind"), "ref": entry.get("ref"), "available": False}
            artifacts.append(entry)
        payload["artifacts"] = artifacts
        payload["missing"] = [item for item in artifacts if not item["available"]]
        if payload["missing"]:
            payload["note"] = (
                "有 "
                f"{len(payload['missing'])} 条产物已经被删除或替换（available=false）。"
                "这些是当时的记录，不是现在的状态——请如实告诉用户。"
            )
        return payload

    def _exists(self, kind: str, ref: str) -> bool:
        table, column = KIND_TABLE.get(str(kind), ("", ""))
        if not table:
            return False
        try:
            params = self._params(str(kind), str(ref))
        except CollabError:
            return False
        row = self.db.query_one(f"SELECT 1 AS ok FROM {table} WHERE {column}=?", params)
        return row is not None

    # --------------------------------------------------------------- 内部：出参
    def _payload(
        self,
        row: Any,
        verified: Sequence[Mapping[str, Any]],
        domains: Sequence[str],
        *,
        reused: bool,
    ) -> dict[str, Any]:
        return {
            "outcome_id": int(row["id"]),
            "course_id": int(row["course_id"]),
            "title": str(row["title"]),
            "domains": list(domains),
            "domain_labels": [DOMAIN_LABEL.get(name, name) for name in domains],
            "artifacts": [dict(item) for item in verified],
            "count": len(verified),
            "reused": reused,
            "note": (
                "这份成果已经存在，本次未改写记录。"
                if reused
                else "成果已收口。清单里每条都核过库，可以按编号找回；"
                "其中任何一条被删除后，再查看会标记 available=false。"
            ),
        }


# ------------------------------------------------------------------ 模块内小工具


def _kind_label(kind: str) -> str:
    return KIND_LABEL.get(str(kind), str(kind))


def _ordered_domains(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """按 ``DOMAINS`` 的展示顺序去重（不是按清单里出现的顺序）。"""
    present = {KIND_DOMAIN[str(item["kind"])] for item in items if item["kind"] in KIND_DOMAIN}
    return [name for name in DOMAINS if name in present]


def _manifest(
    title: str,
    summary: str,
    verified: Sequence[Mapping[str, Any]],
    domains: Sequence[str],
    *,
    container: bool,
) -> dict[str, Any]:
    return {
        "kind": "work_outcome",
        "container": bool(container),
        "title": title,
        "summary": summary,
        "domains": list(domains),
        "artifacts": [dict(item) for item in verified],
        "fingerprint": _fingerprint(summary, verified),
        "created_at": _now(),
    }


def _fingerprint(summary: str, items: Sequence[Mapping[str, Any]]) -> str:
    payload = {
        "summary": str(summary).strip(),
        "items": sorted(
            "%s:%s" % (str(item.get("kind")), str(item.get("ref"))) for item in items
        ),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _outcome_payload(row: Any, mark: Mapping[str, Any]) -> dict[str, Any]:
    domains = [str(item) for item in (mark.get("domains") or [])]
    artifacts = [dict(item) for item in (mark.get("artifacts") or []) if isinstance(item, dict)]
    return {
        "outcome_id": int(row["id"]),
        "course_id": int(row["course_id"]),
        "title": str(mark.get("title") or row["title"]),
        "summary": str(mark.get("summary") or ""),
        "container": bool(mark.get("container")),
        "domains": domains,
        "domain_labels": [DOMAIN_LABEL.get(name, name) for name in domains],
        "artifacts": artifacts,
        "count": len(artifacts),
        "created_at": str(mark.get("created_at") or row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "note": "",
    }


def _meta(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    try:
        value = json.loads(row["meta_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _now() -> str:
    from luojia.taskruntime.store import now_text

    return now_text()


__all__ = [
    "KIND_TABLE",
    "MAX_ARTIFACTS",
    "MAX_SUMMARY_CHARS",
    "MIN_SUMMARY_CHARS",
    "MIN_TITLE_CHARS",
    "OUTCOME_KEY",
    "OUTCOME_STATUS",
    "CollabError",
    "CollabService",
]
