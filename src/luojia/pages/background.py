"""Session-owned handles for local work not yet in the persistent task queue."""
from concurrent.futures import ThreadPoolExecutor
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4
import streamlit as st

_scan = ThreadPoolExecutor(max_workers=2, thread_name_prefix="discovery")
_indexes = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-index")
_lock = Lock()
_pending = {}


def launch(db, kind, course, label, key, work):
    # Only the UI thread accesses session state. A repeated click can attach
    # to the same local job, but cannot start a second copy.
    jobs = st.session_state.setdefault("background_jobs", {})
    # Keep local plans and their consent receipts private to a single UI session.
    scope = None if kind == "index" else st.session_state.setdefault("background_session",uuid4().hex)
    identity = (str(db.path), kind, course, key, scope)
    def run():
        try:
            return work()
        finally:
            db.close()
            with _lock:
                _pending.pop(identity, None)
    with _lock:
        if identity not in _pending:
            pool = _indexes if kind == "index" else _scan
            _pending[identity] = pool.submit(run)
        future = _pending[identity]
    for token, job in jobs.items():
        if job["future"] is future:
            return token
    token = uuid4().hex
    jobs[token] = dict(kind=kind, cid=course, title=label, future=future, key=key,
                       created_at=datetime.now(timezone.utc).isoformat())
    finished = [k for k,v in jobs.items() if v["future"].done() and v["kind"]==kind]
    for old in finished[:-12]:
        jobs.pop(old, None)
    return token


def queue_indexes(db, cid, ids):
    from luojia import ingest_dispatch
    from luojia.embedding_workflow import remote_config
    from luojia.taskruntime import manager
    if remote_config(db) is not None:
        raise ValueError("云端索引需要先确认发送范围。")
    decision = ingest_dispatch.should_defer(db)
    if decision.mode == "sync":
        return False

    def index(did):
        if remote_config(db) is not None:
            raise ValueError("检索模型已改变，请重新选择资料。")
        row = db.query_one("SELECT filename FROM documents WHERE id=? AND course_id=?", (did,cid))
        if not row:
            raise ValueError("资料不在原空间。")
        if decision:
            prev = db.query_one("""SELECT task_id,state FROM task_runtime_tasks
                WHERE kind='ingest' AND json_extract(payload_json,'$.document_id')=?
                ORDER BY rowid DESC LIMIT 1""", (did,))
            if prev and prev["state"] in ("running","waiting","retrying"):
                return prev["task_id"]
            key = f"ingest-{did}" + ("-" + prev["task_id"] if prev else "")
            task = manager.submit(kind="ingest", title="索引 · "+row["filename"],
                                  course_id=cid, payload={"document_id":did},
                                  db_path=db.path, request_key=key)
            return task["task_id"]
        # No task tables yet. No implicit schema activation.
        from luojia.indexing import IndexingPipeline
        from luojia.pages.knowledge_base import _verify_document_index
        pipeline = IndexingPipeline(db)
        pipeline.index_document(did)
        _verify_document_index(pipeline,did)
        return None

    for did in dict.fromkeys(ids):
        name = db.scalar('SELECT filename FROM documents WHERE id=? AND course_id=?',(did,cid))
        if name:
            launch(db,"index",cid,"索引 · "+name,did,lambda did=did:index(did))
    return True


@dataclass(frozen=True)
class Job:
    source: str
    key: str
    kind: str
    title: str
    space: str
    state: str
    at: str
    status: str = ""
    note: str = ""
    action: str = ""
    cid: int | None = None


def _study_jobs(db):
    from luojia.domains.learning.exams import ExamService
    from luojia.pages.exam import _error, _stale, _title
    from luojia.pages.study_jobs import receipts, LABELS, GRADE, TUTOR

    # Project only visible receipts, including older tasks still running.
    for source, rows in (("exam", ExamService(db).tasks(-1)), ("learn", receipts(db, -1))):
        for row in rows:
            exam = source == "exam"
            kind = "AI 出卷" if exam else LABELS[row["kind"]]
            title = row["title"] or kind
            state = {"authorized":"waiting", "dispatched":"running", "unknown":"check"}.get(
                row["state"], row["state"])
            status, note, action = "", "", "查看进度"
            if state == "check" and row["error_code"] in ("provider_quote_not_in_sent_excerpt", "exam_invalid", "exam_empty", "exam_topic", "exam_count"):
                state = "failed"
            if _stale(row):
                state, status = "check", "可能中断"
            if state == "completed":
                if exam:
                    action = "打开试卷"
                    if row["actual"] != row["requested"]:
                        state = "partial"
                        title = _title(title, row["actual"], row["requested"])
                else:
                    action = {GRADE:"查看批改", TUTOR:"查看课程"}.get(row["kind"], "查看知识点")
            elif state in ("check", "failed"):
                note = ("请先核对用量，系统不会自动重发。" if status else _error(row["error_code"]))
                action = "查看原因" if state == "failed" else "核对任务"
            elif state == "cancelled":
                action = "查看记录"
            yield Job(source, row["run_id"], kind, title, row["space"], state,
                      row["approved_at"], status, note, action, row["cid"])


