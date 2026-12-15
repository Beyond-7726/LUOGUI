"""Preview and apply verified organization proposals; no model or file writes."""
import json
from luojia.ai_suggestions import SuggestionService
from luojia.ai_task_store import canonical
from luojia.sources import text_hash
from luojia.suggestion_workspace import SuggestionWorkspace


class ClassificationPlan:
    def __init__(self,daily):
        self.daily=daily;self.db=daily.db;self.service=SuggestionService(self.db);self.workspace=SuggestionWorkspace(self.db)

    def candidates(self,batch):
        rows=[]
        with self.service.display_snapshot():
            for raw in self.daily.result_rows(batch):
                if raw['kind'] not in ('folder','tag') or raw['status']!='pending':continue
                row=self.service.get(raw['suggestion_id'])
                if row['evidence_valid']:rows.append(row)
        return rows

    @staticmethod
    def group_folders(rows):
        """Group exact normalized targets; conflicting documents require a choice."""
        from luojia.organization import _name
        by_doc={}
        for row in rows:
            if row['kind']!='folder':continue
            payload=json.loads(row['payload'])
            identity=canonical({'folder_id':payload['folder_id']}) if 'folder_id' in payload else canonical({'name_key':_name(payload['name'])[1],'parent_id':payload['parent_id']})
            by_doc.setdefault(row['document_id'],{}).setdefault(identity,row)
        conflicts={did for did,targets in by_doc.items() if len(targets)>1}
        groups={}
        for did,targets in by_doc.items():
            if did in conflicts:continue
            identity,row=next(iter(targets.items()))
            key=text_hash(identity)
            groups.setdefault(key,dict(key=key,payload=json.loads(row['payload']),members=[]))['members'].append(row)
        return list(groups.values()),conflicts

    def preview(self,batch,identifiers,*,edits=None):
        if not identifiers or len(identifiers)>100 or len(set(identifiers))!=len(identifiers):raise ValueError('请选择1至100项归类调整。')
        edits={} if edits is None else edits
        if type(edits) is not dict or any(i not in identifiers for i in edits):raise ValueError('修改内容与所选资料不一致。')
        normalized={}
        available={r['suggestion_id']:r for r in self.candidates(batch)}
        if any(i not in available for i in identifiers):raise ValueError('建议或原文已变化，请重新查看归类方案。')
        paths={r['id']:r['path'] for r in self.service.org.folder_tree()};items=[];moving=set()
        for identifier in identifiers:
            row=available[identifier];before=self.service.org.document_state(row['document_id'])
            if row['kind']=='folder':
                if row['document_id'] in moving:raise ValueError('同一资料只能选择一个目标分类。')
                moving.add(row['document_id'])
            effective=row
            if identifier in edits:
                if row['kind']!='folder':raise ValueError('这里只能修改文件夹位置。')
                payload=self.service._payload('folder',edits[identifier])
                effective={**row,'payload':canonical(payload)};normalized[identifier]=payload
            items.append(dict(suggestion_id=identifier,document_id=row['document_id'],filename=row['filename'] if 'filename' in row else self.db.scalar('SELECT filename FROM documents WHERE id=?',(row['document_id'],)),kind=row['kind'],
                before=before,current_folder=paths.get(before['folder_id'],'未分类'),target=self.workspace.describe(effective),reason=row['reason'],payload=json.loads(effective['payload']),context=json.loads(row['context']),effective_target=self.service._target(row['kind'],json.loads(effective['payload']))))
        plan=dict(batch=batch,items=items,edits=normalized)
        return {**plan,'hash':text_hash(canonical(plan))}

    def busy(self):
        if self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='batch_filing_calls'",(),None):
            from luojia.batch_filing_review import filing_busy
            if filing_busy(self.db):return True
        active=self.db.scalar("SELECT 1 FROM app_settings WHERE key LIKE ? AND json_extract(value,'$.state') IN ('preparing','authorized','running')",(self.daily.PREFIX+'%',),None)
        return bool(active or self.db.scalar("SELECT 1 FROM ai_org_calls WHERE state='dispatched'",(),None))

    def pending_work(self):
        daily=[]
        # Cancelled/finished batches can still contain a dispatched call after
        # an old process was interrupted. They must remain reachable here.
        for row in self.db.query('SELECT value FROM app_settings WHERE key LIKE ?',(self.daily.PREFIX+'%',)):
            state=json.loads(row[0]);identifier=state['id'];prefix='daily-'+identifier+'-'
            dispatched=self.db.scalar("SELECT 1 FROM ai_org_calls WHERE substr(grant_id,1,?)=? AND state='dispatched'",(len(prefix),prefix),None)
            if dispatched or state['state'] in ('preparing','authorized','running'):daily.append(identifier)
        filing=[]
        if self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='batch_filing_calls'",(),None):
            filing=[r['group_id'] for r in self.db.query("SELECT DISTINCT g.group_id FROM batch_filing_groups g JOIN batch_filing_calls c ON c.group_id=g.group_id WHERE c.state='dispatched' OR (c.state='authorized' AND g.stopped=0)")]
        return dict(daily=daily,filing=filing)

    def reconcile_pending(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认旧任务已中断，只修复状态，不重新发送。')
        repaired=[];waiting=[]
        for identifier in self.pending_work()['daily']:
            state=self.daily.state(identifier)
            if self.daily.running(identifier) or self.daily.owner_alive(state) is True:
                waiting.append('有任务的处理进程仍在运行，请先停止或等待结束。');continue
            try:self.daily.reconcile(identifier,confirmed=True);repaired.append(identifier)
            except ValueError as exc:waiting.append(str(exc))
        return dict(repaired=repaired,waiting=list(dict.fromkeys(waiting)))

    def stop_pending(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认停止未完成的分析，已完成的结果会保留。')
        pending=self.pending_work()
        for identifier in pending['daily']:self.daily.cancel(identifier)
        if pending['filing']:
            from luojia.batch_filing import BatchFiling
            service=BatchFiling(self.db)
            for identifier in pending['filing']:
                service.stop(identifier);service.cancel_pending(identifier,confirmed=True)
        return len(pending['daily'])+len(pending['filing'])

    def _require_idle(self):
        if self.busy():raise ValueError('还有资料正在分析，请等分析结束或先停止整理，再调整文件夹。')

    def apply(self,plan,*,confirmed=False):
        if confirmed is not True:raise ValueError('请先确认预览中的归类调整。')
        digest=text_hash(canonical({k:v for k,v in plan.items() if k!='hash'}))
        if digest!=plan['hash']:raise ValueError('方案已变化，请重新预览。')
        key='classification-'+digest
        edits=plan.get('edits',{})
        actions=[dict(suggestion_id=i['suggestion_id'],decision='modify_accept' if i['suggestion_id'] in edits else 'accept',confirm_move=True,**({'payload':edits[i['suggestion_id']]} if i['suggestion_id'] in edits else {})) for i in plan['items']]
        if not self.db.scalar('SELECT 1 FROM ai_org_review_requests WHERE request_key=?',(key,),None):
            current=self.preview(plan['batch'],[i['suggestion_id'] for i in plan['items']],edits=edits)
            if current['hash']!=digest:raise ValueError('资料归属或目标分类已变化，请重新预览。')
        result=self.service.review(request_key=key,actor='本机用户',actions=actions,_before_apply=self._require_idle)
        return dict(request_key=key,result=result)

    def history(self,limit=20):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('历史数量无效。')
        rows=self.db.query("SELECT request_key,result,created_at FROM ai_org_review_requests WHERE request_key LIKE 'classification-%' ORDER BY rowid DESC LIMIT ?",(limit,))
        result=[]
        for row in rows:
            items=json.loads(row['result']);ops=[op for item in items for op in item['operations']]
            records=[self.db.query_one('SELECT undone_at FROM pkm_operations WHERE operation_id=?',(op,)) for op in ops]
            if not ops:state='no_changes'
            elif any(r is None for r in records):state='unavailable'
            elif all(r['undone_at'] for r in records):state='undone'
            elif any(r['undone_at'] for r in records):state='partial'
            else:state='completed'
            docs=[dict(r) for r in self.db.query('SELECT DISTINCT s.document_id,d.filename FROM ai_org_review_events e JOIN ai_org_suggestions s ON s.suggestion_id=e.suggestion_id JOIN documents d ON d.id=s.document_id WHERE e.request_key=? ORDER BY s.document_id',(row['request_key'],))]
            result.append(dict(request_key=row['request_key'],created_at=row['created_at'],state=state,documents=docs,adjustments=len(items)))
        return result

    def undo(self,key):
        if not isinstance(key,str) or not key.startswith('classification-'):raise ValueError('归类记录无效。')
        with self.service.tasks.transaction() as conn:
            row=conn.execute('SELECT result FROM ai_org_review_requests WHERE request_key=?',(key,)).fetchone()
            if row is None:raise ValueError('归类记录不存在。')
            operations=[op for item in json.loads(row[0]) for op in item['operations']]
            if operations:
                records=[conn.execute('SELECT undone_at FROM pkm_operations WHERE operation_id=?',(op,)).fetchone() for op in operations]
                if all(r is not None and r['undone_at'] for r in records):return 0
                if any(r is None or r['undone_at'] for r in records):raise ValueError('部分调整已被撤销，请在操作历史中核对，不能再次整批撤销。')
            self._require_idle()
            for operation in reversed(operations):self.service.org.undo(operation,_conn=conn)
        return len(operations)
