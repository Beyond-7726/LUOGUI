"""User-operation host for R01 permits. Existing tables only; no implicit send."""
from decimal import Decimal
import math
import json
import os
import threading
from uuid import uuid4

from luojia.ai_task_store import AITaskStore,TaskError,canonical,now
from luojia.cloud_authorization import (preview_embedding,confirm_embedding,EmbeddingAuthorization,
    validate_embedding_plan,recent)
from luojia.model_configs import EmbeddingConfigRepository,LLMConfigRepository
from luojia.sources import text_hash

PREFIX='remote_embedding.operation.'
_workers={}
_lock=threading.RLock()


def embedding_binding(config):
    # Derived dimension/test timestamps may be updated by indexing itself.
    return text_hash(canonical([config.id,config.engine,config.protocol,config.model_id,config.base_url,config.secret_ref]))


def remote_config(db):
    config=EmbeddingConfigRepository(db).get_active()
    return config if config and config.engine in ('remote','openai') else None


def query_documents(db,scope):
    if not scope.searchable:raise TaskError('请先选择有效的检索范围。')
    placeholders=','.join('?' for _ in scope.course_ids)
    rows=db.query('SELECT id,status,embedding_model FROM documents WHERE course_id IN ('+placeholders+') ORDER BY id',tuple(scope.course_ids))
    if scope.document_ids is not None:
        rows=[r for r in rows if r['id'] in scope.document_ids]
        if {r['id'] for r in rows}!=set(scope.document_ids):raise TaskError('所选资料范围已变化。')
        if any(r['status']!='indexed' for r in rows):raise TaskError('请先为所选资料完成索引，或继续使用本地正文问答。')
    else:rows=[r for r in rows if r['status']=='indexed']
    config=remote_config(db)
    if config and any(r['embedding_model']!=config.model_id for r in rows):
        raise TaskError('部分索引使用其他向量模型，请先重建对应索引。')
    identifiers=[r['id'] for r in rows]
    if not 1<=len(identifiers)<=50:raise TaskError('本次请选择1至50份已完成索引的资料。')
    return identifiers


def index_batches(db,identifier):
    from luojia.parsing import parse_document
    from luojia.chunking import chunk_document
    from luojia.config import CHUNK_SIZE,CHUNK_OVERLAP
    from luojia.indexing import EMBED_BATCH_SIZE
    from luojia.document_open import resolve_document
    target=resolve_document(identifier,db=db)
    if not target.ok:raise TaskError('原资料无法读取，请重新选择。')
    row=db.query_one('SELECT file_type FROM documents WHERE id=?',(identifier,))
    chunks=chunk_document(parse_document(target.path,row['file_type']),chunk_size=CHUNK_SIZE,overlap=CHUNK_OVERLAP)
    texts=[c.content for c in chunks]
    if not texts:raise TaskError('这份资料没有可供建立索引的文字。')
    return [texts[i:i+EMBED_BATCH_SIZE] for i in range(0,len(texts),EMBED_BATCH_SIZE)]


