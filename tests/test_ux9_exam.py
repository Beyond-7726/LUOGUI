import asyncio
import json
import httpx
import pytest

from luojia.domains.learning.exams import ExamService, TYPES, validate_grades
from luojia.domains.learning.study_practice import StudyPractice
from luojia.model_configs import LLMConfigRepository
from luojia.db import Database
from test_rc7fix5_study_analysis import env, _run


def response(request, modify=None):
    data = json.loads(json.loads(request.content)['messages'][1]['content'])
    if isinstance(data,list):
        value = dict(grades=[dict(number=t['number'],score=7,feedback='缺少传输层协议的具体例子。') for t in data])
    else:
        items = []
        for i,kind in enumerate(data['types']):
            stem = {'single':'应用之间要进行端到端通信，应使用传输层的哪项服务？',
                    'short':'简述传输层的作用，并说明它服务的通信双方。',
                    'multi':'哪些功能与传输层提供的通信服务有关？',
                    'judge':'传输层可以提供端到端通信。',
                    'apply':'说明两个应用跨主机通信时传输层的作用。',
                    'code':'写一段展示通信两端的伪代码，并解释其含义。',
                    'calculate':'两对端点分别建立一次通信，共需几次端到端通信？',
                    'blank':'补充概念'}[kind]
            if i==3:
                stem='两个应用在不同主机上交换数据，需要哪种通信？'
            answer,options = '端到端通信', []
            if kind in ('single','multi'):
                answer = 'A' if kind=='single' else 'AC'
                options = ['端到端通信','路由选择','端口寻址','帧同步']
            if kind=='judge':
                answer,options = 'A',['正确','错误']
            if kind=='blank':
                stem='传输层负责____。' if i!=4 else '两端的应用通过传输层实现____。'
            items.append(dict(kind=kind,stem=stem,options=options,answer=answer,concept='传输层',
                              explanation='依据网络分层原理。',pitfall='与网络层混淆',source='s1',
                              quote=data['sources']['s1']['text'],extension=data['extend']))
        value = dict(items=items)
        if modify:
            modify(items[0])
    return httpx.Response(200,json=dict(model='mock',usage=dict(prompt_tokens=30,completion_tokens=100),
        choices=[dict(finish_reason='stop',message=dict(content=json.dumps(value,ensure_ascii=False)))]))


def setup(f,modify=None):
    def handle(request):
        f['sent'].append(request)
        return response(request,modify)
    return ExamService(f['db'],transport=httpx.MockTransport(handle),credential_loader=lambda:'fixture-only')


def prepare(f,s,types=('single',),extend=False):
    return s.prepare_paper(f['cid'],f['docs'][:1],types,'基础巩固','课后练习','网络',extend)


def execute(s,plan):
    rid=s.authorize(plan,request_key=plan['plan_hash'],confirmed=True)
    return asyncio.run(s.execute(rid))


def test_all_types_reopen_grade_and_isolation(env):
    ordinary = _run(env)
    env['sent'].clear()
    s = setup(env)
    plan = prepare(env,s,tuple(TYPES))
    assert not env['sent']
    run = execute(s,plan)
    assert run['state']=='completed',run['error_code']
    rid = run['run_id']
    assert execute(s,plan)['run_id']==rid and len(env['sent'])==1
    assert '第二章' not in env['sent'][0].content.decode()
    assert s.papers(env['cid'])[0]['run_id']==rid and not s.papers(env['other'])
    from luojia.pages.study import _completed_id
    assert _completed_id(s,ordinary['project_id'])==ordinary['run_id']
    other=Database(env['db'].path)
    try:
        reopened=StudyPractice(ExamService(other),env['cid'],rid)
        assert len(reopened.questions)==8
    finally:
        other.close()
    q=StudyPractice(s,env['cid'],rid)
    answers={1:'A',2:'CA',3:'B',4:'端到端通信',5:'主观作答'}
    with pytest.raises(ValueError):
        q.submit(answers)
    assert env['db'].scalar('SELECT COUNT(*) FROM practice_attempts')==0
    grading=s.prepare_grading(env['cid'],rid,answers)
    assert len(env['sent'])==1
    with pytest.raises(ValueError):
        s.authorize(grading,request_key='never',confirmed=False)
    assert len(env['sent'])==1
    grade=execute(s,grading)
    assert grade['result']['grades']['5']['score']==7
    tasks=json.loads(json.loads(env['sent'][1].content)['messages'][1]['content'])
    assert [t['number'] for t in tasks]==[5]
    result=q.submit(answers,marks={5:False})
    assert [v['correct'] for v in result.values()]==[True,True,False,True,False]
    again=StudyPractice(s,env['cid'],rid)
    assert [i.ordinal for i,_ in again.select('错题')]==[3,5]
    again.submit({3:'A',5:'补充'},marks={5:True})
    assert not StudyPractice(s,env['cid'],rid).select('错题')
    assert len(s.feedback(env['cid'],rid))==1
    assert len(env['sent'])==2 and len(s.papers(env['cid']))==1
    assert env['db'].scalar("SELECT COUNT(*) FROM ai_usage_calls WHERE operation_type LIKE 'exam_%'")==2


