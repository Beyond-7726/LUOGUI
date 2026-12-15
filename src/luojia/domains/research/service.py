"""L4 Research（研究工作台）领域 facade。

## 边界

* **不做授权判断**：``course_ids`` 是已算好的范围，本层只拒绝范围外的东西。
* **不生成研究内容**：综述正文、结论、缺口都由调用方（Agent）给，
  本层负责**核引用、分档、去重、落库、比版本**。
* **不调模型**：没有网络调用。

## 「有证据」与「AI 假设」为什么必须在库里分开存

``research_findings.evidence_status`` 是一个 CHECK 列，不是展示字段。
把两者混在一张自由文本里，界面就只能靠语气猜哪句是结论、哪句是猜测；
一旦猜错，用户会把「模型觉得」当成「资料写着」。分开存以后，
渲染时的排序、配色、导出时的标注全部有确定依据。

## 缺口发现为什么记「试过哪些检索词」

「资料里没有讲 X」是强断言。只留一句结论，事后没人能复核它当初到底
检索过什么。所以 ``Gap.searched`` 是必填项（在 ``missing`` 档下），
并且会真的在库里跑一遍、把命中的片段数记下来——
「检索过 0 条命中」和「检索过 8 条但都不相关」是两件不同的事。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from luojia.domains.learning import sources
from luojia.domains.research import bibliography, diff as diff_mod, findings as findings_mod

#: 研究项目里最多挂多少份资料
MAX_SOURCES = 30

#: 综述/对比正文的长度上限
MAX_BODY_CHARS = 12000
MIN_BODY_CHARS = 40

#: 「多资料综合」至少几份资料。1 份叫阅读，不叫综合。
MIN_DOCUMENTS = 2

#: 草稿保留：只留最新一份，旧的靠「保存成笔记」留档。
#: 留多份会让 ``meta_json`` 无限增长，而它的价值远低于版本链里的笔记。
DRAFT_KEEP = 1

#: 本功能写笔记时用的 ``request_key`` 前缀。它是「这条版本是谁写的」的唯一凭据，
#: 也是判断「能不能再改」的依据：最新版本不是这个前缀开头的，就不许 AI 覆盖。
_AI_REQUEST_PREFIX = "p52-research-"


class ResearchError(RuntimeError):
    """可以直接展示给用户的业务错误。不含路径、SQL、堆栈。"""


class ResearchService:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------- 研究项目
    def open_project(
        self,
        *,
        course_ids: Sequence[int],
        title: str,
        question: str,
        sources_in: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """建或取一个研究项目。同一空间里同一问题只留一个未结项的项目。"""
        heading = str(title or "").strip()
        question_text = str(question or "").strip()
        if not heading:
            raise ResearchError("请给研究项目起一个标题。")
        if len(heading) > 160:
            raise ResearchError("标题最多 160 字。")
        if len(question_text) < 4:
            raise ResearchError("请把研究问题写清楚（至少 4 个字）。")
        if len(question_text) > 400:
            raise ResearchError("研究问题最多 400 字。")
        course_id = self._single_course(course_ids)

        existing = self.db.query_one(
            "SELECT * FROM research_projects WHERE course_id=? AND question=?"
            " AND status IN ('open','active') ORDER BY id DESC LIMIT 1",
            (course_id, question_text),
        )
        if existing is not None:
            payload = self._project_payload(existing)
            payload["reused"] = True
            if sources_in:
                payload["sources"] = self.add_sources(
                    course_ids=course_ids, project_id=int(existing["id"]), items=list(sources_in)
                )["sources"]
            payload["note"] = "这个问题已经有一个研究项目，直接接着用。"
            return payload

        stamps = _now()
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO research_projects(course_id, title, question, status, meta_json,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (
                    course_id,
                    heading,
                    question_text,
                    "open",
                    _dumps({"question": question_text, "gaps": [], "draft": None, "notes": []}),
                    stamps,
                    stamps,
                ),
            )
            project_id = int(cursor.lastrowid)
        result = self.detail(course_ids=course_ids, project_id=project_id)
        if sources_in:
            result["sources"] = self.add_sources(
                course_ids=course_ids, project_id=project_id, items=list(sources_in)
            )["sources"]
        result["reused"] = False
        return result

    def add_sources(
        self,
        *,
        course_ids: Sequence[int],
        project_id: int,
        items: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """给项目挂资料 + 文献元数据。元数据只校验格式，不核内容真伪。"""
        project = self._project_row(course_ids, project_id)
        batch = list(items or ())
        if not batch:
            raise ResearchError("请至少给一份资料。")
        total = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM research_project_sources WHERE project_id=?", (project_id,)
            )
        )
        if total + len(batch) > MAX_SOURCES:
            raise ResearchError(f"一个研究项目最多挂 {MAX_SOURCES} 份资料。")

        prepared: list[tuple[int, str, bibliography.SourceMetadata]] = []
        for index, raw in enumerate(batch, start=1):
            if not isinstance(raw, Mapping):
                raise ResearchError(f"第 {index} 份资料格式无效：必须是对象。")
            document_id = raw.get("document_id")
            if type(document_id) is not int or document_id <= 0:
                raise ResearchError(f"第 {index} 份资料缺少 document_id。")
            role = str(raw.get("role") or "source").strip()[:40]
            try:
                metadata = bibliography.parse(
                    raw.get("metadata"), origin=str(raw.get("origin") or "")
                )
            except bibliography.BibliographyError as exc:
                raise ResearchError(f"第 {index} 份资料的元数据有误：{exc}") from exc
            prepared.append((document_id, role, metadata))

        self._ensure_documents(course_ids, [item[0] for item in prepared])
        stamp = _now()
        with self.db.transaction() as conn:
            for document_id, role, metadata in prepared:
                conn.execute(
                    "INSERT INTO research_project_sources(project_id, document_id, role, meta_json)"
                    " VALUES (?,?,?,?) ON CONFLICT(project_id, document_id) DO UPDATE SET"
                    " role=excluded.role, meta_json=excluded.meta_json",
                    (project_id, document_id, role, _dumps(metadata.to_dict())),
                )
            conn.execute(
                "UPDATE research_projects SET status='active', updated_at=? WHERE id=?",
                (stamp, project_id),
            )
        return {
            "project_id": int(project["id"]),
            "sources": self._source_list(project_id),
            "note": "文献元数据只做了格式校验，没有核实真伪；界面会标「未核实」。",
        }

    # ------------------------------------------------------------- 多资料综合
    def summarize(
        self,
        *,
        course_ids: Sequence[int],
        question: str,
        document_ids: Sequence[int],
        body: str,
        findings: Sequence[Mapping[str, Any]] | None = None,
        gaps: Sequence[Mapping[str, Any]] | None = None,
        project_id: int | None = None,
        title: str = "",
    ) -> dict[str, Any]:
        """多份资料的综合综述：核引用 → 分档 → 落库 → 存草稿。"""
        ids = self._clean_ids(document_ids)
        if len(ids) < MIN_DOCUMENTS:
            raise ResearchError(
                f"综合至少要 {MIN_DOCUMENTS} 份资料（现在 {len(ids)} 份）。"
                "只有一份时请直接用资料问答，不需要走综合。"
            )
        text = str(body or "").strip()
        if not MIN_BODY_CHARS <= len(text) <= MAX_BODY_CHARS:
            raise ResearchError(
                f"综述正文需要 {MIN_BODY_CHARS}~{MAX_BODY_CHARS} 字，当前 {len(text)} 字。"
            )
        project = self._project_for(
            course_ids=course_ids,
            project_id=project_id,
            title=title,
            question=question,
        )
        pid = int(project["id"])
        self._ensure_documents(course_ids, ids)
        self._attach_sources(pid, ids)

        parsed, counts = self._store_findings(pid, findings)
        stored_gaps = self._store_gaps(pid, gaps)
        self._store_draft(
            pid,
            kind="summary",
            body=text,
            document_ids=ids,
            counts=counts,
        )
        gaps_detail = self._probe_gaps(course_ids=course_ids, gaps=stored_gaps)
        return {
            "project_id": pid,
            "kind": "summary",
            "document_ids": ids,
            "findings": [item.to_dict() for item in parsed],
            "counts": counts,
            "gaps": gaps_detail,
            "chars": len(text),
            "note": (
                "综述已存为草稿，可以用 save_research_note 存成可读成果。"
                "「有资料依据」的结论都带了可回溯引用；标成假设的没有。"
            ),
        }

    def compare(
        self,
        *,
        course_ids: Sequence[int],
        question: str,
        sides: Sequence[Mapping[str, Any]],
        body: str = "",
        findings: Sequence[Mapping[str, Any]] | None = None,
        gaps: Sequence[Mapping[str, Any]] | None = None,
        project_id: int | None = None,
        title: str = "",
    ) -> dict[str, Any]:
        """多份资料对同一问题的对比。每份资料要写它在说哪一面。"""
        batch = list(sides or ())
        if len(batch) < MIN_DOCUMENTS:
            raise ResearchError(
                f"对比至少要 {MIN_DOCUMENTS} 份资料（现在 {len(batch)} 份）。"
            )
        ids: list[int] = []
        positions: list[dict[str, Any]] = []
        for index, raw in enumerate(batch, start=1):
            if not isinstance(raw, Mapping):
                raise ResearchError(f"第 {index} 份对照资料格式无效：必须是对象。")
            document_id = raw.get("document_id")
            if type(document_id) is not int or document_id <= 0:
                raise ResearchError(f"第 {index} 份对照资料缺少 document_id。")
            point = str(raw.get("point") or "").strip()
            if len(point) < 4:
                raise ResearchError(
                    f"第 {index} 份对照资料要写清「它在这一问题上说了什么」（至少 4 字）。"
                )
            ids.append(document_id)
            positions.append({"document_id": document_id, "point": point[:800]})
        ids = self._clean_ids(ids)

        project = self._project_for(
            course_ids=course_ids,
            project_id=project_id,
            title=title or f"对比：{question[:40]}",
            question=question,
        )
        pid = int(project["id"])
        self._ensure_documents(course_ids, ids)
        self._attach_sources(pid, ids)

        parsed, counts = self._store_findings(pid, findings)
        stored_gaps = self._store_gaps(pid, gaps)
        body_text = str(body or "").strip()
        if body_text and not MIN_BODY_CHARS <= len(body_text) <= MAX_BODY_CHARS:
            raise ResearchError(
                f"对比正文需要 {MIN_BODY_CHARS}~{MAX_BODY_CHARS} 字（或不给）。"
            )
        if body_text:
            self._store_draft(pid, kind="comparison", body=body_text, document_ids=ids,
                              counts=counts)
        self._merge_positions(pid, positions)
        gaps_detail = self._probe_gaps(course_ids=course_ids, gaps=stored_gaps)
        return {
            "project_id": pid,
            "kind": "comparison",
            "document_ids": ids,
            "positions": positions,
            "findings": [item.to_dict() for item in parsed],
            "counts": counts,
            "gaps": gaps_detail,
            "note": (
                "对比记下了每份资料的立场，但**不代表它们都对**："
                "分歧点请对照引用原文自行判断。"
            ),
        }

    # --------------------------------------------------------------- 成果保存
    def save_note(
        self,
        *,
        course_ids: Sequence[int],
        project_id: int,
        title: str,
        body: str = "",
        revise_note_id: str = "",
    ) -> dict[str, Any]:
        """把成果存成笔记。**只增不改**：修订会新增一个版本，不覆盖用户笔记。"""
        project = self._project_row(course_ids, project_id)
        notes = self._notes()
        heading = str(title or "").strip() or str(project["title"])
        if len(heading) < 2 or len(heading) > 160:
            raise ResearchError("标题需要 2~160 字。")
        text = str(body or "").strip() or self._draft_body(project_id)
        if not text:
            raise ResearchError(
                "没有可保存的正文：请先调用 summarize_documents 或 compare_sources 生成草稿，"
                "或直接把正文传进来。"
            )
        if len(text) > 100000:
            raise ResearchError("成果正文最多 10 万字。")

        note_id = str(revise_note_id or "").strip()
        if note_id:
            return self._revise(notes=notes, note_id=note_id, heading=heading, body=text,
                                project=project)
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        try:
            created = notes.create(
                request_key=f"{_AI_REQUEST_PREFIX}{int(project['id'])}-{digest}",
                title=heading,
                body=text,
                course_id=int(project["course_id"]),
            )
        except ValueError as exc:
            raise ResearchError(f"没能存成笔记：{exc}") from exc
        self._link_note(int(project["id"]), created)
        return {
            "saved": True,
            "note_id": created,
            "revision": 1,
            "project_id": int(project["id"]),
            "title": heading,
            "chars": len(text),
            "changed": None,
            "note": "已存成新笔记。之后再保存会新增版本，旧版本不会被改写。",
        }

    def _revise(
        self, *, notes: Any, note_id: str, heading: str, body: str, project: Any
    ) -> dict[str, Any]:
        try:
            current = notes.get(note_id)
            catalog = notes.organization(note_id)
        except (ValueError, KeyError) as exc:
            raise ResearchError(f"没找到要修订的笔记：{exc}") from exc
        allowed = {int(c) for c in (project["course_id"],)}
        if catalog.get("course_id") is not None and int(catalog["course_id"]) not in allowed:
            raise ResearchError("这条笔记属于别的空间，不能在这里修订。")

        # 两条硬边界，都靠**数据**判，不靠 content_kind 猜。
        #
        # 为什么不靠 content_kind：``ResearchNotes.create`` 存出来的笔记
        # 也叫 ``manual_note``，与用户在手写页面创建的一模一样；用户改过之后
        # 仍然是 ``manual_note``。用 kind 判只会有两种结果——要么挡不住用户编辑，
        # 要么挡住 AI 改自己的笔记。
        linked = {str(item) for item in (_loads(project["meta_json"]).get("notes") or [])}
        if note_id not in linked:
            raise ResearchError(
                "这条笔记不是本研究项目保存的成果，AI 不能改写它。"
                "请另存为新笔记，让用户自己决定要不要合并。"
            )
        last_key = self._last_request_key(note_id)
        if not last_key.startswith(_AI_REQUEST_PREFIX):
            raise ResearchError(
                "这条笔记的最新版本不是本功能写的（很可能有用户自己的编辑），"
                "AI 不能覆盖。请另存为新笔记，让用户自己决定怎么合并。"
            )

        previous = str(current.get("body") or "")
        change = diff_mod.compare(previous, body)
        digest = hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]
        try:
            revision_id = notes.revise(
                note_id,
                expected_revision_id=current["revision_id"],
                request_key=f"{_AI_REQUEST_PREFIX}{int(project['id'])}-{note_id}-{digest}",
                title=heading,
                body=body,
            )
        except ValueError as exc:
            raise ResearchError(f"没能保存新版本：{exc}") from exc
        latest = notes.get(note_id)
        return {
            "saved": True,
            "note_id": note_id,
            "revision_id": revision_id,
            "revision": int(latest.get("revision") or 0),
            "project_id": int(project["id"]),
            "title": heading,
            "chars": len(body),
            "changed": change.to_dict(),
            "note": "已新增一个版本，上一版仍然完整保留。",
        }

    def _last_request_key(self, note_id: str) -> str:
        row = self.db.query_one(
            "SELECT request_key FROM research_note_versions WHERE note_id=?"
            " ORDER BY revision DESC LIMIT 1",
            (note_id,),
        )
        return str(row["request_key"]) if row is not None else ""

    def compare_versions(
        self, *, course_ids: Sequence[int], note_id: str, left: int | None = None,
        right: int | None = None
    ) -> dict[str, Any]:
        """比两个版本。不给版本号时比最近两版。"""
        notes = self._notes()
        try:
            history = notes.versions(note_id)
        except (ValueError, KeyError) as exc:
            raise ResearchError(f"读不到这条笔记的历史版本：{exc}") from exc
        if not history:
            raise ResearchError("这条笔记还没有任何版本。")
        catalog = notes.organization(note_id)
        allowed = {int(c) for c in course_ids}
        if allowed and catalog.get("course_id") is not None:
            if int(catalog["course_id"]) not in allowed:
                raise ResearchError("这条笔记不在本次授权范围内。")
        ordered = sorted(history, key=lambda item: int(item["revision"]))
        old = self._pick(ordered, left, fallback=0)
        new = self._pick(ordered, right, fallback=len(ordered) - 1)
        if old is None or new is None:
            raise ResearchError("指定的版本不存在。")
        if int(old["revision"]) == int(new["revision"]):
            if len(ordered) < 2:
                raise ResearchError("只有一版，没有可比的对象。")
            raise ResearchError("两次给的是同一个版本，请换一个版本号。")
        change = diff_mod.compare(str(old.get("body") or ""), str(new.get("body") or ""))
        return {
            "note_id": note_id,
            "title": str(old.get("payload", {}).get("title") or ""),
            "left": {"revision": int(old["revision"]), "created_at":
                     str(old.get("payload", {}).get("created_at") or "")},
            "right": {"revision": int(new["revision"]), "created_at":
                      str(new.get("payload", {}).get("created_at") or "")},
            "change": change.to_dict(),
        }

    @staticmethod
    def _pick(ordered: Sequence[dict[str, Any]], revision: int | None, *, fallback: int) -> Any:
        if revision is None:
            return ordered[fallback] if ordered else None
        for item in ordered:
            if int(item["revision"]) == int(revision):
                return item
        return None

    # ------------------------------------------------------------------ 读
    def projects(self, *, course_ids: Sequence[int], limit: int = 10) -> dict[str, Any]:
        """项目列表 + 每个项目的成果与可复用提示。

        **排除跨模块成果包**（G6）：成果包复用 ``research_projects`` 存清单，
        但它不是「一个研究项目」——把它列在这里，用户会看到一条没有资料、
        没有结论、点进去只有编号的「项目」。过滤条件就是那个 ``collab`` 标记，
        只在 ``container=True`` 时排除：挂在真项目上的成果仍然属于项目。
        """
        from luojia.domains.collab.service import OUTCOME_KEY

        ids = [int(c) for c in course_ids]
        if not ids:
            raise ResearchError("当前对话没有绑定学习空间。")
        rows = self.db.query(
            "SELECT * FROM research_projects WHERE course_id IN (%s)"
            " ORDER BY updated_at DESC, id DESC LIMIT ?" % _marks(ids),
            tuple(ids) + (max(1, min(int(limit), 30)) * 4,),
        )
        rows = [
            row
            for row in rows
            if not (_loads(row["meta_json"]).get(OUTCOME_KEY) or {}).get("container")
        ][: max(1, min(int(limit), 30))]
        if not rows:
            return {
                "projects": [],
                "count": 0,
                "note": "这个空间还没有研究项目。可以用一个具体问题开一个。",
            }
        items = []
        for row in rows:
            payload = self._project_payload(row)
            payload["sources"] = self._source_list(int(row["id"]))
            payload["notes"] = self._notes_of(int(row["id"]), payload)
            items.append(payload)
        return {
            "projects": items,
            "count": len(items),
            "note": (
                "要接着做某个项目，把它的 project_id 传给 summarize_documents / compare_sources；"
                "要复用某个成果，把 note_id 传给 save_research_note（会新增版本，不覆盖旧的）。"
            ),
        }

    def detail(self, *, course_ids: Sequence[int], project_id: int) -> dict[str, Any]:
        row = self._project_row(course_ids, project_id)
        payload = self._project_payload(row)
        payload["sources"] = self._source_list(project_id)
        payload["findings"] = self._load_findings(project_id)
        payload["notes"] = self._notes_of(project_id, payload)
        counts = findings_mod.counts(
            [
                findings_mod.Finding(
                    content=item["content"],
                    evidence_status=item["evidence_status"],
                )
                for item in payload["findings"]
            ]
        )
        payload["counts"] = counts
        return payload

    # --------------------------------------------------------------- 内部：项目
    def _single_course(self, course_ids: Sequence[int]) -> int:
        ids = [int(c) for c in course_ids]
        if not ids:
            raise ResearchError("当前对话没有绑定学习空间，无法开研究项目。")
        if len(ids) > 1:
            raise ResearchError("研究项目必须落在一个空间里，请先选定一个空间。")
        return ids[0]

    def _project_row(self, course_ids: Sequence[int], project_id: int) -> Any:
        if type(project_id) is not int or project_id <= 0:
            raise ResearchError("研究项目编号无效。")
        row = self.db.query_one("SELECT * FROM research_projects WHERE id=?", (project_id,))
        if row is None:
            raise ResearchError(f"研究项目 {project_id} 不存在。")
        allowed = {int(c) for c in course_ids}
        if allowed and int(row["course_id"]) not in allowed:
            raise ResearchError("这个研究项目不在本次授权范围内，已拒绝。")
        return row

    def _project_for(
        self, *, course_ids: Sequence[int], project_id: int | None, title: str, question: str
    ) -> Any:
        if project_id is not None:
            return self._project_row(course_ids, project_id)
        return self._auto_project(course_ids=course_ids, title=title, question=question)

    def _auto_project(self, *, course_ids: Sequence[int], title: str, question: str) -> Any:
        text = str(question or "").strip()
        if len(text) < 4:
            raise ResearchError("请把研究问题写清楚（至少 4 个字）。")
        course_id = self._single_course(course_ids)
        existing = self.db.query_one(
            "SELECT * FROM research_projects WHERE course_id=? AND question=?"
            " AND status IN ('open','active') ORDER BY id DESC LIMIT 1",
            (course_id, text),
        )
        if existing is not None:
            return existing
        stamp = _now()
        heading = str(title or "").strip() or text[:80]
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO research_projects(course_id, title, question, status, meta_json,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (
                    course_id,
                    heading,
                    text,
                    "active",
                    _dumps({"question": text, "gaps": [], "draft": None, "notes": []}),
                    stamp,
                    stamp,
                ),
            )
            new_id = int(cursor.lastrowid)
        return self.db.query_one("SELECT * FROM research_projects WHERE id=?", (new_id,))

    def _project_payload(self, row: Any) -> dict[str, Any]:
        meta = _loads(row["meta_json"])
        draft = meta.get("draft") or None
        gaps = [
            findings_mod.Gap(
                question=str(item.get("question") or ""),
                status=str(item.get("status") or findings_mod.GAP_UNCERTAIN),
                reason=str(item.get("reason") or ""),
                searched=tuple(str(word) for word in (item.get("searched") or ())),
            ).to_dict()
            for item in (meta.get("gaps") or [])
            if isinstance(item, dict)
        ]
        return {
            "project_id": int(row["id"]),
            "course_id": int(row["course_id"]),
            "title": str(row["title"]),
            "question": str(row["question"]),
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "has_draft": bool(draft),
            "draft": (
                {
                    "kind": draft.get("kind"),
                    "chars": draft.get("chars"),
                    "created_at": draft.get("created_at"),
                    "document_ids": draft.get("document_ids") or [],
                }
                if draft
                else None
            ),
            "gaps": gaps,
            "note_ids": list(meta.get("notes") or []),
        }

    # --------------------------------------------------------------- 内部：资料
    def _clean_ids(self, values: Sequence[Any]) -> list[int]:
        ids: list[int] = []
        for value in values:
            if type(value) is not int or value <= 0:
                raise ResearchError("资料 ID 必须是正整数。")
            ids.append(value)
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ResearchError("请至少给一份资料。")
        if len(ids) > MAX_SOURCES:
            raise ResearchError(f"单次最多 {MAX_SOURCES} 份资料。")
        return ids

    def _ensure_documents(self, course_ids: Sequence[int], ids: Sequence[int]) -> None:
        """逐份核「这份资料属于哪门课」，与 KM / Discovery 同一套两层判据。"""
        values = [int(i) for i in ids]
        if not values:
            return
        rows = self.db.query(
            "SELECT id, course_id FROM documents WHERE id IN (%s)" % ",".join("?" * len(values)),
            tuple(values),
        )
        found = {int(r["id"]): int(r["course_id"]) for r in rows}
        missing = [i for i in values if i not in found]
        if missing:
            raise ResearchError(f"资料 {', '.join(map(str, missing))} 不存在或已被删除。")
        allowed = {int(c) for c in course_ids}
        if allowed:
            outside = [i for i in values if found[i] not in allowed]
            if outside:
                raise ResearchError(
                    f"资料 {', '.join(map(str, outside))} 不在本次授权范围内，已拒绝。"
                )

    def _attach_sources(self, project_id: int, ids: Sequence[int]) -> None:
        with self.db.transaction() as conn:
            for document_id in ids:
                conn.execute(
                    "INSERT INTO research_project_sources(project_id, document_id, role, meta_json)"
                    " VALUES (?,?,?,?) ON CONFLICT(project_id, document_id) DO NOTHING",
                    (project_id, document_id, "source", "{}"),
                )
            conn.execute(
                "UPDATE research_projects SET status='active', updated_at=? WHERE id=?",
                (_now(), project_id),
            )

    def _source_list(self, project_id: int) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT s.document_id, s.role, s.meta_json, d.filename"
            " FROM research_project_sources s JOIN documents d ON d.id = s.document_id"
            " WHERE s.project_id=? ORDER BY s.document_id",
            (project_id,),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            meta = _loads(row["meta_json"])
            items.append(
                {
                    "document_id": int(row["document_id"]),
                    "filename": str(row["filename"]),
                    "role": str(row["role"]),
                    "metadata": meta or None,
                    "metadata_verified": bool(meta.get("verified")) if meta else False,
                }
            )
        return items

    # --------------------------------------------------------------- 内部：结论
    def _store_findings(
        self, project_id: int, raw: Sequence[Mapping[str, Any]] | None
    ) -> tuple[list[findings_mod.Finding], dict[str, int]]:
        def verify(refs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
            try:
                verdict = sources.verify(
                    self.db, course_ids=self._course_of(project_id), cites=refs
                )
            except sources.LearningError as exc:
                # 引用核验的报错原样转成研究域的业务错误：对调用方来说，
                # 「这条引用核不过」和「这个结论不成立」是同一件事。
                raise ResearchError(str(exc)) from exc
            return [ref.to_dict() for ref in verdict.refs]

        try:
            parsed = findings_mod.parse_findings(raw, verify_refs=verify)
        except findings_mod.FindingsError as exc:
            raise ResearchError(str(exc)) from exc

        existing = {
            _flat(row["content"]): row for row in self._load_findings(project_id)
        }
        stamp = _now()
        with self.db.transaction() as conn:
            for item in parsed:
                key = _flat(item.content)
                row = existing.get(key)
                if row is None:
                    conn.execute(
                        "INSERT INTO research_findings(project_id, content, evidence_status,"
                        " refs_json, created_at) VALUES (?,?,?,?,?)",
                        (
                            project_id,
                            item.content,
                            item.evidence_status,
                            _dumps(list(item.refs)),
                            stamp,
                        ),
                    )
                    existing[key] = {
                        "content": item.content,
                        "evidence_status": item.evidence_status,
                        "refs": list(item.refs),
                    }
                    continue
                # 同文结论只留一条。假设后来找到依据时**原地升级**：
                # 再插一条同文记录会让计数变成 2、界面上出现两条一样的结论，
                # 而这是「同一条结论的证据变强了」，不是新结论。
                if (
                    row["evidence_status"] == findings_mod.HYPOTHESIS
                    and item.evidence_status == findings_mod.EVIDENCED
                ):
                    conn.execute(
                        "UPDATE research_findings SET evidence_status=?, refs_json=? WHERE id=?",
                        (item.evidence_status, _dumps(list(item.refs)), int(row["id"])),
                    )
                    row["evidence_status"] = item.evidence_status
                    row["refs"] = list(item.refs)

        stored = [
            findings_mod.Finding(
                content=row["content"],
                evidence_status=row["evidence_status"],
                refs=tuple(row["refs"]),
            )
            for row in self._load_findings(project_id)
        ]
        stored = findings_mod.sort_findings(stored)
        return stored, findings_mod.counts(stored)

    def _load_findings(self, project_id: int) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT id, content, evidence_status, refs_json, created_at FROM research_findings"
            " WHERE project_id=? ORDER BY id",
            (project_id,),
        )
        return [
            {
                "id": int(row["id"]),
                "content": str(row["content"]),
                "evidence_status": str(row["evidence_status"]),
                "status_label": findings_mod.STATUS_LABEL.get(
                    str(row["evidence_status"]), str(row["evidence_status"])
                ),
                "refs": _loads_list(row["refs_json"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def _course_of(self, project_id: int) -> list[int]:
        row = self.db.query_one("SELECT course_id FROM research_projects WHERE id=?", (project_id,))
        return [int(row["course_id"])] if row is not None else []

    # --------------------------------------------------------------- 内部：缺口
    def _store_gaps(
        self, project_id: int, raw: Sequence[Mapping[str, Any]] | None
    ) -> list[findings_mod.Gap]:
        try:
            parsed = findings_mod.parse_gaps(raw)
        except findings_mod.FindingsError as exc:
            raise ResearchError(str(exc)) from exc
        if not parsed:
            return []
        row = self.db.query_one("SELECT meta_json FROM research_projects WHERE id=?", (project_id,))
        meta = _loads(row["meta_json"]) if row is not None else {}
        kept = {item.get("question"): item for item in (meta.get("gaps") or [])}
        for gap in parsed:
            previous = kept.get(gap.question)
            # 只升不降：一条缺口先被标成 uncertain，后来补了检索依据，
            # 就该升级成 missing；反过来会让已经查清的事退回「不确定」。
            if previous is not None and previous.get("status") == findings_mod.GAP_MISSING:
                continue
            kept[gap.question] = gap.to_dict()
        meta["gaps"] = list(kept.values())
        meta["question"] = str(meta.get("question") or "")
        self.db.execute(
            "UPDATE research_projects SET meta_json=?, updated_at=? WHERE id=?",
            (_dumps(meta), _now(), project_id),
        )
        return parsed

    def _probe_gaps(
        self, *, course_ids: Sequence[int], gaps: Sequence[findings_mod.Gap]
    ) -> list[dict[str, Any]]:
        """把「试过哪些检索词」真的跑一遍，记下命中的片段数。

        没有这一步，``searched`` 就只是模型抄下来的一串词。
        跑过之后，「检索过 0 条命中」与「检索过 8 条但都不相关」才分得开。
        """
        ids = [int(c) for c in course_ids]
        result: list[dict[str, Any]] = []
        for gap in gaps:
            hits: list[dict[str, Any]] = []
            for word in gap.searched:
                if not ids:
                    hits.append({"keyword": word, "chunks": 0})
                    continue
                count = int(
                    self.db.scalar(
                        "SELECT COUNT(*) FROM chunks WHERE course_id IN (%s) AND content LIKE ?"
                        % _marks(ids),
                        tuple(ids) + (f"%{word}%",),
                    )
                )
                hits.append({"keyword": word, "chunks": count})
            payload = gap.to_dict()
            payload["hits"] = hits
            payload["total_hits"] = sum(item["chunks"] for item in hits)
            result.append(payload)
        return result

    # --------------------------------------------------------------- 内部：草稿
    def _store_draft(
        self,
        project_id: int,
        *,
        kind: str,
        body: str,
        document_ids: Sequence[int],
        counts: dict[str, int],
    ) -> None:
        row = self.db.query_one("SELECT meta_json FROM research_projects WHERE id=?", (project_id,))
        meta = _loads(row["meta_json"]) if row is not None else {}
        meta["draft"] = {
            "kind": kind,
            "body": body,
            "chars": len(body),
            "created_at": _now(),
            "document_ids": [int(i) for i in document_ids],
            "counts": counts,
        }
        self.db.execute(
            "UPDATE research_projects SET meta_json=?, updated_at=? WHERE id=?",
            (_dumps(meta), _now(), project_id),
        )

    def _draft_body(self, project_id: int) -> str:
        row = self.db.query_one("SELECT meta_json FROM research_projects WHERE id=?", (project_id,))
        if row is None:
            return ""
        draft = _loads(row["meta_json"]).get("draft") or {}
        return str(draft.get("body") or "")

    def _merge_positions(self, project_id: int, positions: Sequence[Mapping[str, Any]]) -> None:
        row = self.db.query_one("SELECT meta_json FROM research_projects WHERE id=?", (project_id,))
        meta = _loads(row["meta_json"]) if row is not None else {}
        current = {int(item["document_id"]): item for item in (meta.get("positions") or [])
                   if isinstance(item, dict) and isinstance(item.get("document_id"), int)}
        for item in positions:
            current[int(item["document_id"])] = dict(item)
        meta["positions"] = [current[key] for key in sorted(current)]
        self.db.execute(
            "UPDATE research_projects SET meta_json=?, updated_at=? WHERE id=?",
            (_dumps(meta), _now(), project_id),
        )

    # --------------------------------------------------------------- 内部：笔记
    def _notes(self) -> Any:
        from luojia.research_notes import ResearchNotes

        notes = ResearchNotes(self.db)
        if not notes.ready():
            raise ResearchError(
                "成果保存功能还没启用。请让用户在「知识笔记」页启用后再试；"
                "研究结论已经保存在研究项目里，不会丢。"
            )
        return notes

    def _link_note(self, project_id: int, note_id: str) -> None:
        row = self.db.query_one("SELECT meta_json FROM research_projects WHERE id=?", (project_id,))
        meta = _loads(row["meta_json"]) if row is not None else {}
        linked = [str(item) for item in (meta.get("notes") or [])]
        if note_id not in linked:
            linked.append(note_id)
        meta["notes"] = linked[-20:]
        self.db.execute(
            "UPDATE research_projects SET meta_json=?, updated_at=? WHERE id=?",
            (_dumps(meta), _now(), project_id),
        )

    def _notes_of(self, project_id: int, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """项目关联的成果摘要。版本信息让「历史成果复用」有据可依。"""
        ids = list(payload.get("note_ids") or [])
        if not ids:
            return []
        items: list[dict[str, Any]] = []
        for note_id in ids:
            try:
                notes = self._notes()
                record = notes.get(note_id)
                history = notes.versions(note_id)
            except (ResearchError, ValueError, KeyError):
                # 笔记被删或功能被关掉时不该让整个项目读不出来
                items.append({"note_id": note_id, "available": False})
                continue
            items.append(
                {
                    "note_id": note_id,
                    "available": True,
                    "title": str(record.get("payload", {}).get("title") or ""),
                    "revision": int(record.get("revision") or 0),
                    "content_kind": str(record.get("content_kind") or ""),
                    "revision_count": len(history),
                    "chars": len(str(record.get("body") or "")),
                }
            )
        return items


# ------------------------------------------------------------------ 小工具


def _marks(values: Sequence[Any]) -> str:
    items = list(values)
    if not items:
        raise ResearchError("缺少课程范围。")
    return ",".join("?" * len(items))


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loads(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _loads_list(text: Any) -> list[Any]:
    try:
        value = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _flat(text: str) -> str:
    return "".join(str(text or "").split())


def _now() -> str:
    from luojia.taskruntime.store import now_text

    return now_text()


__all__ = [
    "MIN_DOCUMENTS",
    "MAX_BODY_CHARS",
    "ResearchError",
    "ResearchService",
]
