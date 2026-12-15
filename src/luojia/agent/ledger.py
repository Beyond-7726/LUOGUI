"""一次任务内的成果账本（Phase 5.2 G6 跨模块协同）。

## 它解决什么问题

G3~G5 把四个业务域的工具都铺好了，但一次任务里「动了几个域、产出了什么」
只散落在 trace 的逐条调用里。于是有两件事做不到：

1. **收口**：模型可能查完资料就写一段回答，学习路径存了、研究结论存了，
   但没有一份东西能告诉用户「这次到底产出了哪几样、分别在哪」；
2. **可断言**：验收口径是「一个复杂目标触发 ≥3 个领域工具并统一保存成果」，
   没有账本就只能数 trace 里的工具名，而那不是「跨域」的证据。

所以这里做一个**纯内存账本**：runner 每执行完一次工具就 ``record`` 一次，
它只读结果字典、不写库、不碰文件、不发网络请求。

## 为什么在 agent 包内而不是 L4

它统计的是**工具调用**，属于 Agent 协议层的事实；把它放领域层会让 L4 依赖
工具名。反过来它也不能 import ``luojia.domains``（会拖进 sqlite3，
``tests/test_agent_safety.py`` 的运行期探针会红）。域与种类的归属表因此放在
根级纯常量模块 :mod:`luojia.domain_catalog`。

## 「可再找到」才叫成果

``extract`` 只认**落了库、以后还能按 ref 找回**的东西。发现域的候选
（``discover_relations``）一条都不写库，所以抽不出任何成果；``verify_relation``
核过的那条联系是真实存在的关系版本，能抽出来。这条边界把「我说我产出了」
和「库里确实有」分开——收口时领域层会把每个 ref 再核一遍。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from luojia.domain_catalog import (
    ARTIFACT_KIND,
    DOMAINS,
    DOMAIN_LABEL,
    KIND_LABEL,
    MIN_DOMAINS,
    domain_of,
)

#: 一次工具调用最多抽多少条成果。``move_documents([30 份])`` 不该变成
#: 30 条成果——成果清单是给用户看的摘要，不是操作日志。
MAX_PER_CALL = 5

#: 标题截断宽度（trace 与清单都只要一眼能认出来）。
TITLE_CHARS = 60


@dataclass(slots=True)
class Artifact:
    """一条可再找到的成果。``ref`` 是该域主键的字符串形式。"""

    domain: str
    tool: str
    kind: str
    ref: str
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "domain_label": DOMAIN_LABEL.get(self.domain, self.domain),
            "tool": self.tool,
            "kind": self.kind,
            "kind_label": KIND_LABEL.get(self.kind, self.kind),
            "ref": self.ref,
            "title": self.title,
        }


def _ref(value: Any) -> str:
    """把主键值转成 ref 字符串。只接受正整数与非空字符串。

    负数、0、布尔、浮点一律返回空串：``True`` 在 Python 里是 1，
    放松一次就会让 ``ref=True`` 变成「第 1 号资料」。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value) if value > 0 else ""
    if isinstance(value, str):
        text = value.strip()
        return text[:64] if text else ""
    return ""


def _title(value: Any) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text[:TITLE_CHARS]


def _int_list(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, int) and not isinstance(item, bool)]


def extract(tool: str, result: Mapping[str, Any]) -> list[Artifact]:
    """从一个**成功**的工具结果里抽出成果条目。

    调用方（:meth:`ArtifactLedger.record`）已经判过 ``ok``；这里只按工具名
    读字段。读不到就返回空列表——工具改了返回结构只会让成果清单变少，
    不会让任务失败（账本是观察者，不是流程的一部分）。
    """
    domain = domain_of(tool)
    kind = ARTIFACT_KIND.get(tool, "")
    if not domain or not kind:
        return []
    if not isinstance(result, Mapping):
        return []

    def one(ref: Any, title: Any = "") -> list[Artifact]:
        value = _ref(ref)
        return [Artifact(domain, tool, kind, value, _title(title))] if value else []

    if tool == "start_ingest":
        # submitted: [{"document_id": 3, "task_id": "..."}]，只记资料，不记任务号——
        # 任务号是「正在跑」的凭据，不是成果。
        items = result.get("submitted")
        out: list[Artifact] = []
        for item in items[:MAX_PER_CALL] if isinstance(items, list) else []:
            if isinstance(item, Mapping):
                out.extend(one(item.get("document_id")))
        return out
    if tool in ("move_documents", "tag_documents"):
        key = "moved" if tool == "move_documents" else "updated"
        out = []
        for document_id in _int_list(result.get(key))[:MAX_PER_CALL]:
            out.extend(one(document_id, result.get("folder") or ""))
        return out
    if tool == "verify_relation":
        # 只有核过仍成立的联系才算成果；失效的联系写进清单就是在骗人。
        if not (result.get("all_valid") or result.get("valid")):
            return []
        return one(result.get("relation_id"), result.get("title"))
    if tool == "plan_learning_path":
        return one(result.get("plan_id"), result.get("goal"))
    if tool == "explain_concept":
        step = result.get("step")
        step = step if isinstance(step, Mapping) else {}
        return one(step.get("step_id"), result.get("concept"))
    if tool == "generate_practice":
        return one(result.get("set_id"), result.get("concept"))
    if tool in ("summarize_documents", "compare_sources"):
        return one(result.get("project_id"), _kind_title(result.get("kind")))
    if tool == "save_research_note":
        return one(result.get("note_id"), result.get("title"))
    return []


