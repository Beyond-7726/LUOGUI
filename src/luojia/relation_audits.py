"""Explicit bounded checks; saved observations never certify future file validity."""
import json,sqlite3,time
from uuid import uuid4
from luojia.ai_task_store import now
from luojia.knowledge_relations import KnowledgeRelations
from luojia.organization import _transaction
from luojia.saved_searches import canonical,digest
from luojia.db import backup_connection

LABELS={'passed':'检查时来源通过','attention':'来源需处理','outdated':'联系已有新版','error':'联系无法核验'}


class RelationAudits:
    def __init__(self,db):self.db=db;self.relations=KnowledgeRelations(db)

    def available(self):
        return self.db.get_setting('knowledge_relation_audits_version')=='1' and bool(self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='knowledge_relation_audit_runs'"))

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请明确确认启用联系检查记录。')
        self.relations._require()
        if self.db.get_setting('knowledge_relation_audits_version') not in ('','1'):raise ValueError('检查记录版本不兼容。')
        if self.available():return self.db.get_setting('knowledge_relation_audits_backup')
        if self.db.conn.in_transaction:raise ValueError('请等待当前数据库操作结束。')
        backup=self.db.path.parent/'backups'/('before-relation-audits-'+uuid4().hex+'.sqlite');backup.parent.mkdir(exist_ok=True)
        with backup_connection(backup) as copy:self.db.conn.backup(copy)
        with _transaction(self.db) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_relation_audit_runs(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL UNIQUE,request_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,scope_json TEXT NOT NULL,scope_hash TEXT NOT NULL,created_at TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('open','completed','cancelled')))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_relation_audit_items(
                run_id TEXT NOT NULL REFERENCES knowledge_relation_audit_runs(run_id),ordinal INTEGER NOT NULL,
                result_json TEXT NOT NULL,result_hash TEXT NOT NULL,PRIMARY KEY(run_id,ordinal))''')
            conn.execute('''CREATE TRIGGER IF NOT EXISTS relation_audit_scope_immutable
                BEFORE UPDATE OF seq,run_id,request_key,request_hash,scope_json,scope_hash,created_at ON knowledge_relation_audit_runs
                BEGIN SELECT RAISE(ABORT,'audit scope immutable'); END''')
            conn.execute('''CREATE TRIGGER IF NOT EXISTS relation_audit_no_delete BEFORE DELETE ON knowledge_relation_audit_runs
                BEGIN SELECT RAISE(ABORT,'audit history immutable'); END''')
            for action in ('UPDATE','DELETE'):
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS relation_audit_items_no_{action.lower()} BEFORE {action} ON knowledge_relation_audit_items
                    BEGIN SELECT RAISE(ABORT,'audit observation immutable'); END''')
            for key,value in [('knowledge_relation_audits_version','1'),('knowledge_relation_audits_backup',str(backup))]:
                conn.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',(key,value,now()))
        return str(backup)

    def _require(self):
        if not self.available():raise ValueError('请先启用受支持版本的联系检查记录。')

    def start(self,selection,*,request_key):
        self._require()
        if not isinstance(request_key,str) or not 1<=len(request_key)<=128:raise ValueError('检查请求标识无效。')
        if not isinstance(selection,list) or not 1<=len(selection)<=25:raise ValueError('每次选择1至25条联系。')
        if any(type(s) is not dict or set(s)!={'relation_id','revision_id'} or any(not isinstance(v,str) or not v for v in s.values()) for s in selection):raise ValueError('联系选择无效。')
        if len({s['relation_id'] for s in selection})!=len(selection):raise ValueError('不能重复选择同一联系。')
        intent=digest(canonical(selection))
        with _transaction(self.db) as conn:
            prior=conn.execute('SELECT * FROM knowledge_relation_audit_runs WHERE request_key=?',(request_key,)).fetchone()
            if prior:
                if prior['request_hash']!=intent:raise ValueError('同一检查请求的选择已变化。')
                return self.get(prior['run_id'])['run_id']
            scope=[]
            for item in selection:
                record=self.relations.get(item['relation_id'])
                if record['revision_id']!=item['revision_id']:raise ValueError('联系列表已有变化，请刷新后重新选择。')
                scope.append({**item,'title':record['payload']['title']})
            body=canonical(scope);rid=uuid4().hex
            conn.execute('INSERT INTO knowledge_relation_audit_runs(run_id,request_key,request_hash,scope_json,scope_hash,created_at,state) VALUES(?,?,?,?,?,?,?)',
                         (rid,request_key,intent,body,digest(body),now(),'open'))
            return rid

    def get(self,identifier):
        self._require();row=self.db.query_one('SELECT * FROM knowledge_relation_audit_runs WHERE run_id=?',(identifier,))
        if row is None:raise ValueError('检查记录不存在。')
        try:
            if digest(row['scope_json'])!=row['scope_hash']:raise ValueError()
            scope=json.loads(row['scope_json'])
            if not isinstance(scope,list) or not 1<=len(scope)<=25 or row['state'] not in ('open','completed','cancelled'):raise ValueError()
            results=[]
            for item in self.db.query('SELECT * FROM knowledge_relation_audit_items WHERE run_id=? ORDER BY ordinal',(identifier,)):
                if digest(item['result_json'])!=item['result_hash']:raise ValueError()
                result=json.loads(item['result_json']);index=item['ordinal']
                if type(index) is not int or not 0<=index<len(scope):raise ValueError()
                if result['relation_id']!=scope[index]['relation_id'] or result['revision_id']!=scope[index]['revision_id'] or result['status'] not in LABELS:raise ValueError()
                results.append(result)
            if row['state']=='completed' and len(results)!=len(scope):raise ValueError()
            return dict(run_id=row['run_id'],seq=row['seq'],created_at=row['created_at'],state=row['state'],scope=scope,results=results)
        except (ValueError,TypeError,KeyError):raise ValueError('检查记录完整性验证失败。') from None

    def _inspect(self,item):
        result={**item,'checked_at':now(),'checks':[]}
        try:
            record=self.relations.get(item['relation_id'])
            if record['revision_id']!=item['revision_id']:
                result.update(status='outdated',reason='检查队列中的联系已有新版，请重新建立检查。');return result
            checks=self.relations.check_record(record,self.relations._source)
            for side,check in zip(record['payload']['sides'],checks):check['filename']=side['document']['filename']
            # External files cannot be locked by SQLite. Keep the precise observation time.
            result.update(checks=checks,status='passed' if all(c['valid'] for c in checks) else 'attention',reason='双方原文已检查；结果仅代表本次读取时的观察。')
        except (ValueError,OSError) as exc:result.update(status='error',reason=str(exc))
        result['checked_at']=now();return result

    def step(self,identifier,*,max_items=5,budget_seconds=10):
        self._require()
        if type(max_items) is not int or not 1<=max_items<=5 or not isinstance(budget_seconds,(int,float)) or not 0<budget_seconds<=15:raise ValueError('检查批次参数无效。')
        started=time.monotonic()
        with _transaction(self.db) as conn:
            run=self.get(identifier)
            if run['state']!='open':return run
            done={r[0] for r in conn.execute('SELECT ordinal FROM knowledge_relation_audit_items WHERE run_id=?',(identifier,))}
            count=0
            for index,item in enumerate(run['scope']):
                if index in done:continue
                if count and (count>=max_items or time.monotonic()-started>=budget_seconds):break
                result=self._inspect(item);body=canonical(result)
                conn.execute('INSERT INTO knowledge_relation_audit_items VALUES(?,?,?,?)',(identifier,index,body,digest(body)));count+=1
            total=conn.execute('SELECT COUNT(*) FROM knowledge_relation_audit_items WHERE run_id=?',(identifier,)).fetchone()[0]
            if total==len(run['scope']):conn.execute("UPDATE knowledge_relation_audit_runs SET state='completed' WHERE run_id=?",(identifier,))
            return self.get(identifier)

    def cancel(self,identifier):
        self._require()
        with _transaction(self.db) as conn:
            self.get(identifier)
            conn.execute("UPDATE knowledge_relation_audit_runs SET state='cancelled' WHERE run_id=? AND state='open'",(identifier,))
        return self.get(identifier)

    def recent(self, *, course_id=None, run_id=None):
        if not self.available():return []
        clauses=[]
        args=[]
        if run_id:
            clauses.append('r.run_id=?')
            args.append(run_id)
        if course_id is not None:
            # Every frozen side must still belong to this space. Filter before LIMIT.
            clauses.append('''NOT EXISTS (
                SELECT 1 FROM json_each(r.scope_json) s
                LEFT JOIN knowledge_relation_versions v
                    ON v.revision_id=json_extract(s.value,'$.revision_id')
                    AND v.relation_id=json_extract(s.value,'$.relation_id')
                LEFT JOIN documents a ON a.id=json_extract(v.payload_json,'$.sides[0].document.id')
                LEFT JOIN documents b ON b.id=json_extract(v.payload_json,'$.sides[1].document.id')
                WHERE a.course_id IS NOT ? OR b.course_id IS NOT ?)''')
            args.extend([course_id,course_id])
        sql='SELECT run_id,created_at,state FROM knowledge_relation_audit_runs r'
        if clauses:sql+=' WHERE '+' AND '.join(clauses)
        return [dict(r) for r in self.db.query(sql+' ORDER BY r.seq DESC LIMIT 20',args)]

    def latest_for(self,record):
        """SQL-only dated summary; intentionally never exposed as current validity."""
        if not self.available():return None
        rows=self.db.query('''SELECT i.result_json,i.result_hash FROM knowledge_relation_audit_items i
            JOIN knowledge_relation_audit_runs r ON r.run_id=i.run_id
            WHERE json_extract(i.result_json,'$.relation_id')=? ORDER BY json_extract(i.result_json,'$.checked_at') DESC,r.seq DESC LIMIT 1''',(record['relation_id'],))
        if not rows:return None
        row=rows[0]
        if digest(row['result_json'])!=row['result_hash']:raise ValueError('检查记录完整性验证失败。')
        result=json.loads(row['result_json'])
        result['record_updated']=result['revision_id']!=record['revision_id']
        return result

    def markdown(self,identifier):
        run=self.get(identifier)
        def esc(value):return str(value).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('|','\\|').replace('\r',' ').replace('\n',' ')
        lines=['# 知识联系来源检查报告','',f"创建时间（UTC）：{esc(run['created_at'])}",f"状态：{dict(open='未完成',completed='已完成',cancelled='已停止')[run['state']]}",
               f"范围：{len(run['scope'])}条，已检查{len(run['results'])}条。",'','历史观察不证明文件今后仍有效，也不证明联系结论正确。','',
               '| 联系 | 检查时间（UTC） | 结果 | 问题与说明 |','| --- | --- | --- | --- |']
        for result in run['results']:
            details='；'.join(c['filename']+'：'+c['reason'] for c in result['checks']) or result['reason']
            lines.append('| '+' | '.join(esc(v) for v in [result['title'],result['checked_at'],LABELS[result['status']],details])+' |')
        if len(run['results'])<len(run['scope']):lines.extend(['','未检查：'+ '、'.join(esc(s['title']) for s in run['scope'] if s['relation_id'] not in {r['relation_id'] for r in run['results']})])
        return '\n'.join(lines)+'\n'
