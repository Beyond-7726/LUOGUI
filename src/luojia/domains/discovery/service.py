"""Discovery 领域 facade：主题发现、联系核验、图谱切片。

与 ``domains.km.service`` 同一套约定：

- **授权判据在调用方**（工具层用 ``narrow_listing_scope`` 收窄），
  facade 再对每份资料核一次「属于哪门课」——两层判据不同，缺一不可。
- 只读。这里没有任何写库动作：发现只产候选，落库仍走 ``KnowledgeRelations.save``
  并由用户逐条确认。
- 业务错误统一抛 :class:`DiscoveryError`，由 handler 转成结构化失败，
  不把裸异常文本甩给模型。

为什么发现不调用模型：`discover_topic` 的候选由关键词重叠这类确定性规则产生，
每条都带可回溯摘录。模型可以事后复核，但「能不能发现」不该取决于模型是否可用，
更不该让生成的句子进到证据位。
"""

from __future__ import annotations

from typing import Any, Sequence

from luojia.domains.discovery.topic import (
    discover_topic,
    graph_from_relations,
    synthesize,
)


class DiscoveryError(RuntimeError):
    """可以直接展示给用户的业务错误。"""


#: 图谱默认最多取多少条联系
MAX_RELATIONS = 40


class _ScopedSearcher:
    """把「已解析好的范围」固定在检索器上。

    ``discover_topic`` 的签名收一个 ``scope``，但这里**故意忽略**它：
    范围只允许由工具层（授权上下文）决定，不接受中途换一个。
    这叫「参数存在但不生效」，比删参数更安全——删了以后调用方会以为能传。
    """

    def __init__(self, retriever: Any, scope: Any) -> None:
        self._retriever = retriever
        self._scope = scope

    def search_in_scope(self, query: str, *, scope: Any = None, top_k: int = 40) -> Any:
        return self._retriever.search_in_scope(query, scope=self._scope, top_k=top_k)


