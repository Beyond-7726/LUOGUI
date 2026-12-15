"""Shared metadata filters, opt-in local retrieval and bounded RAG sessions."""
from datetime import datetime,timezone
import json
from luojia.library_search import LibrarySearch
from luojia.retrieval import CourseScope,SCOPE_SUBSET,SCOPE_INVALID,Retriever

PREFIX='s5.document_scope.'

def local_only(db):
    from luojia.model_configs import EmbeddingConfigRepository
    config=EmbeddingConfigRepository(db).get_active()
    if config is None or config.engine!='local':raise ValueError('本入口只允许本地Embedding，不会切换云端。')

def scope_for(db,filters,*,snapshot=None,courses=None):
    if type(filters) is not dict:raise ValueError('资料筛选记录无效。')
    bounded=dict(filters)
    if snapshot is not None:
        if type(snapshot) is not dict or len(snapshot)>2000 or any(type(k) is not str or not k.isascii() or not k.isdigit() or str(int(k))!=k or int(k)<=0 or type(v) is not str for k,v in snapshot.items()):raise ValueError('资料范围快照无效。')
        ids=[int(i) for i in snapshot]
        requested=bounded.get('document_ids')
        if requested is not None:
            if not isinstance(requested,(list,tuple)) or len(requested)>2000 or any(type(i) is not int or i<=0 for i in requested):raise ValueError('文档范围无效。')
            ids=[i for i in ids if i in requested]
        bounded['document_ids']=ids
    docs=LibrarySearch(db).documents(bounded)
    if snapshot is not None:docs=[d for d in docs if str(d['id']) in snapshot and d['file_hash']==snapshot[str(d['id'])]]
    if courses is not None:docs=[d for d in docs if d['course_id'] in courses]
    ids=[d['id'] for d in docs];courses=sorted({d['course_id'] for d in docs})
    return CourseScope(mode=SCOPE_SUBSET if ids else SCOPE_INVALID,requested=courses,course_ids=courses,document_ids=ids)

class ScopedRetrieval:
    def __init__(self,db,store,*,min_score=.5):self.db,self.store,self.min_score=db,store,min_score
    def search(self,query,*,filters,mode='semantic',top_k=10):
        if mode not in ('semantic','hybrid') or type(top_k) is not int or not 1<=top_k<=50:raise ValueError('无效检索参数。')
        local_only(self.db);scope=scope_for(self.db,filters)
        result=Retriever(self.db,self.store,min_score=self.min_score).search_in_scope(query,scope=scope,top_k=top_k,hybrid=mode=='hybrid')
        if scope.searchable and any('检索失败' in w or '检索异常' in w for w in result.warnings):
            raise ValueError('索引未完整读取，未返回部分成功：'+'；'.join(result.warnings))
        hits=[]
        for item in result.chunks:
            row=self.db.query_one('SELECT * FROM chunks WHERE chunk_uid=?',(item.chunk_uid,))
            doc=self.db.query_one('SELECT d.*,c.name course_name FROM documents d JOIN courses c ON c.id=d.course_id WHERE d.id=?',(item.document_id,))
            if row is None or doc is None or row['content']!=item.content:raise ValueError('向量与普通分块不一致。')
            hit=dict(chunk=dict(row),document=dict(doc),score=item.score)
            LibrarySearch(self.db).validate(hit,filters=filters);hits.append(hit)
        return dict(hits=hits,query=query,filters=dict(filters),document_count=len(scope.document_ids),mode='hybrid' if result.hybrid else 'semantic',warnings=result.warnings)

def new_scoped_chat(db,filters,*,retrieval=None,expected_bindings=None):
    if retrieval not in (None,'local_text'):raise ValueError('未知资料问答方式。')
    docs=LibrarySearch(db).documents(filters)
    if not docs:raise ValueError('范围没有资料，未建立全库会话。')
    scope=scope_for(db,filters)
    payload=dict(version=1,filters=filters,hashes={str(d['id']):d['file_hash'] for d in docs})
    if retrieval=='local_text':
        if len(docs)>50:raise ValueError('每次最多选择50份资料提问。')
        payload.update(version=2,retrieval='local_text')
    conn=db.conn
    if conn.in_transaction:raise ValueError('不支持嵌套会话事务。')
    conn.execute('BEGIN IMMEDIATE')
    try:
        if expected_bindings is not None:
            if type(expected_bindings) is not dict or set(expected_bindings)!={str(d['id']) for d in docs}:raise ValueError('资料范围已变化，请重新核对。')
            for document in docs:
                current=conn.execute('SELECT id,file_hash,course_id,filename FROM documents WHERE id=?',(document['id'],)).fetchone()
                if current is None or dict(current)!=expected_bindings[str(document['id'])]:raise ValueError('来源在核对后发生变化，未建立问答。')
        from luojia.chat_store import _now
        now=_now()  # Preserve the existing sessions timestamp/sort contract.
        cur=conn.execute('INSERT INTO sessions(title,course_scope,course_ids_json,created_at,updated_at) VALUES(?,?,?,?,?)',('筛选资料问答','custom',json.dumps(scope.course_ids),now,now))
        sid=cur.lastrowid
        conn.execute('INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,?)',(PREFIX+str(sid),json.dumps(payload,ensure_ascii=False),now))
        conn.commit();return sid
    except BaseException:conn.rollback();raise

def session_scope(db,sid,course_scope):
    raw=db.get_setting(PREFIX+str(sid),None)
    if raw is None:return course_scope
    try:
        payload=json.loads(raw)
        if payload['version'] not in (1,2) or not isinstance(payload['hashes'],dict):raise ValueError()
        if payload['version']==2 and payload.get('retrieval')!='local_text':raise ValueError()
        return scope_for(db,payload['filters'],snapshot=payload['hashes'],courses=course_scope.course_ids)
    except (ValueError,KeyError,TypeError):return CourseScope(mode=SCOPE_INVALID,document_ids=[])


def is_local_text_chat(db,sid):
    try:
        payload=json.loads(db.get_setting(PREFIX+str(sid),'null'))
        return type(payload) is dict and payload.get('version')==2 and payload.get('retrieval')=='local_text'
    except (TypeError,ValueError):return False
