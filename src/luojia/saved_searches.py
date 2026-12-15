"""Optional immutable keyword-result snapshots. No automatic schema installation."""
from contextlib import contextmanager
from datetime import datetime,timezone
import hashlib
import json
from uuid import uuid4

from luojia.library_search import LibrarySearch


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def snapshot_binding(hit):
    return digest(canonical(dict(chunk=hit['chunk'],document_id=hit['document']['id'],document_hash=hit['document']['file_hash'])))


class SavedSearches:
    def __init__(self,db):self.db=db

    def available(self):
        return bool(self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='saved_search_results'"))

    @contextmanager
    def _tx(self):
        conn=self.db.conn
        if conn.in_transaction:raise ValueError('不支持嵌套保存事务。')
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback();raise

    def install(self):
        """Explicit setup or consented asset enable only; never ordinary render/startup."""
        with self._tx() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS saved_search_results(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,result_id TEXT NOT NULL UNIQUE,
                request_key TEXT NOT NULL UNIQUE,request_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,payload_hash TEXT NOT NULL,created_at TEXT NOT NULL)''')
            for operation in ('UPDATE','DELETE'):
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS saved_search_no_{operation.lower()}
                    BEFORE {operation} ON saved_search_results
                    BEGIN SELECT RAISE(ABORT,'saved snapshot is immutable'); END''')

    def _decode(self,row):
        if row is None:raise ValueError('保存结果不存在。')
        try:
            if not isinstance(row['payload_json'],str):raise ValueError()
            if digest(row['payload_json'])!=row['payload_hash']:raise ValueError()
            payload=json.loads(row['payload_json'])
            if payload['format_version']!=1 or payload['kind']!='keyword_search_snapshot':raise ValueError()
            if payload['created_at']!=row['created_at']:raise ValueError()
            if not 1<=len(payload['hits'])<=10:raise ValueError()
            for hit in payload['hits']:
                if not isinstance(hit['chunk']['content'],str):raise ValueError()
                if digest(hit['chunk']['content'])!=hit['content_hash']:raise ValueError()
            return dict(result_id=row['result_id'],seq=row['seq'],payload=payload)
        except (KeyError,TypeError,ValueError):
            raise ValueError('保存结果完整性验证失败，未返回快照。') from None

    def get(self,identifier):
        return self._decode(self.db.query_one('SELECT * FROM saved_search_results WHERE result_id=?',(identifier,)))

    def page(self,*,before=0,limit=25):
        if type(limit) is not int or not 1<=limit<=25 or type(before) is not int or before<0:
            raise ValueError('分页参数无效。')
        rows=self.db.query('SELECT * FROM saved_search_results '+('WHERE seq<? ' if before else '')+
            'ORDER BY seq DESC LIMIT ?',([before] if before else [])+[limit+1])
        return [self._decode(r) for r in rows[:limit]],len(rows)>limit

    def save(self,*,request_key,title,note,query,filters,chunk_uids,expected_snapshots):
        if not isinstance(request_key,str) or not 1<=len(request_key)<=128:raise ValueError('保存请求标识无效。')
        if not isinstance(title,str) or not title.strip() or len(title)>160:raise ValueError('标题为1至160字。')
        if not isinstance(note,str) or len(note)>4000:raise ValueError('备注最多4000字。')
        if not isinstance(chunk_uids,(list,tuple)) or not 1<=len(chunk_uids)<=10 or any(not isinstance(u,str) or not u for u in chunk_uids):
            raise ValueError('请选择1至10条片段。')
        if len(set(chunk_uids))!=len(chunk_uids):raise ValueError('不能重复选择同一片段。')
        if not isinstance(expected_snapshots,dict) or set(expected_snapshots)!=set(chunk_uids):raise ValueError('缺少选中时的片段快照绑定。')
        intent=dict(title=title,note=note,query=query,filters=filters,chunk_uids=list(chunk_uids),expected_snapshots=expected_snapshots)
        request_hash=digest(canonical(intent))
        with self._tx() as conn:
            previous=conn.execute('SELECT * FROM saved_search_results WHERE request_key=?',(request_key,)).fetchone()
            if previous:
                if previous['request_hash']!=request_hash:raise ValueError('保存请求内容已变化，请重新确认。')
                return self._decode(previous)['result_id']
            engine=LibrarySearch(self.db)
            result=engine.search(query,filters=filters,top_k=50)
            matches={h['chunk']['chunk_uid']:h for h in result['hits']}
            selected=[]
            for uid in chunk_uids:
                if uid not in matches:raise ValueError('选中片段不再属于本次查询，请重新检索。')
                hit=matches[uid]
                if snapshot_binding(hit)!=expected_snapshots[uid]:raise ValueError('选中时的片段或文档版本已变化，请重新检索。')
                engine.validate(hit,filters=filters)
                doc={k:hit['document'][k] for k in ('id','filename','file_hash','course_id','course_name','file_type')}
                selected.append(dict(document=doc,chunk=hit['chunk'],score=hit['score'],content_hash=digest(hit['chunk']['content'])))
            created=datetime.now(timezone.utc).isoformat()
            payload=dict(format_version=1,kind='keyword_search_snapshot',created_at=created,title=title,note=note,
                query=query,filters=filters,hits=selected,score_definition='negative SQLite FTS5 BM25; ranking only',
                provenance='ordinary_chunk_snapshot; parser_version/build/source_spans not established')
            body=canonical(payload)
            if len(body.encode('utf8'))>2*1024*1024:raise ValueError('保存内容超过2MiB，请减少片段。')
            identifier=uuid4().hex
            conn.execute('INSERT INTO saved_search_results(result_id,request_key,request_hash,payload_json,payload_hash,created_at) VALUES(?,?,?,?,?,?)',
                (identifier,request_key,request_hash,body,digest(body),created))
            # Recheck before COMMIT. SQL state is locked; external files are not.
            for uid in chunk_uids:engine.validate(matches[uid],filters=filters)
            return identifier

    def check(self,identifier):
        record=self.get(identifier);engine=LibrarySearch(self.db);payload=record['payload'];checks=[]
        for hit in payload['hits']:
            try:
                engine.validate(hit,filters=payload['filters'])
                checks.append(dict(document_id=hit['document']['id'],valid=True,reason='本次核验范围、分块与原文件Hash一致。'))
            except (ValueError,OSError) as exc:
                checks.append(dict(document_id=hit['document']['id'],valid=False,reason=str(exc)))
        return checks
