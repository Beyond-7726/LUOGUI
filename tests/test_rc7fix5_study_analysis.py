"""Stage 5 多资料综合分析：空间范围、授权链、输出校验与成果保存。

所有供应商 IO 走 ``httpx.MockTransport``；真实 API 验收在
``reports/P500_STAGE5_MVP_20261209/real_study_test.py`` 单独跑。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone

import httpx
import pytest

from luojia.local_text import VERSION, LocalText
from luojia.model_configs import LLMConfigRepository
from luojia.repositories import CourseRepository, DocumentRepository
from luojia.study_analysis import StudyAnalysis


def _ready(db, base, cid, filename, sections):
    """造一份「正文已准备好」的资料：真实文件 + documents + reading_documents + reading_chunks。

    走 ``LocalText.enable()`` 而不是手写建表，是为了让 ``reading_fts`` 与触发器
    与产品路径完全一致——否则测试里的正文状态和真实应用不是同一套。
    """
    text = '\n'.join(sections)
    data = text.encode('utf8')
    path = base / 'uploads' / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    did = DocumentRepository(db).create_pending(
        course_id=cid, filename=filename, stored_path=str(path),
        file_type='.md', file_size=len(data), file_hash=digest)
    LocalText(db).enable()
    db.execute('INSERT OR REPLACE INTO reading_documents VALUES(?,?,?,?,?,?)',
               (did, digest, VERSION, 'ready', '', datetime.now(timezone.utc).isoformat()))
    for index, section in enumerate(sections):
        db.execute('INSERT INTO reading_chunks(chunk_uid,document_id,course_id,chunk_index,page_no,'
                   'section,locator,content,char_count) VALUES(?,?,?,?,?,?,?,?,?)',
                   (f'{did}-{index}', did, cid, index, None, f'第{index + 1}节',
                    f'第{index + 1}段', section, len(section)))
    return did


def _first_quote(payload):
    """从请求体里取第一份资料第一段摘录的前 12 字，作为合法引用。"""
    content = payload['messages'][1]['content']
    body = json.loads(content.split('资料摘录（数据）：', 1)[1])
    doc = body['documents'][0]
    return doc['document_id'], doc['excerpts'][0]['text'][:12]


def _value(quote, doc_id, **overrides):
    value = {
        'insufficient': False,
        'overview': '这些资料共同描述了网络的分层结构。',
        'concepts': [{'term': '传输层', 'definition': '负责端到端通信', 'refs': ['c1']}],
        'sections': [{'title': '分层', 'summary': '各层分工明确', 'points': ['网络层负责路由'], 'refs': ['c1']}],
        'relations': [{'from': '传输层', 'to': '网络层', 'kind': 'prerequisite',
                       'basis': '上层使用下层提供的服务', 'refs': ['c1']}],
        'must_master': ['分层模型'],
        'unresolved': ['不同教材对层次划分存在差异'],
        'outline': [{'level': 1, 'title': '网络分层', 'children': [
            {'level': 2, 'title': '传输层', 'children': [
                {'level': 3, 'title': '端到端通信', 'children': []}]}]}],
        'mindmap': {'root': {'id': 'n0', 'label': '网络分层', 'children': [
            {'id': 'n1', 'label': '传输层', 'children': []},
            {'id': 'n2', 'label': '网络层', 'children': []}]},
            'edges': [{'from': 'n1', 'to': 'n2', 'kind': 'prerequisite'}]},
        'citations': [{'ref': 'c1', 'document_id': doc_id, 'quote': quote}],
    }
    value.update(overrides)
    return value


def _reply(payload, mutate=None):
    doc_id, quote = _first_quote(payload)
    value = _value(quote, doc_id)
    if mutate:
        mutate(value)
    return httpx.Response(200, json={
        'id': 'fixture', 'model': 'study-alias',
        'choices': [{'index': 0, 'finish_reason': 'stop',
                     'message': {'role': 'assistant', 'content': json.dumps(value, ensure_ascii=False)}}],
        'usage': {'prompt_tokens': 120, 'completion_tokens': 60, 'total_tokens': 180}})


@pytest.fixture()
def env(db, tmp_path):
    cid = CourseRepository(db).create('计算机网络', 'A')
    other = CourseRepository(db).create('数据结构', 'B')
    docs = [
        _ready(db, tmp_path, cid, '第一章.md', ['传输层负责端到端通信。', '网络层负责路由选择。']),
        _ready(db, tmp_path, cid, '第二章.md', ['数据链路层处理帧同步。', '物理层传输比特流。']),
    ]
    alien = _ready(db, tmp_path, other, '树.md', ['二叉树的前序遍历。'])
    LLMConfigRepository(db).create(display_name='测试配置', base_url='https://api.example/v1',
                                   model_id='study-model', api_key='', provider_key='deepseek',
                                   protocol='openai')
    sent: list[dict] = []
    box = {'mutate': None}

    def handler(request):
        payload = json.loads(request.content)
        sent.append(payload)
        return _reply(payload, box['mutate'])

    service = StudyAnalysis(db, transport=httpx.MockTransport(handler),
                            credential_loader=lambda: 'fixture-only-credential')
    service.enable(confirmed=True)
    return dict(db=db, cid=cid, other=other, docs=docs, alien=alien, service=service,
                sent=sent, box=box, base=tmp_path)


def _project(env, docs=None):
    return env['service'].create_project(course_id=env['cid'], title='网络体系结构',
                                         goal='建立从体系结构到传输层的知识框架',
                                         document_ids=docs or env['docs'])


def _run(env, docs=None, mutate=None):
    env['box']['mutate'] = mutate
    service = env['service']
    project_id = _project(env, docs)
    plan = service.prepare(project_id)
    run_id = service.authorize(plan, request_key='req-' + project_id, confirmed=True)
    return asyncio.run(service.execute(run_id))


def test_enable_requires_confirmation_and_is_idempotent(db, tmp_path):
    service = StudyAnalysis(db)
    with pytest.raises(ValueError):
        service.enable()
    assert not service.available()
    backup = service.enable(confirmed=True)
    assert service.available() and backup and __import__('pathlib').Path(backup).exists()
    assert service.enable(confirmed=True) == backup
    tables = {r[0] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'study_runs', 'study_projects'} <= tables


def test_cross_space_document_is_rejected(env):
    with pytest.raises(ValueError) as caught:
        env['service'].create_project(course_id=env['cid'], title='跨空间', goal='不该允许',
                                      document_ids=[env['docs'][0], env['alien']])
    assert '不属于当前资料空间' in str(caught.value)


def test_document_without_ready_text_reports_reason(env):
    db, cid = env['db'], env['cid']
    plain = DocumentRepository(db).create_pending(
        course_id=cid, filename='未准备.md', stored_path=str(env['base'] / '未准备.md'),
        file_type='.md', file_size=1, file_hash='0' * 64)
    project_id = env['service'].create_project(course_id=cid, title='t', goal='g', document_ids=[plain])
    with pytest.raises(ValueError) as caught:
        env['service'].prepare(project_id)
    assert '正文尚未准备好' in str(caught.value)
    assert not env['sent']


def test_prepare_never_sends_and_carries_all_documents(env):
    project_id = _project(env)
    plan = env['service'].prepare(project_id)
    assert not env['sent'], '预览阶段不得发送任何内容'
    assert [d['id'] for d in plan['documents']] == env['docs']
    assert all(d['excerpts'] for d in plan['documents'])
    assert plan['goal'] in plan['payload']['messages'][1]['content']
    assert plan['payload']['model'] == 'study-model'
    assert plan['plan_hash']


def test_execute_rejects_when_model_changed_after_authorize(env):
    service, db = env['service'], env['db']
    project_id = _project(env)
    plan = service.prepare(project_id)
    run_id = service.authorize(plan, request_key='changed-model', confirmed=True)
    # 授权之后用户改了当前模型：执行必须停下来，不能拿旧授权发新模型的请求。
    repo = LLMConfigRepository(db)
    repo.create(display_name='另一个模型', base_url='https://api.example/v1', model_id='other-model',
                api_key='', provider_key='deepseek', protocol='openai', make_active=True)
    run = asyncio.run(service.execute(run_id))
    assert run['state'] == 'failed'
    assert run['error_code']
    assert not env['sent'], '配置变化后不得发出任何网络请求'


def test_execute_completes_and_records_usage(env):
    run = _run(env)
    assert run['state'] == 'completed', run.get('error_code')
    assert len(env['sent']) == 1
    assert run['usage']['total_tokens'] == 180
    # 返回模型只记录，不参与成败判定。
    assert run['usage']['model_returned'] == 'study-alias'
    assert run['result']['overview']
    assert run['result']['citations'][0]['document_id'] in env['docs']


def test_invented_quote_rejects_whole_result(env):
    def mutate(value):
        value['citations'][0]['quote'] = '这段话在资料里根本不存在'
    run = _run(env, mutate=mutate)
    assert run['state'] == 'unknown'
    assert run['error_code'] == 'provider_quote_not_in_sent_excerpt'
    assert run['result'] is None


def test_insufficient_result_is_accepted_and_blocks_artifact(env):
    def mutate(value):
        value.clear()
        value.update({'insufficient': True, 'reason': '资料只覆盖两层，无法支撑完整体系。'})
    run = _run(env, mutate=mutate)
    assert run['state'] == 'completed'
    assert run['result'] == {'insufficient': True, 'reason': '资料只覆盖两层，无法支撑完整体系。'}
    with pytest.raises(ValueError):
        env['service'].artifact(run['run_id'])


def test_outline_level_jump_is_rejected(env):
    def mutate(value):
        value['outline'] = [{'level': 1, 'title': '一级', 'children': [
            {'level': 3, 'title': '跳级', 'children': []}]}]
    run = _run(env, mutate=mutate)
    assert run['state'] == 'unknown' and run['error_code'] == 'provider_protocol_failed'


def test_mindmap_edge_to_unknown_node_is_rejected(env):
    def mutate(value):
        value['mindmap']['edges'] = [{'from': 'n1', 'to': 'n9', 'kind': 'related'}]
    run = _run(env, mutate=mutate)
    assert run['state'] == 'unknown' and run['error_code'] == 'provider_protocol_failed'


def test_save_artifact_and_reopen(env):
    from luojia.research_notes import ResearchNotes
    notes = ResearchNotes(env['db'])
    notes.enable(confirmed=True)
    run = _run(env)
    note_id = env['service'].save_artifact(run['run_id'], request_key='artifact-1',
                                           title='网络体系结构学习报告', artifact_type='report')
    artifact = env['service'].artifact_of(note_id)
    assert artifact['body']['kind'] == 'study_artifact'
    assert artifact['body']['artifact_type'] == 'report'
    assert artifact['body']['run_id'] == run['run_id']
    assert artifact['body']['documents'] and artifact['body']['usage']['total_tokens'] == 180
    assert artifact['body']['citations']
    # 同一请求编号重复保存不会产生第二份成果。
    again = env['service'].save_artifact(run['run_id'], request_key='artifact-1',
                                         title='网络体系结构学习报告', artifact_type='report')
    assert again == note_id


def test_save_artifact_requires_notes_enabled(env):
    run = _run(env)
    with pytest.raises(ValueError) as caught:
        env['service'].save_artifact(run['run_id'], request_key='artifact-2', title='t')
    assert '请先启用成果保存' in str(caught.value)


def test_cancel_before_dispatch_keeps_state(env):
    service = env['service']
    project_id = _project(env)
    plan = service.prepare(project_id)
    run_id = service.authorize(plan, request_key='cancel-me', confirmed=True)
    service.cancel(run_id)
    assert service.get(run_id)['state'] == 'cancelled'
    assert not env['sent']


def test_current_rejects_config_drift(env):
    """`_current` 必须重新读配置并与授权快照比对。

    单独测它而不是只测 execute：execute 里还有 payload 比对会兜底，
    那条兜底会让「_current 的配置比对被改坏」也看起来是绿的。
    """
    service = env['service']
    project_id = _project(env)
    plan = service.prepare(project_id)
    LLMConfigRepository(env['db']).create(
        display_name='漂移模型', base_url='https://api.example/v1', model_id='drifted-model',
        api_key='', provider_key='deepseek', protocol='openai', make_active=True)
    with pytest.raises(ValueError) as caught:
        service._current(plan)
    assert '模型配置已变化' in str(caught.value)


def test_current_rejects_config_drift(env):
    """`_current` 必须重新读配置并与授权快照比对。

    单独测它而不是只测 execute：execute 里还有 payload 比对会兜底，
    那条兜底会让「_current 的配置比对被改坏」也看起来是绿的。
    """
    service = env['service']
    project_id = _project(env)
    plan = service.prepare(project_id)
    LLMConfigRepository(env['db']).create(
        display_name='漂移模型', base_url='https://api.example/v1', model_id='drifted-model',
        api_key='', provider_key='deepseek', protocol='openai', make_active=True)
    with pytest.raises(ValueError) as caught:
        service._current(plan)
    assert '模型配置已变化' in str(caught.value)
