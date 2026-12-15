"""对话会话与消息的持久化（Phase 4.2）。

设计要点
--------
**单一事实来源**：界面不再把消息存在 ``st.session_state`` 里，而是每次都从
数据库读。这样"刷新页面 / 重启软件后对话还在"是自然结果，不需要额外同步代码。

**失败不伪装成功**：模型调用失败时，user 消息与一条 ``status='failed'`` 的
assistant 记录都会落库。它没有 ``content``，因此不会被当成历史喂回模型，
界面上按错误块渲染——既不丢用户的问题，也不假装答过。

**删会话只删会话**：``messages`` 通过外键 ``ON DELETE CASCADE`` 跟随删除，
但课程、文档、片段、Chroma 向量与它毫无关系。表结构上就没有反向引用，
这比"记得别删"更可靠。

**引用整体快照**：``citations_json`` 存的是当时的完整引用（含原文片段），
不是指向 chunks 表的外键。这样重新索引或删除文档后，历史对话仍能完整回看，
不会因为资料变动而显示空白引用。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from luojia.db import Database, get_db
from luojia.rag import RagAnswer

DEFAULT_TITLE = "新对话"
TITLE_MAX_CHARS = 24

# 消息状态：决定界面上怎么渲染，也决定要不要作为历史喂给模型
STATUS_OK = "ok"                # 正常回答
STATUS_REFUSED = "refused"      # 模型判定资料不足
STATUS_NO_RESULT = "no_result"  # 检索不到，未调模型
STATUS_FAILED = "failed"        # 调用/解析失败


def _now() -> str:
    """带微秒的时间戳。

    会话列表按 ``updated_at`` 排序，而"新建 A → 新建 B → 在 A 里提问"
    这一串操作常常发生在同一秒内。秒级精度会让 A、B 撞在一起，
    排序退化成按 ID 倒序，刚发过言的 A 反而排到后面。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


def _display_ts(value: str) -> str:
    """给界面看的短时间（去掉微秒）。"""
    return (value or "")[:19]


def _make_title(text: str) -> str:
    """用第一个问题当标题，过长截断。"""
    clean = " ".join((text or "").split())
    if not clean:
        return DEFAULT_TITLE
    if len(clean) <= TITLE_MAX_CHARS:
        return clean
    return clean[:TITLE_MAX_CHARS] + "…"


# ---------------------------------------------------------------- 数据结构
@dataclass(slots=True)
class ChatSession:
    id: int
    title: str
    course_scope: str                  # auto / custom
    course_ids: list[int]
    created_at: str
    updated_at: str
    message_count: int = 0

    @property
    def is_all_courses(self) -> bool:
        return self.course_scope != "custom"

    @property
    def updated_label(self) -> str:
        """列表里显示的更新时间。"""
        return _display_ts(self.updated_at)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ChatSession":
        keys = row.keys()
        raw = row["course_ids_json"] if "course_ids_json" in keys else "[]"
        try:
            ids = [int(x) for x in json.loads(raw or "[]")]
        except (ValueError, TypeError):
            ids = []
        return cls(
            id=int(row["id"]),
            title=row["title"],
            course_scope=row["course_scope"] or "auto",
            course_ids=ids,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            message_count=int(row["message_count"]) if "message_count" in keys else 0,
        )


@dataclass(slots=True)
class StoredMessage:
    """一条落库的消息。

    ``meta`` 是 assistant 侧的完整快照（模型、耗时、检索摘要、拒答原因等），
    user 侧为空字典。
    """

    id: int
    session_id: int
    role: str
    content: str
    status: str = STATUS_OK
    error: str = ""
    model: str = ""
    citations: list[dict] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    created_at: str = ""

    @property
    def is_failed(self) -> bool:
        return self.status == STATUS_FAILED

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "StoredMessage":
        keys = row.keys()

        def _load(name: str, fallback):
            raw = row[name] if name in keys else None
            if not raw:
                return fallback
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                return fallback

        return cls(
            id=int(row["id"]),
            session_id=int(row["session_id"]),
            role=row["role"],
            content=row["content"] or "",
            status=(row["status"] if "status" in keys else STATUS_OK) or STATUS_OK,
            error=(row["error"] if "error" in keys else "") or "",
            model=(row["model"] if "model" in keys else "") or "",
            citations=_load("citations_json", []),
            meta=_load("trace_json", {}),
            created_at=row["created_at"],
        )