class EmbeddingWorkflow:
    def __init__(self,db):self.db=db;self.tasks=AITaskStore(db)

    def get(self,identifier):
        raw=self.db.get_setting(PREFIX+identifier)
        if not raw:raise TaskError('本次处理记录不存在。')
        record=json.loads(raw)
        if text_hash(canonical(record['payload']))!=record['plan_hash']:raise TaskError('处理计划记录已变化。')
        return record

    def _save(self,conn,record):
        conn.execute('''INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at''',
            (PREFIX+record['id'],canonical(record),now()))

    def recent(self,*,course_id=None,limit=10):
        rows=self.db.query('SELECT value FROM app_settings WHERE key LIKE ? ORDER BY updated_at DESC LIMIT 100',(PREFIX+'%',))
        records=[]
        for row in rows:
            record=json.loads(row['value'])
            if course_id is None or course_id in record['payload']['courses']:records.append(record)
        return records[:limit]

    def prepare(self,*,kind,document_ids=None,question=None,scope=None,session_id=None,
                top_k=5,min_score=.5,context,input_price,budget,continuous=False):
        if kind not in ('upload','rebuild','query'):raise TaskError('未知远程处理用途。')
        config=remote_config(self.db)
        if config is None:raise TaskError('当前不是远程向量模型，请使用本地处理入口。')
        checked_at=now();limit=Decimal(budget)
        if not limit.is_finite() or limit<0:raise TaskError('请输入有效的本次费用预算。')
        if kind=='query':
            if type(top_k) is not int or not 1<=top_k<=50 or type(min_score) not in (int,float) or not math.isfinite(min_score) or not 0<=min_score<=1:
                raise TaskError('本次检索设置无效，请重新选择。')
            if type(question) is not str or not question.strip() or len(question)>4000:raise TaskError('请输入1至4000字的问题。')
            question=question.strip();document_ids=query_documents(self.db,scope)
            llm=LLMConfigRepository(self.db).get_active()
            if llm is None:raise TaskError('请先配置一个回答问题的对话模型。')
            from luojia.reading_workspace import model_binding
            llm_snapshot=dict(binding=model_binding(llm),name=llm.display_name,model=llm.model_id,endpoint=llm.base_url)
            session_snapshot=None
            if session_id is not None:
                from luojia.chat_store import ChatStore
                session=ChatStore(self.db).sessions.get(session_id)
                if session is None:raise TaskError('问答记录不存在，请重新打开。')
                session_snapshot=dict(mode=session.course_scope,course_ids=session.course_ids)
            batches=[[question]]
            plans=[preview_embedding(self.tasks,batches=batches,endpoint=config.base_url,model=config.model_id,
                purpose='query',document_ids=document_ids,input_price=input_price,price_checked_at=checked_at,budget=budget)]
        else:
            if type(document_ids) not in (list,tuple) or not 1<=len(document_ids)<=50 or len(set(document_ids))!=len(document_ids):
                raise TaskError('本次请选择1至50份资料。')
            plans=[]
            for identifier in document_ids:
                batches=index_batches(self.db,identifier)
                plan=preview_embedding(self.tasks,batches=batches,endpoint=config.base_url,model=config.model_id,
                    purpose='document_index',document_ids=[identifier],input_price=input_price,price_checked_at=checked_at,budget=budget)
                # Allocate bounded per-file reservations from ONE operation budget.
                plan['budget']=plan['reserved_cost'];plan['plan_hash']=text_hash(canonical({k:v for k,v in plan.items() if k!='plan_hash'}))
                plans.append(plan)
            llm_snapshot=None;session_snapshot=None
        reserve=sum((Decimal(p['reserved_cost']) for p in plans),Decimal(0))
        if reserve>limit:raise TaskError('整次处理的预计预留超过本次预算，请缩小范围或调整预算。')
        history=[]
        if kind=='query' and continuous:
            if session_id is None:raise TaskError('连续追问需要明确的当前会话。')
            from luojia.chat_store import ChatStore
            from luojia.retrieval import CourseScope,SCOPE_SUBSET
            bounded=CourseScope(SCOPE_SUBSET,course_ids=sorted({d['course_id'] for d in self.db.query('SELECT course_id FROM documents WHERE id IN ('+','.join('?' for _ in document_ids)+')',tuple(document_ids))}),document_ids=list(document_ids))
            history=ChatStore(self.db).rag_history(session_id,scope=bounded,continuous=True)
        documents=[]
        for identifier in document_ids:
            row=self.db.query_one('SELECT d.id,d.filename,d.course_id,c.name course_name FROM documents d JOIN courses c ON c.id=d.course_id WHERE d.id=?',(identifier,))
            if row is None:raise TaskError('资料已移除。')
            documents.append(dict(row))
        payload=dict(kind=kind,embedding_binding=embedding_binding(config),documents=documents,
            courses=sorted({d['course_id'] for d in documents}),plans=plans,budget=str(limit),reserved_cost=str(reserve),
            question=question,scope=scope.to_dict() if scope is not None else None,session_id=session_id,
            top_k=top_k,min_score=min_score,llm=llm_snapshot,session_snapshot=session_snapshot,context=context,
            continuous=bool(continuous),history=history)
        record=dict(id=uuid4().hex,payload=payload,plan_hash=text_hash(canonical(payload)),created_at=checked_at,
            state='previewed',grants=[],results=[],cancelled_at=None,error=None)
        with self.tasks.transaction() as conn:self._save(conn,record)
        return record['id']

    def _validate(self,record,context=None):
        payload=record['payload'];config=remote_config(self.db)
        if record['cancelled_at']:raise TaskError('本次授权已取消。')
        recent(record['created_at'])
        if config is None or embedding_binding(config)!=payload['embedding_binding']:raise TaskError('向量模型设置已变化，请重新预览。')
        if context is not None and canonical(context)!=canonical(payload['context']):raise TaskError('问题、范围或处理设置已变化，请重新预览。')
        for plan in payload['plans']:validate_embedding_plan(self.tasks,plan)
        if payload['kind']=='query':
            from luojia.retrieval import CourseScope
            if query_documents(self.db,CourseScope.from_dict(payload['scope']))!=[d['id'] for d in payload['documents']]:
                raise TaskError('实际检索资料范围已变化，请重新预览。')
            self._llm(record)
            filters=payload['context'].get('filters')
            if filters is not None:
                from luojia.library_search import LibrarySearch
                if sorted(d['id'] for d in LibrarySearch(self.db).documents(filters))!=sorted(d['id'] for d in payload['documents']):
                    raise TaskError('所选文件夹或筛选中的资料已变化。')
            if payload['session_id'] is not None:
                from luojia.chat_store import ChatStore
                from luojia.scoped_workspace import session_scope,is_local_text_chat
                session=ChatStore(self.db).sessions.get(payload['session_id'])
                if session is None or is_local_text_chat(self.db,session.id):raise TaskError('问答记录已变化，请重新预览。')
                if dict(mode=session.course_scope,course_ids=session.course_ids)!=payload['session_snapshot']:
                    raise TaskError('会话的检索设置已变化，请重新预览。')
                if session.course_scope=='custom' and set(session.course_ids)!=set(payload['scope']['course_ids']):
                    raise TaskError('会话的检索范围已变化，请重新预览。')
                current=session_scope(self.db,session.id,CourseScope.from_dict(payload['scope']))
                if current.to_dict()!=CourseScope.from_dict(payload['scope']).to_dict():raise TaskError('指定资料范围已变化，请重新预览。')
                if payload.get('continuous'):
                    from luojia.retrieval import SCOPE_SUBSET
                    bounded=CourseScope(SCOPE_SUBSET,course_ids=payload['courses'],document_ids=[d['id'] for d in payload['documents']])
                    if ChatStore(self.db).rag_history(session.id,scope=bounded,continuous=True)!=payload.get('history',[]):
                        raise TaskError('追问历史已变化，请重新预览和授权。')

    def _llm(self,record):
        from luojia.reading_workspace import model_binding
        config=LLMConfigRepository(self.db).get_active()
        if config is None or model_binding(config)!=record['payload']['llm']['binding']:raise TaskError('对话模型设置已变化，请重新确认。')
        return config

    def confirm(self,identifier,*,plan_hash,context,confirmed=False,llm_confirmed=False):
        with self.tasks.transaction() as conn:
            record=self.get(identifier)
            if record['state']!='previewed' or confirmed is not True or plan_hash!=record['plan_hash']:
                raise TaskError('请重新预览并明确确认本次授权。')
            if record['payload']['kind']=='query' and llm_confirmed is not True:raise TaskError('请另行确认向对话模型发送问题和命中片段。')
            self._validate(record,context);record['state']='authorizing';self._save(conn,record)
        try:
            for plan in record['payload']['plans']:
                permit=confirm_embedding(self.tasks,plan=plan,confirmed_plan_hash=plan['plan_hash'],confirmed=True)
                with self.tasks.transaction() as conn:
                    current=self.get(identifier)
                    current['grants'].append(permit.grant_id);self._save(conn,current)
                    if current['state']!='authorizing':raise TaskError('授权已取消。')
            with self.tasks.transaction() as conn:
                current=self.get(identifier)
                if current['state']!='authorizing':raise TaskError('授权已取消。')
                self._validate(current,context);current['state']='ready';self._save(conn,current)
        except BaseException:
            self.cancel(identifier);raise

    def cancel(self,identifier):
        with self.tasks.transaction() as conn:
            record=self.get(identifier);record['cancelled_at']=record['cancelled_at'] or now()
            record['state']='cancelled';self._save(conn,record)
        for grant in record['grants']:self.tasks.revoke_embedding(grant)

    def _key(self,identifier):return str(self.db.path.resolve()),identifier

    def active(self,identifier):
        with _lock:
            worker=_workers.get(self._key(identifier))
            return bool(worker and worker.is_alive())

    def start(self,identifier,*,context,vector_store=None):
        with _lock:
            if self.active(identifier):raise TaskError('本次处理已经开始，不会重复发送。')
            self._claim(identifier,context)
            worker=threading.Thread(target=self._execute,args=(identifier,vector_store),daemon=True,name='embedding-operation')
            _workers[self._key(identifier)]=worker
            try:worker.start()
            except BaseException:
                self._terminal(identifier,'interrupted','启动中断；不会自动重发。');raise

    def run(self,identifier,*,context,vector_store=None):
        """Synchronous equivalent used by deterministic integration checks."""
        self._claim(identifier,context);self._execute(identifier,vector_store)
        return self.get(identifier)

    def _claim(self,identifier,context):
        with self.tasks.transaction() as conn:
            record=self.get(identifier)
            if record['state']!='ready':raise TaskError('本次处理未授权、已经执行或需要核对，不会重发。')
            self._validate(record,context);record.update(state='running',worker_pid=os.getpid());self._save(conn,record)

    def _running(self,identifier):
        record=self.get(identifier)
        if record['state']!='running' or record['cancelled_at']:raise TaskError('后续处理已停止。')
        self._validate(record);return record

    def _terminal(self,identifier,state,error=None):
        with self.tasks.transaction() as conn:
            record=self.get(identifier)
            if record['cancelled_at']:return
            record.update(state=state,error=error,finished_at=now());self._save(conn,record)

    def _execute(self,identifier,vector_store):
        try:
            record=self._running(identifier);payload=record['payload']
            if payload['kind']!='query':
                from luojia.indexing import IndexingPipeline
                pipeline=IndexingPipeline(self.db,store=vector_store)
                for doc,plan,grant in zip(payload['documents'],payload['plans'],record['grants']):
                    self._running(identifier)
                    permit=EmbeddingAuthorization(self.tasks,grant,plan['plan_hash'])
                    result=pipeline.index_document(doc['id'],embedding_authorization=permit)
                    with self.tasks.transaction() as conn:
                        current=self.get(identifier);current['results'].append(dict(document_id=doc['id'],chunks=result.chunk_count));self._save(conn,current)
            else:
                from luojia.retrieval import Retriever,CourseScope,SCOPE_SUBSET
                from luojia.rag import RagPipeline
                from luojia.chat_store import ChatStore
                docs=payload['documents'];scope=CourseScope(SCOPE_SUBSET,course_ids=payload['courses'],document_ids=[d['id'] for d in docs])
                sid=payload['session_id']
                if sid is None:
                    from luojia.scoped_workspace import new_scoped_chat
                    sid=new_scoped_chat(self.db,{'document_ids':scope.document_ids})
                with self.tasks.transaction() as conn:
                    current=self.get(identifier);current['result_session_id']=sid;self._save(conn,current)
                chats=ChatStore(self.db);chats.add_question(sid,payload['question'])
                pipeline=RagPipeline(self.db,retriever=Retriever(self.db,vector_store,min_score=payload['min_score']))
                def resolve_llm():return self._llm(self._running(identifier))
                pipeline._resolve_llm=resolve_llm
                permit=EmbeddingAuthorization(self.tasks,record['grants'][0],payload['plans'][0]['plan_hash'])
                try:
                    answer=pipeline.answer(payload['question'],scope=scope,top_k=payload['top_k'],history=payload.get('history',[]),embedding_authorization=permit)
                    chats.add_answer(sid,answer)
                except Exception:
                    chats.add_answer(sid,None,error='本次已停止或未完成；不会自动重发，请核对任务记录。');raise
            self._terminal(identifier,'completed')
        except Exception:
            self._terminal(identifier,'failed','本次未完成，请核对资料、授权和模型；未确认结果不会自动重发。')
        except BaseException:
            self._terminal(identifier,'interrupted','任务已中断；已登记发送的请求需要核对，不会自动重发。')

    def costs(self,identifier):
        record=self.get(identifier);known=Decimal(0);held=Decimal(0);calls=[]
        for grant in record['grants']:
            receipt=self.tasks.embedding_receipt(grant)
            for call in receipt['calls']:
                calls.append(call)
                if call['cost'] is None:held+=Decimal(call['reserved_cost'])
                else:known+=Decimal(call['cost'])
        return dict(estimated_known=str(known),unconfirmed_reserve=str(held),calls=calls)
