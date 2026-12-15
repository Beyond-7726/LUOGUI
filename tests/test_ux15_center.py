from concurrent.futures import Future
from types import SimpleNamespace

from streamlit.testing.v1 import AppTest

from luojia.pages import background, task_center
from luojia.pages.background import Job
from test_phase52_task_center_ui import _script, _isolate_module_state, ready_db, fresh_db
from test_rc7fix5_study_analysis import env, _run
from test_ux9_exam import setup, prepare, execute


def test_unified_metrics_filter_and_clear(ready_db, monkeypatch):
    def fake(db, spaces):
        yield Job("learn", "old", "AI 导师", "指针专题", "编程", "running", "2025-01-01")
        yield Job("exam", "new", "AI 出卷", "线性表练习", "结构", "completed", "2026-12-10")
        yield Job("remote", "r", "资料索引", "导入", "结构", "failed", "2026-12-11")
    monkeypatch.setattr(task_center, "session_jobs", fake)
    at = AppTest.from_string(_script(ready_db), default_timeout=30).run()
    def cards():
        assert not at.exception
        return [m.value for m in at.markdown if 'class="lg-job"' in m.value]
    assert len(cards()) == 3 and "指针专题" in cards()[0]
    at.multiselect(key="tr_state_filter").set_value(["active"]).run()
    assert len(cards()) == 1 and "指针专题" in cards()[0]
    at.button(key="tr_reset").click().run()
    assert {m.label:m.value for m in at.metric} == {"进行中":"1", "已完成":"1", "失败":"1", "待核对":"0"}
    at.text_input(key="tr_search").set_value("结构").run()
    assert len(cards()) == 2
    at.selectbox(key="tr_kind").select("AI 出卷").run()
    assert len(cards()) == 1 and "线性表练习" in cards()[0]
    at.multiselect(key="tr_state_filter").set_value(["failed"]).run()
    assert not cards()
    at.button(key="tr_reset").click().run()
    assert len(cards()) == 3


def test_no_queue_tables_still_shows_learning(fresh_db, monkeypatch):
    monkeypatch.setattr(task_center, "session_jobs", lambda db, spaces: [
        Job("learn","t","AI 导师","指针课","编程","completed","2025-01-01",action="查看课程")])
    at = AppTest.from_string(_script(fresh_db), default_timeout=30).run()
    assert not at.exception
    assert at.button(key="learn_job_t").label == "查看课程"
    assert at.button(key="tr_init")


def test_study_and_partial_paper_visible_once_without_resend(env):
    _run(env)
    service = setup(env, lambda row: row.update(source="s999"))
    run = execute(service, prepare(env, service, types=("single", "blank")))
    sent = len(env["sent"])
    for _ in range(2):
        rows = list(background._study_jobs(env["db"]))
        papers = [j for j in rows if j.source == "exam"]
        assert len(papers) == 1 and papers[0].key == run["run_id"]
        assert papers[0].state == "partial" and "1/2" in papers[0].title
        assert papers[0].action == "打开试卷"
        assert any(j.action == "查看知识点" for j in rows)
    assert len(env["sent"]) == sent


def test_session_skips_delegated_and_handles_cancelled(monkeypatch):
    sent, cancelled, scan = Future(), Future(), Future()
    sent.set_result("runtime-task")
    cancelled.cancel()
    scan.set_result((None, True))
    jobs = {str(n): dict(cid=1, title="合成", kind=k, future=f)
            for n,(k,f) in enumerate([("index",sent), ("index",cancelled), ("scan",scan),
                                      ("exam",sent), ("learning",sent)])}
    monkeypatch.setattr(background, "st", SimpleNamespace(session_state={"background_jobs":jobs}))
    rows = list(background._local_jobs(None, {1:"空间"}))
    assert [(j.key,j.state) for j in rows] == [("2","check"),("1","cancelled")]
