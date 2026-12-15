"""Phase 5.2 G1.2：任务中心页面。

两个必须验证的界面事实（它们都会「看起来正常但实际错」）：

1. 表没建时**不能**直接报错或静默建表，要给「初始化」按钮。
2. ``step_total`` 为 NULL 时**不能**显示 "3/3 步" 这类假进度。

另外所有用例都不许起真 worker 进程——用桩替换 ``manager.ensure_worker``。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from luojia.db import Database
from luojia.taskruntime.schema import ensure_schema
from luojia.taskruntime.store import TaskStore


def _script(db_path: Path) -> str:
    """AppTest 跑的脚本：把单例与路径都指到临时库，并桩掉 worker 启动。

    ⚠️ **这段脚本在同一进程里执行，里面所有赋值都是对真实模块的永久修改**。
    所以本文件用一个 autouse 夹具（:func:`_isolate_module_state`）在每条用例
    结束后把 ``config.DB_PATH`` / ``db._db_singleton`` / ``manager.*`` 全部还原。
    G1.3 修复批就是被这里污染的：``manager.spawn_worker`` 被换成
    ``lambda: 0`` 之后没人还原，后面所有用例看到的都是桩，真实启动逻辑
    等于没被任何用例覆盖。
    """
    return (
        "from pathlib import Path\n"
        "import luojia.db as _db\n"
        "import luojia.config as _cfg\n"
        "from luojia.db import Database\n"
        f"p = Path({str(db_path)!r})\n"
        "_cfg.DB_PATH = p\n"
        "_db._db_singleton = Database(p)\n"
        "from luojia.taskruntime import manager as _mgr\n"
        "_mgr.ensure_worker = lambda *a, **k: False\n"
        "_mgr.spawn_worker = lambda *a, **k: 0\n"
        "from luojia.pages.task_center import render\n"
        "render()\n"
    )


@pytest.fixture(autouse=True)
def _isolate_module_state():
    """把 ``_script`` 造成的模块级改动还原，并关掉它建的 Database。

    不还原的后果不是「测试慢一点」，而是**后续用例被静默降级**：
    桩函数永远在，谁也没去起 worker，相关断言全部变成假绿。
    """
    import luojia.config as config
    import luojia.db as db_module
    from luojia.taskruntime import manager

    saved = (
        config.DB_PATH,
        db_module._db_singleton,
        manager.ensure_worker,
        manager.spawn_worker,
    )
    try:
        yield
    finally:
        leaked = db_module._db_singleton
        (
            config.DB_PATH,
            db_module._db_singleton,
            manager.ensure_worker,
            manager.spawn_worker,
        ) = saved
        if leaked is not None and leaked is not saved[1]:
            try:
                leaked.close()
            except Exception:  # noqa: BLE001 - 清理失败不影响测试结论
                pass


@pytest.fixture()
def fresh_db(tmp_path: Path) -> Path:
    path = tmp_path / "luojia.db"
    database = Database(path)
    database.init_schema()
    database.close()
    return path


@pytest.fixture()
def ready_db(fresh_db: Path) -> Path:
    database = Database(fresh_db)
    ensure_schema(database, confirmed=True)
    database.close()
    return fresh_db


def test_shows_init_button_when_schema_missing(fresh_db: Path):
    at = AppTest.from_string(_script(fresh_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    texts = " ".join(str(w.value) for w in at.warning)
    assert "尚未初始化" in texts, texts
    labels = [b.label for b in at.button]
    assert "初始化后台任务系统" in labels, labels


def test_init_button_creates_tables(fresh_db: Path):
    """点初始化必须真的建表，而且不碰已有表。"""
    at = AppTest.from_string(_script(fresh_db), default_timeout=60)
    at.run()
    target = next(b for b in at.button if b.label == "初始化后台任务系统")
    target.click().run()
    assert not at.exception, at.exception

    database = Database(fresh_db)
    tables = {
        r[0]
        for r in database.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'task_runtime%'"
        )
    }
    assert tables == {"task_runtime_tasks", "task_runtime_steps", "task_runtime_events"}
    # 主库原有的表还在
    assert database.get_setting("schema_version") != ""
    database.close()


def test_lists_tasks_without_fake_progress(ready_db: Path):
    """step_total 为 NULL 的任务不能显示 "x/y 步"。"""
    store = TaskStore(ready_db)
    store.start()
    try:
        # 一条已知步数
        store.create(
            task_id=uuid.uuid4().hex,
            kind="selftest",
            title="已知步数任务",
            payload={"sleep": 0},
            steps=["一", "二"],
            step_total=2,
        )
        # 一条步数未知
        store.writer.run(
            lambda c: c.execute(
                "INSERT INTO task_runtime_tasks(task_id,kind,title,state,payload_json,"
                "created_at,updated_at,step_total,step_done,progress_note) "
                "VALUES('unknown-steps','ingest','步数未知任务','running','{}','2026-12-10 10:00:00',"
                "'2026-12-10 10:00:00',NULL,1,'正在解析第 3 页')"
            )
        )
    finally:
        store.close()

    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception

    body = " ".join(str(m.value) for m in at.markdown)
    assert "已知步数任务" in body
    assert "0/2 步" in body
    assert "步数未知任务" in body
    assert "正在解析第 3 页" in body
    # 关键：未知步数的任务后面不能跟 "1/?" 或任何伪造比例
    assert "1/N 步" not in body
    assert "/ 步" not in body


def test_shows_failure_reason_and_retry(ready_db: Path):
    store = TaskStore(ready_db)
    store.start()
    try:
        store.create(
            task_id="failed-task",
            kind="ingest",
            title="失败的索引",
            payload={"document_id": 1},
            steps=["检查文档"],
        )
        store.writer.run(
            lambda c: c.execute(
                "UPDATE task_runtime_tasks SET state='failed', error_code='step_failed', "
                "error_text='原文件已丢失：a.pdf' WHERE task_id='failed-task'"
            )
        )
    finally:
        store.close()

    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    body = " ".join(str(m.value) for m in at.markdown)
    assert "原文件已丢失：a.pdf" in body, body
    labels = [b.label for b in at.button]
    assert "重试" in labels, labels


def test_state_filter_shows_completed_and_can_focus_active(ready_db: Path):
    """默认只看活跃任务：已完成的旧任务不该占满首屏。"""
    store = TaskStore(ready_db)
    store.start()
    try:
        store.create(
            task_id="done-task",
            kind="selftest",
            title="早就完成的任务",
            payload={"sleep": 0},
            steps=["一"],
        )
        store.writer.run(
            lambda c: c.execute(
                "UPDATE task_runtime_tasks SET state='completed' WHERE task_id='done-task'"
            )
        )
        store.create(
            task_id="live-task",
            kind="selftest",
            title="正在跑的任务",
            payload={"sleep": 0},
            steps=["一"],
        )
        store.writer.run(
            lambda c: c.execute(
                "UPDATE task_runtime_tasks SET state='running' WHERE task_id='live-task'"
            )
        )
    finally:
        store.close()

    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    body = " ".join(str(m.value) for m in at.markdown)
    assert "正在跑的任务" in body
    assert "早就完成的任务" in body
    at.multiselect(key='tr_state_filter').set_value(['running']).run()
    assert not at.exception
    body = " ".join(str(m.value) for m in at.markdown)
    assert "正在跑的任务" in body and "早就完成的任务" not in body


def test_details_expander_shows_steps(ready_db: Path):
    store = TaskStore(ready_db)
    store.start()
    try:
        store.create(
            task_id="detail-task",
            kind="selftest",
            title="有步骤的任务",
            payload={"sleep": 0},
            steps=["第一步", "第二步"],
        )
        store.writer.run(
            lambda c: c.execute(
                "UPDATE task_runtime_steps SET state='completed' "
                "WHERE task_id='detail-task' AND ordinal=1"
            )
        )
        store.writer.run(
            lambda c: c.execute(
                "UPDATE task_runtime_steps SET state='failed', error_text='示例错误' "
                "WHERE task_id='detail-task' AND ordinal=2"
            )
        )
    finally:
        store.close()

    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    body = " ".join(str(m.value) for m in at.markdown)
    assert "第一步" in body
    assert "第二步" in body
    assert "示例错误" in body


def test_metrics_count_by_state(ready_db: Path):
    store = TaskStore(ready_db)
    store.start()
    try:
        for index, state in enumerate(["running", "running", "failed", "completed"]):
            task_id = f"m{index}"
            store.create(
                task_id=task_id,
                kind="selftest",
                title=f"任务{index}",
                payload={"sleep": 0},
                steps=["一"],
            )
            store.writer.run(
                lambda c, tid=task_id, st=state: c.execute(
                    "UPDATE task_runtime_tasks SET state=? WHERE task_id=?", (st, tid)
                )
            )
    finally:
        store.close()

    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics.get("进行中") == "2", metrics
    assert metrics.get("失败") == "1", metrics
    assert metrics.get("已完成") == "1", metrics


def test_shows_current_ingest_mode(ready_db: Path, monkeypatch):
    """页脚要如实显示「上传索引」当前走哪条路。

    这是 G1.3 唯一新增的界面事实：用户需要知道传完文件能不能直接离开本页。
    显示值与 ``task_ingest_mode()`` 不一致会让人误判（以为后台在跑，其实同步）。
    """
    monkeypatch.setenv("LUOJIA_TASK_INGEST_MODE", "sync")
    at = AppTest.from_string(_script(ready_db), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    # st.caption 在 AppTest 里是独立的 Caption 元素，不在 at.markdown 里
    body = " ".join(str(c.value) for c in at.caption)
    assert "上传索引" in body, body[-400:]
    assert "始终同步执行" in body, body[-400:]


def test_selftest_repeated_after_200_tasks_is_new(ready_db,monkeypatch):
    from luojia.taskruntime import manager
    keys=[]
    monkeypatch.setattr(manager,'submit',lambda **kw:keys.append(kw['request_key']))
    # Only the old count-based request key consults this capped page.
    monkeypatch.setattr(TaskStore,'list_tasks',lambda self,**kw:[{}]*200 if kw.get('limit')==200 else [])
    at=AppTest.from_string(_script(ready_db), default_timeout=25).run()
    for _ in range(2):
        at.button(key='tr_selftest').click().run()
        assert not at.exception
    assert len(set(keys))==2


def test_task_card_user_text_is_literal(ready_db):
    store=TaskStore(ready_db)
    store.start()
    try:
        store.create(task_id=uuid.uuid4().hex,kind='selftest',title='练习 <b>树</b> & 递归',payload={},steps=['开始'],step_total=1)
    finally:
        store.close()
    app=AppTest.from_string(_script(ready_db),default_timeout=25).run()
    assert not app.exception
    text=' '.join(str(m.value) for m in app.markdown)
    assert '&lt;b&gt;树&lt;/b&gt; &amp; 递归' in text
    assert 'Worker' not in app.button(key='tr_start').label
    assert not any('created' in t.value for t in app.caption)


def test_older_tasks_are_reachable_and_filter_resets(ready_db):
    store=TaskStore(ready_db)
    store.start()
    try:
        for i in range(65):
            store.create(task_id=uuid.uuid4().hex,kind='selftest',title=f'历史任务【{i}】',payload={},steps=['开始'],step_total=1)
    finally:
        store.close()
    app=AppTest.from_string(_script(ready_db),default_timeout=30).run()
    assert not app.exception
    assert any('历史任务【64】' in m.value for m in app.markdown)
    for _ in range(3):
        app.button(key='tr_next').click().run()
        assert not app.exception
    assert any('历史任务【0】' in m.value for m in app.markdown)
    assert app.button(key='tr_next').disabled
    app.multiselect(key='tr_state_filter').set_value(['waiting']).run()
    assert not app.exception and app.button(key='tr_prev').disabled