# ---------------------------------------------------------------- 会话仓储
class SessionRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    def create(
        self,
        title: str = DEFAULT_TITLE,
        course_ids: list[int] | None = None,
    ) -> ChatSession:
        ids = [int(c) for c in (course_ids or [])]
        now = _now()
        cur = self.db.execute(
            "INSERT INTO sessions(title, course_scope, course_ids_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                title or DEFAULT_TITLE,
                "custom" if ids else "auto",
                json.dumps(ids),
                now,
                now,
            ),
        )
        session = self.get(int(cur.lastrowid))
        assert session is not None
        return session

    def get(self, session_id: int) -> ChatSession | None:
        row = self.db.query_one(
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) "
            "AS message_count FROM sessions s WHERE s.id = ?",
            (session_id,),
        )
        return ChatSession.from_row(row) if row else None

    def list_recent(self, limit: int = 50, *, course_id: int | None = None) -> list[ChatSession]:
        where = ""
        args = []
        if course_id is not None:
            # Scope before limiting, so recent conversations elsewhere cannot hide this space.
            where = """ WHERE s.course_scope='custom' AND CASE WHEN json_valid(s.course_ids_json)
                        THEN json_array_length(s.course_ids_json)=1
                        AND json_extract(s.course_ids_json,'$[0]')=? ELSE 0 END"""
            args.append(course_id)
        rows = self.db.query(
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) "
            "AS message_count FROM sessions s" + where + " ORDER BY s.updated_at DESC, s.id DESC LIMIT ?",
            (*args,limit),
        )
        return [ChatSession.from_row(r) for r in rows]

    def rename(self, session_id: int, title: str) -> None:
        clean = " ".join((title or "").split()) or DEFAULT_TITLE
        self.db.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (clean[:60], _now(), session_id),
        )

    def set_scope(self, session_id: int, course_ids: list[int] | None) -> None:
        ids = [int(c) for c in (course_ids or [])]
        self.db.execute(
            "UPDATE sessions SET course_scope = ?, course_ids_json = ? WHERE id = ?",
            ("custom" if ids else "auto", json.dumps(ids), session_id),
        )

    def touch(self, session_id: int) -> None:
        self.db.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id)
        )

    def maybe_auto_title(self, session_id: int, question: str) -> None:
        """只在标题还是默认值时，用第一个问题命名。"""
        row = self.db.query_one("SELECT title FROM sessions WHERE id = ?", (session_id,))
        if row and (row["title"] or DEFAULT_TITLE) == DEFAULT_TITLE:
            self.rename(session_id, _make_title(question))

    def delete(self, session_id: int) -> bool:
        """删除会话及其消息。**不触碰课程、文档、向量。**"""
        exists = self.db.query_one("SELECT id FROM sessions WHERE id = ?", (session_id,))
        if not exists:
            return False
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return True

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM sessions"))


# ---------------------------------------------------------------- 消息仓储
class MessageRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    def append_user(self, session_id: int, content: str) -> int:
        cur = self.db.execute(
            "INSERT INTO messages(session_id, role, content, status, created_at) "
            "VALUES (?, 'user', ?, ?, ?)",
            (session_id, content, STATUS_OK, _now()),
        )
        return int(cur.lastrowid)

    def append_answer(
        self,
        session_id: int,
        answer: RagAnswer | None = None,
        *,
        error: str = "",
        trace_json: dict | None = None,
    ) -> int:
        """写入一条 assistant 消息。

        ``answer`` 为 ``None`` 表示这次生成失败：只记状态与错误原因，
        ``content`` 留空，避免被当成正常回答。

        ``trace_json`` 为可选的补充追溯数据（Phase 4.3.2-D：Agent 路径传
        ``{"agent": run.trace}``），**合并**进 trace_json 列的 meta dict：
        既有 RAG 的 meta 键不动，Agent 数据寄生在 ``agent`` 键下，
        零 DDL、零 Schema 改动（任务书 §10）。
        """
        if answer is None:
            status, content, model = STATUS_FAILED, "", ""
            citations, meta = [], {"error": error}
        else:
            if not answer.found:
                status = STATUS_NO_RESULT
            elif answer.refused:
                status = STATUS_REFUSED
            else:
                status = STATUS_OK
            content = answer.answer
            model = answer.model
            citations = [c.to_dict() for c in answer.citations]
            meta = answer.meta_dict()
        if trace_json:
            meta = {**meta, **trace_json}

        cur = self.db.execute(
            "INSERT INTO messages(session_id, role, content, citations_json, trace_json, "
            "status, error, model, created_at) VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                content,
                json.dumps(citations, ensure_ascii=False),
                json.dumps(meta, ensure_ascii=False),
                status,
                error,
                model,
                _now(),
            ),
        )
        return int(cur.lastrowid)

    def list_by_session(self, session_id: int) -> list[StoredMessage]:
        rows = self.db.query(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,),
        )
        return [StoredMessage.from_row(r) for r in rows]

    def count(self, session_id: int) -> int:
        return int(
            self.db.scalar(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)
            )
        )