@pytest.mark.parametrize('change',[
    dict(answer='A伪造'),dict(options=['相同','相同']),dict(quote='资料没有的话'),
    dict(source='s900'),dict(extension=True),dict(kind='multi'),dict(answer='F'),dict(concept='')])
def test_invalid_never_published(env,change):
    s=setup(env,lambda item:item.update(change))
    run=execute(s,prepare(env,s))
    assert run['state']!='completed' and not s.papers(env['cid'])
    assert len(env['sent'])==1


@pytest.mark.parametrize('reason',['cancel','model','move','expired'])
def test_no_send(env,reason,monkeypatch):
    s=setup(env)
    if reason=='expired':
        monkeypatch.setattr('luojia.domains.learning.exams.now',lambda:'2000-01-01T00:00:00+00:00')
        with pytest.raises(ValueError):
            execute(s,prepare(env,s))
        assert not env['sent']
        return
    plan=prepare(env,s)
    rid=s.authorize(plan,request_key='approved',confirmed=True)
    if reason=='cancel':
        s.cancel(rid)
    elif reason=='model':
        LLMConfigRepository(env['db']).create(display_name='另一个',base_url='https://api.example/v1',
            model_id='another',api_key='',provider_key='deepseek',protocol='openai')
    else:
        env['db'].execute('UPDATE documents SET course_id=? WHERE id=?',(env['other'],env['docs'][0]))
    assert asyncio.run(s.execute(rid))['state'] in ('cancelled','failed')
    assert not env['sent']


def test_local_ollama_mock_extension_and_wrong_scope(env):
    s=setup(env)
    LLMConfigRepository(env['db']).create(display_name='本地',base_url='http://127.0.0.1:11434/v1',
            model_id='local',api_key='',provider_key='ollama',protocol='openai')
    with pytest.raises(ValueError):
        s.prepare_paper(env['other'],env['docs'],['blank'],'基础巩固','课后练习')
    result=execute(s,prepare(env,s,extend=True))
    assert result['result']['items'][0]['extension']
    assert env['sent'][0].url.host=='127.0.0.1'


@pytest.mark.parametrize('value',[[],[1,1],[1,2],[3]])
def test_grade_must_match(value):
    with pytest.raises(ValueError):
        validate_grades(dict(grades=[dict(number=i,score=8,feedback='依据') for i in value]),[dict(number=1)])


def test_weaknesses_follow_scope_and_no_answers_in_variants(env):
    s=setup(env)
    cid=env['cid']
    run=execute(s,prepare(env,s))
    quiz=StudyPractice(s,cid,run['run_id'])
    quiz.submit({1:'B'})
    assert s.weak_concepts(cid,env['docs'])==['传输层']
    assert not s.weak_concepts(cid,[env['docs'][1]])
    assert not s.weak_concepts(env['other'],[env['alien']])
    with pytest.raises(ValueError):
        s.feedback(env['other'],run['run_id'])
    plan=s.prepare_paper(cid,env['docs'][:1],['single'],'基础巩固','查漏补缺',
                         variants=[quiz.questions[0][0].stem])
    assert 'response' not in plan['payload']['messages'][1]['content']
    assert execute(s,plan)['error_code']=='exam_invalid'