def _kind_title(kind: Any) -> str:
    return {"summary": "多资料综合", "comparison": "多资料对比"}.get(str(kind or ""), "")


@dataclass(slots=True)
class ArtifactLedger:
    """一次任务的全部工具调用与成果。**不复用**：一个任务一个实例。

    ``calls`` 与 ``entries`` 分开存：前者记「调过什么」（含失败与零产物），
    后者记「产出了什么」。跨域判断看前者，收口清单看后者。
    """

    calls: list[dict[str, Any]] = field(default_factory=list)
    entries: list[Artifact] = field(default_factory=list)
    outcome_saved: bool = False
    outcome_id: int = 0
    _seen: set[tuple[str, str]] = field(default_factory=set)

    # ------------------------------------------------------------------ 写
    def record(self, tool: str, result: Mapping[str, Any]) -> list[Artifact]:
        """登记一次工具调用，返回本次新增的成果条目（可能为空）。"""
        name = str(tool or "")
        if not name:
            return []
        ok = not (isinstance(result, Mapping) and result.get("ok") is False)
        domain = domain_of(name)
        fresh: list[Artifact] = []
        if ok:
            for item in extract(name, result):
                key = (item.kind, item.ref)
                if key in self._seen:
                    # 同一条成果被重复登记（比如同一份资料先移动再打标签、
                    # 同一条路径讲两次）：清单里只留第一条。
                    continue
                self._seen.add(key)
                self.entries.append(item)
                fresh.append(item)
            if name == "save_work_outcome":
                self.outcome_saved = True
                value = result.get("outcome_id")
                self.outcome_id = value if isinstance(value, int) and value > 0 else 0
        self.calls.append(
            {
                "tool": name,
                "domain": domain,
                "ok": ok,
                "new_artifacts": len(fresh),
            }
        )
        return fresh

    # ------------------------------------------------------------------ 读
    def domains(self) -> tuple[str, ...]:
        """**成功**调用过的内容域，按 :data:`DOMAINS` 顺序。

        收口工具自己的域（``collab``）不算：把它算进来，学习 + 研究 + 收口
        就能凑成三个域，而那正是要防的假跨域。
        """
        touched = {item["domain"] for item in self.calls if item["ok"]}
        return tuple(name for name in DOMAINS if name in touched)

    def domain_count(self) -> int:
        return len(self.domains())

    def artifact_domains(self) -> tuple[str, ...]:
        """成果覆盖的域（按 :data:`DOMAINS` 顺序）。收口时按这张表判够不够。"""
        touched = {item.domain for item in self.entries}
        return tuple(name for name in DOMAINS if name in touched)

    def artifacts(self, domain: str = "") -> list[Artifact]:
        if not domain:
            return list(self.entries)
        return [item for item in self.entries if item.domain == domain]

    def saved(self) -> bool:
        return self.outcome_saved

    def ready_to_close(self) -> bool:
        """够不够格收口：成果已跨 ≥MIN_DOMAINS 个域、且还没收过口。"""
        return (not self.outcome_saved) and len(self.artifact_domains()) >= MIN_DOMAINS

    def counts_by_domain(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for item in self.entries:
            out[item.domain] = out.get(item.domain, 0) + 1
        return out

    def to_dict(self) -> dict[str, Any]:
        """trace 里的 ``artifacts`` 段。只含 ref 与标题，不含任何原文。"""
        return {
            "domains_touched": list(self.domains()),
            "calls": len(self.calls),
            "by_domain": self.counts_by_domain(),
            "entries": [item.to_dict() for item in self.entries],
            "outcome_saved": self.outcome_saved,
            "outcome_id": self.outcome_id,
        }

    def close_hint(self) -> str:
        """给模型的一次性收口提醒正文。空串表示无话可说。

        只提醒「已经够格收口但没收」。做不到的事不提醒——
        提醒了模型也收不了，只会多烧一轮 token。
        """
        domains = self.artifact_domains()
        if not self.ready_to_close():
            return ""
        lines = [
            "【收口要求】这次任务已经跨 %d 个域产出了可以保存的成果：" % len(domains)
        ]
        for domain in domains:
            items = ", ".join(
                "%s #%s" % (KIND_LABEL.get(item.kind, item.kind), item.ref)
                for item in self.artifacts(domain)
            )
            lines.append("- %s：%s" % (DOMAIN_LABEL.get(domain, domain), items))
        lines.append(
            "请调用 save_work_outcome 把它们收口成一份成果：title 概括这次任务，"
            "artifacts 里逐条写 {\"kind\", \"ref\", \"title\"}（ref 就是上面这些编号），"
            "summary 用几句话说明你已经做出了什么、哪部分依据资料、哪部分是推断。"
            "如果这次其实不需要收口，就直接回答，并说明为什么。"
        )
        return "\n".join(lines)


__all__ = ["Artifact", "ArtifactLedger", "MAX_PER_CALL", "TITLE_CHARS", "extract"]