def _agent_trace(meta: dict) -> dict | None:
    """从 ``trace_json`` 的 meta 里取 Agent 执行记录（Phase 4.3.3-B / B2）。

    ``agent_run.persist_agent_run`` 把 ``run.trace`` 寄生在 ``agent`` 键下
    （零 DDL，见 ``agent_run.py`` 的落库口径），但 ``ui_messages`` 原来只把
    meta 丢给 ``RagAnswer.from_dict``，而后者只认自己那几个已知键 ——
    ``agent`` 就这样被静默丢弃，重启后历史回答只剩正文、没有执行过程。

    这里只认**非空 dict**：坏 JSON 在 :meth:`StoredMessage.from_row` 已回落成
    ``{}``；被写坏成字符串/列表/空 dict 一律按「没有 trace」处理。
    时间线是锦上添花，绝不能因为它坏掉而丢掉正常聊天内容。
    """
    trace = meta.get("agent") if isinstance(meta, dict) else None
    return trace if isinstance(trace, dict) and trace else None


# ---------------------------------------------------------------- 门面
class ChatStore:
    """会话 + 消息的读写门面，界面只跟它打交道。"""

    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()
        self.sessions = SessionRepository(self.db)
        self.messages = MessageRepository(self.db)

    # ---------------- 会话
    def new_session(self, course_ids: list[int] | None = None) -> ChatSession:
        return self.sessions.create(course_ids=course_ids)

    def ensure_session(self, session_id: int | None, *, course_id: int | None = None) -> ChatSession:
        """``session_id`` 有效就返回它，否则挑一个可用会话。

        挑的规则：**最近一个还没说过话的会话优先复用**。
        否则每次刷新页面 / 重启软件都会新建一个空"新对话"，
        点几次就攒出一堆空壳，历史列表立刻不可用。

        这里必须扫**最近若干个**而不是只看最新那一个：用户点过历史会话后，
        那个会话因为 ``updated_at`` 被顶到最前，而他之前留下的空会话排到了
        第二、第三位——只看首位就会误判"没有可复用的空会话"，于是又建一个。
        """
        if session_id:
            existing = self.sessions.get(session_id)
            if existing is not None and (course_id is None or (existing.course_scope=="custom" and existing.course_ids==[course_id])):
                return existing

        for recent in self.sessions.list_recent(limit=5,course_id=course_id):
            # An implicit ordinary session must not inherit an old document
            # snapshot. Explicit session IDs above still resume that snapshot.
            if recent.message_count == 0 and self.db.get_setting('s5.document_scope.'+str(recent.id),None) is None:
                return recent
        return self.new_session([course_id] if course_id is not None else None)

    def list_sessions(self, limit: int = 50) -> list[ChatSession]:
        return self.sessions.list_recent(limit)

    def delete_session(self, session_id: int) -> bool:
        return self.sessions.delete(session_id)

    def rename_session(self, session_id: int, title: str) -> None:
        self.sessions.rename(session_id, title)

    def set_scope(self, session_id: int, course_ids: list[int] | None) -> None:
        self.sessions.set_scope(session_id, course_ids)

    # ---------------- 消息
    def history(self, session_id: int) -> list[StoredMessage]:
        return self.messages.list_by_session(session_id)

    def add_question(self, session_id: int, question: str) -> int:
        msg_id = self.messages.append_user(session_id, question)
        self.sessions.maybe_auto_title(session_id, question)
        self.sessions.touch(session_id)
        return msg_id

    def add_answer(
        self,
        session_id: int,
        answer: RagAnswer | None = None,
        *,
        error: str = "",
        trace_json: dict | None = None,
    ) -> int:
        msg_id = self.messages.append_answer(
            session_id, answer, error=error, trace_json=trace_json
        )
        self.sessions.touch(session_id)
        return msg_id

    # ---------------- 组装界面数据
    def rag_history(self, session_id: int, *, scope, continuous: bool = False) -> list[dict]:
        """Only explicit follow-ups use complete successful turns in this scope.

        Scope changes break the chain, even if the user later returns to an old
        scope. Unknown historical scope is excluded rather than guessed.
        """
        if not continuous or scope is None or not scope.searchable:
            return []
        from luojia.config import RAG_HISTORY_TURNS
        from luojia.rag import build_history

        def identity(value):
            if not isinstance(value, dict):
                return None
            return (value.get('mode'), tuple(sorted(value.get('course_ids') or [])),
                    None if value.get('document_ids') is None else tuple(sorted(value['document_ids'])))

        current = identity(scope.to_dict())
        pairs = []
        pending = None
        for message in self.history(session_id):
            if message.role == 'user':
                pending = message.content.strip() or None
                continue
            if message.role != 'assistant':
                continue
            meta = message.meta
            previous = identity((meta.get('retrieval') or {}).get('scope'))
            if (previous is not None and previous != current) or (message.status == STATUS_OK and previous is None):
                pairs.clear()
            if pending and message.status == STATUS_OK and message.content.strip() and previous == current:
                pairs.append([{'role': 'user', 'content': pending},
                              {'role': 'assistant', 'content': message.content}])
            pending = None
        turns = max(0, int(RAG_HISTORY_TURNS))
        return build_history([item for pair in pairs[-turns:] for item in pair]) if turns else []

    def llm_history(self, session_id: int, limit: int = 8) -> list[dict]:
        """取最近若干轮、可用于喂给模型的纯文本历史。

        **只取状态为 ok 的回答**：拒答与"没检索到"的记录放进去，
        会让模型倾向于继续拒答；失败记录本来就没有正文。
        旧编号 ``[S1]`` 由 ``build_history`` 统一抹掉。
        """
        usable: list[dict] = []
        for msg in self.history(session_id):
            if msg.role == "user" and msg.content.strip():
                usable.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant" and msg.status == STATUS_OK and msg.content.strip():
                usable.append({"role": "assistant", "content": msg.content})
        # 上一轮的 [S1] 编号对应的是上一轮的上下文，带进来会让模型
        # 引用本轮不存在的来源。统一交给 build_history 清理。
        from luojia.rag import build_history

        cleaned = build_history(usable)
        return cleaned[-limit:] if limit > 0 else cleaned

    def ui_messages(self, session_id: int) -> list[dict]:
        """把落库的消息转成 ``chat.py`` 渲染用的结构。

        失败的记录单独成一种 payload（带 ``error``），不会被误当成正常回答；
        正常记录里放 ``RagAnswer``，复用 Phase 4.1 的引用卡片渲染。

        ``agent_trace``（Phase 4.3.3-B / B2）：Agent 消息额外带上
        ``trace_json.agent``，界面据此重建执行时间线。普通 RAG 消息这里是
        ``None``，既有键一个没动、一个没改 —— 引用、检索详情、错误提示的
        行为逐字不变。
        """
        out: list[dict] = []
        pending_question = ""
        for msg in self.history(session_id):
            if msg.role == "user":
                pending_question = msg.content
                out.append({"role": "user", "content": msg.content})
                continue

            if msg.is_failed:
                out.append(
                    {
                        "role": "assistant",
                        "error": msg.error or "生成失败",
                        "question": pending_question,
                        "message_id": msg.id,
                        "created_at": msg.created_at,
                        # 失败也要留 Trace：Agent 失败时正是最需要看执行记录的时候
                        "agent_trace": _agent_trace(msg.meta),
                    }
                )
                continue

            out.append(
                {
                    "role": "assistant",
                    "answer": RagAnswer.from_dict(
                        {
                            "question": pending_question,
                            "answer": msg.content,
                            "citations": msg.citations,
                            "status": msg.status,
                            "meta": msg.meta,
                        }
                    ),
                    "question": pending_question,
                    "message_id": msg.id,
                    "created_at": msg.created_at,
                    "agent_trace": _agent_trace(msg.meta),
                }
            )
        return out