def test_paper_title_hidden_after_move(env):
    s=setup(env)
    rid=execute(s,prepare(env,s))['run_id']
    env['db'].execute('UPDATE documents SET course_id=? WHERE id=?',(env['other'],env['docs'][0]))
    for cid in [env['cid'],env['other']]:
        assert not s.papers(cid)
        with pytest.raises(ValueError):
            StudyPractice(s,cid,rid)
    assert not s.papers(env['cid']) and not s.tasks()
    assert len(env['sent'])==1


def test_duplicate_numbered_stems_rejected(env):
    s=setup(env)
    assert execute(s,prepare(env,s,['single','single']))['state']!='completed'
    assert not s.papers(env['cid'])


def test_source_number_no_copy_and_restart(env):
    s=setup(env,lambda row:row.pop('quote'))
    plan=prepare(env,s)
    first=execute(s,plan)
    assert first['state']=='completed'
    text=json.loads(plan['payload']['messages'][1]['content'])['sources']['s1']['text']
    assert first['result']['citations'][0]['quote']==text
    s=setup(env,lambda row:row.update(source='s9999'))
    second=execute(s,prepare(env,s))
    other=Database(env['db'].path)
    try:
        service=ExamService(other)
        assert second['error_code']=='provider_quote_not_in_sent_excerpt'
        assert [(r['run_id'],r['state']) for r in service.tasks()]==[
            (second['run_id'],'unknown'),(first['run_id'],'completed')]
        assert len(service.papers(env['cid']))==1
        assert len(env['sent'])==2
    finally:
        other.close()


def test_partial_keeps_only_verified_questions_and_reindexes(env):
    s=setup(env,lambda row:row.update(quote='虚构的原文'))
    run=execute(s,prepare(env,s,['single','blank','short']))
    assert run['state']=='completed'
    assert run['result']['skipped']==[dict(number=1,reason='provider_quote_not_in_sent_excerpt')]
    assert [c['ref'] for c in run['result']['citations']]==['1','2']
    assert [i['kind'] for i in run['result']['items']]==['blank','short']
    assert s.tasks()[0]['actual']==2 and s.tasks()[0]['requested']==3
    q=StudyPractice(s,env['cid'],run['run_id'])
    assert q.submit({1:'端到端通信'})[1]['correct']
    plan=s.prepare_grading(env['cid'],run['run_id'],{2:'我认为是传输层'})
    assert plan['spec']['tasks'][0]['stem']==q.questions[1][0].stem


def test_optional_quote_only_whitespace_changes(env):
    def wrap(item):
        item['quote']=item['quote'][:3]+' \n '+item['quote'][3:]
    s=setup(env,wrap)
    run=execute(s,prepare(env,s))
    assert run['state']=='completed'
    assert run['result']['citations'][0]['quote']==run['plan']['documents'][0]['excerpts'][0]['text']


def test_long_pdfs_ids_and_budget(env):
    from luojia.domains.learning.exams import excerpts
    docs=[dict(id=n,excerpts=[dict(locator=str(i),text='各章节原文。'*250) for i in range(4)])
          for n in range(40)]
    shown=excerpts(docs)
    assert {v['document_id'] for v in shown.values()}==set(range(40))
    assert len(shown)<=220 and all(4<=len(v['text'])<=360 for v in shown.values())
    assert all(v['text'] in docs[v['document_id']]['excerpts'][int(v['locator'])]['text'] for v in shown.values())


@pytest.mark.parametrize('kind,answer',[('multi','A、C'),('multi',['A','C']),('judge','正确')])
def test_answer_formats(env,kind,answer):
    s=setup(env,lambda row:row.update(answer=answer))
    result=execute(s,prepare(env,s,[kind]))
    assert result['state']=='completed'
    assert result['result']['items'][0]['answer']==('A' if kind=='judge' else 'AC')


def test_distinct_empty_and_wrong_count_errors(env):
    from luojia.domains.learning.exams import validate_paper
    plan=prepare(env,setup(env))
    for items,reason in [([],'exam_empty'),([{},{}],'exam_count'),([dict(kind='other')],'exam_kind')]:
        with pytest.raises(ValueError,match=reason):
            validate_paper(dict(items=items),plan)