def _remote_jobs(db, spaces):
    from luojia.embedding_workflow import EmbeddingWorkflow
    from luojia.pages.embedding_consent import STATES

    # Same read-only window as the authorization page. Do not renew a grant.
    try:
        for record in EmbeddingWorkflow(db).recent(limit=100):
            plan = record["payload"]
            raw = record["state"]
            if plan["kind"] == "query" or raw == "previewed":
                continue
            courses = plan["courses"]
            cid = courses[0] if len(courses) == 1 else None
            state = {"authorizing":"running", "ready":"waiting", "interrupted":"check"}.get(raw, raw)
            status = STATES.get(raw, "待核对") if raw not in ("completed", "running", "failed") else ""
            space = spaces.get(cid, "原空间不可用") if cid is not None else "多个空间"
            title = f"云端索引 · {len(plan['documents'])} 份资料"
            yield Job("remote", record["id"], "资料索引", title, space, state,
                      record["created_at"], status, action="查看索引" if cid in spaces else "", cid=cid)
    except (KeyError, TypeError, ValueError):
        st.warning("部分云端索引记录无法读取，请到资料空间检查。")


def _local_jobs(db, spaces):
    for token, job in reversed(list(st.session_state.get("background_jobs", {}).items())):
        kind, cid, future = job["kind"], job["cid"], job["future"]
        if kind in ("exam", "learning") or cid not in spaces:
            continue
        gid = job.get("ticket", {}).get("group")
        state = "running" if future.running() else "waiting"
        status, note = "", ""
        action = "查看索引" if kind == "index" else "查看发现"
        if future.cancelled():
            state, action = "cancelled", ""
        elif future.done():
            if future.exception():
                state, note = "failed", "请检查模型与资料后重试。"
            elif kind == "scan":
                state = "check" if future.result()[1] else "completed"
                status = "等待确认" if state == "check" else ""
                action = "查看匹配"
            elif future.result():
                continue  # Delegated to a persistent task, only show its durable record.
            else:
                state = "completed"
        if kind == "discovery" and not gid:
            if state in ("waiting", "running"):
                status, action = "核对授权中", ""
            elif state == "failed":
                action = "重新选择"
        if gid and state in ("running", "waiting", "completed"):
            counts = db.query_one("""SELECT COUNT(*) AS n, SUM(state='completed') AS done
                FROM pair_analysis_runs WHERE request_key LIKE ?""", ("theme-"+gid+"-%",))
            group = db.scalar("SELECT state FROM theme_analysis_groups WHERE group_id=?", (gid,))
            if group in ("cancelled", "interrupted"):
                state = "cancelled" if group == "cancelled" else "check"
            elif counts["n"]:
                done = counts["done"] or 0
                note = f"{done}/{counts['n']} 组完成"
                if group == "finished":
                    state = "completed" if done == counts["n"] else ("partial" if done else "failed")
        yield Job("local", token, "资料索引" if kind == "index" else "知识发现",
                  job["title"], spaces[cid], state, job.get("created_at", ""), status, note, action, cid)


def session_jobs(db, spaces):
    yield from _study_jobs(db)
    yield from _local_jobs(db, spaces)
    yield from _remote_jobs(db, spaces)


def open_job(db, item):
    """Navigate only. Never send a model request or silently retry."""
    from luojia.pages.spaces import enter
    cid = item.cid
    if not db.scalar("SELECT 1 FROM courses WHERE id=?", (cid,)):
        raise ValueError
    if item.source in ("exam", "learn"):
        from luojia.pages.study_home import reset
        enter(cid, "study")
        reset()
        if item.source == "exam":
            st.session_state.study_exam = dict(view="waiting", cid=cid, run=item.key)
        else:
            st.session_state.study_ticket = item.key
    elif item.source == "remote":
        from luojia.embedding_workflow import EmbeddingWorkflow
        record = EmbeddingWorkflow(db).get(item.key)
        plan = record["payload"]
        if plan["courses"] != [cid] or not all(
                db.scalar("SELECT course_id FROM documents WHERE id=?", (d["id"],)) == cid
                for d in plan["documents"]):
            raise ValueError
        enter(cid, "space_index")
    elif item.source == "local":
        job = st.session_state.background_jobs[item.key]
        gid = job.get("ticket", {}).get("group")
        if job["kind"] == "scan":
            enter(cid, "discovery")
            st.session_state.discovery_seed = dict(course_id=cid, text=job["key"], scan=item.key)
        elif job["kind"] == "discovery" and gid:
            from luojia.pages.task_center import _open_task
            _open_task(db, dict(kind="discovery", course_id=cid, task_id=None,
                                payload_json=json.dumps(dict(group_id=gid))))
        else:
            enter(cid, "discovery" if job["kind"] == "discovery" else "space_index")