class DiscoveryService:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------- 主题发现
    def discover(
        self,
        *,
        topic: str,
        course_ids: Sequence[int],
        top_k: int = 40,
        max_documents: int = 6,
        max_pairs: int = 8,
    ) -> dict[str, Any]:
        text = str(topic or "").strip()
        if not text:
            raise DiscoveryError("请先给出要发现的主题。")
        if len(text) > 200:
            raise DiscoveryError("主题最多 200 字，请说得更具体一些。")
        searcher = self._searcher(course_ids)
        try:
            found = discover_topic(
                searcher,
                text,
                scope=None,
                top_k=max(1, min(int(top_k), 60)),
                max_documents=max(2, min(int(max_documents), 10)),
                max_pairs=max(1, min(int(max_pairs), 12)),
            )
        except ValueError as exc:
            raise DiscoveryError(str(exc)) from exc
        payload = found.to_dict()
        payload["themes"] = [t.to_dict() for t in synthesize(found)]
        payload["documents"] = list(found.documents)
        if not found.candidates:
            payload["note"] = "没有找到可建立联系的两份资料；可以换一个更具体的主题，或先确认资料已建索引。"
        return payload

    # ------------------------------------------------------------- 联系核验
    def verify(
        self,
        *,
        course_ids: Sequence[int],
        relation_id: str,
        revision_id: str | None = None,
    ) -> dict[str, Any]:
        relations = self._relations()
        try:
            record = relations.get(str(relation_id), revision_id)
        except ValueError as exc:
            raise DiscoveryError(str(exc)) from exc
        sides = record["payload"]["sides"]
        self._ensure_in_scope([int(s["document"]["id"]) for s in sides], course_ids)
        # 用公开的 ``check`` 而不是 ``check_record(_source)``：
        # 后者要借私有方法，而私有方法的签名一改就会悄悄失效。
        checks = relations.check(str(relation_id), revision_id)
        payload = record["payload"]
        return {
            "relation_id": record["relation_id"],
            "revision": record["revision"],
            "revision_id": record["revision_id"],
            "title": payload.get("title", ""),
            "status": payload.get("status", ""),
            "sides": [
                {
                    "document_id": side["document"]["id"],
                    "filename": side["document"]["filename"],
                    "page_no": _page_of(side),
                    "locator": _locator_of(side),
                    "quote": side["quote"],
                    "valid": bool(check["valid"]),
                    "reason": check["reason"],
                }
                for side, check in zip(sides, checks)
            ],
            "all_valid": all(check["valid"] for check in checks),
        }

    # ------------------------------------------------------------- 图谱切片
    def graph(
        self,
        *,
        course_ids: Sequence[int],
        topic: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        """取一块图谱。节点拼装交给 ``graph_from_relations``（纯函数，可单测）。"""
        relations = self._relations()
        payloads: list[dict[str, Any]] = []
        for row in self._active_rows(max(1, min(int(limit), MAX_RELATIONS))):
            try:
                record = relations.decode_snapshot(row)
            except ValueError:
                # 完整性校验不过的联系不画进图：宁缺一个节点，也不要画出错的关系
                continue
            sides = record["payload"]["sides"]
            doc_ids = [int(s["document"]["id"]) for s in sides]
            if not self._in_scope(doc_ids, course_ids):
                continue
            payloads.append({**record["payload"], "relation_id": record["relation_id"],
                             "revision_id": record["revision_id"]})
        return graph_from_relations(payloads, topic=str(topic or ""))

    # ------------------------------------------------------------- 内部
    def _searcher(self, course_ids: Sequence[int]) -> _ScopedSearcher:
        from luojia.retrieval import Retriever

        retriever = Retriever(self.db)
        scope = retriever.resolve_scope(list(course_ids) or None)
        if not scope.course_ids:
            raise DiscoveryError("当前范围里没有已建索引的课程，无法做主题发现。")
        return _ScopedSearcher(retriever, scope)

    def _relations(self) -> Any:
        from luojia.knowledge_relations import KnowledgeRelations

        relations = KnowledgeRelations(self.db)
        if not relations.available():
            raise DiscoveryError("知识联系功能尚未启用，请让用户在「知识发现」页启用后再试。")
        return relations

    def _active_rows(self, limit: int) -> list[Any]:
        return self.db.query(
            "SELECT r.* FROM knowledge_relation_versions r "
            "WHERE r.revision=(SELECT MAX(x.revision) FROM knowledge_relation_versions x "
            "WHERE x.relation_id=r.relation_id) "
            "AND json_extract(r.payload_json,'$.status')='active' "
            "ORDER BY r.seq DESC LIMIT ?",
            (limit,),
        )

    def _in_scope(self, document_ids: Sequence[int], course_ids: Sequence[int]) -> bool:
        try:
            self._ensure_in_scope(document_ids, course_ids)
            return True
        except DiscoveryError:
            return False

    def _ensure_in_scope(self, document_ids: Sequence[int], course_ids: Sequence[int]) -> None:
        """逐份核「这份资料属于哪门课」。空 ``course_ids`` 表示上下文授权为全部。"""
        allowed = {int(c) for c in course_ids}
        if not allowed:
            return
        ids = [int(d) for d in document_ids]
        rows = self.db.query(
            "SELECT id, course_id FROM documents WHERE id IN (%s)" % ",".join("?" * len(ids)),
            tuple(ids),
        ) if ids else []
        found = {int(r["id"]): int(r["course_id"]) for r in rows}
        missing = [d for d in ids if d not in found]
        if missing:
            raise DiscoveryError(f"资料 {', '.join(map(str, missing))} 不存在或已被删除。")
        outside = [d for d in ids if found[d] not in allowed]
        if outside:
            raise DiscoveryError(
                f"资料 {', '.join(map(str, outside))} 不在本次授权范围内，已拒绝。"
            )


def _page_of(side: dict[str, Any]) -> int | None:
    span = side.get("span") or {}
    page = span.get("page_no")
    return int(page) if isinstance(page, int) and page > 0 else None


def _locator_of(side: dict[str, Any]) -> str:
    block = side.get("block") or {}
    locator = str(block.get("locator") or "").strip()
    if locator:
        return locator
    page = _page_of(side)
    return f"第 {page} 页" if page else ""


__all__ = ["DiscoveryError", "DiscoveryService", "MAX_RELATIONS"]
