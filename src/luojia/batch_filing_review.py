"""Local review/apply/undo of a unified folder plan. No model requests."""
import json
from luojia.ai_task_store import canonical,now
from luojia.batch_filing import seal,check_seal
from luojia.organization import _transaction,_name


def filing_busy(db):
    daily=db.scalar("SELECT 1 FROM app_settings WHERE key LIKE 'daily.organization.batch.%' AND json_extract(value,'$.state') IN ('preparing','authorized','running')",(),None)
    calls=db.scalar("SELECT 1 FROM sqlite_master WHERE name='ai_org_calls'",(),None) and db.scalar("SELECT 1 FROM ai_org_calls WHERE state='dispatched'",(),None)
    batch=db.scalar("SELECT 1 FROM sqlite_master WHERE name='batch_filing_calls'",(),None) and db.scalar("SELECT 1 FROM batch_filing_calls c JOIN batch_filing_groups g ON g.group_id=c.group_id WHERE c.state='dispatched' OR (c.state='authorized' AND g.stopped=0)",(),None)
    return bool(daily or calls or batch)


class BatchFilingReview:
    def __init__(self,service):self.service=service;self.db=service.db;self.org=service.org

    def preview(self,gid,choices,targets):
        group=self.service.get(gid);rows,categories=self.service.latest_assignments(gid)
        allowed={r['document_id'] for r in rows};keys={c['key'] for c in categories}
        if type(choices) is not dict or any(type(i) is not int or i not in allowed for i in choices):raise ValueError('请选择已生成建议的资料。')
        if type(targets) is not dict or set(targets)!=keys:raise ValueError('文件夹方案不一致。')
        normalized={k:self.service._target(t,self.org.folder_tree()) for k,t in targets.items()}
        selected=[i for i,k in choices.items() if k is not None]
        if not selected or any(k is not None and k not in keys for k in choices.values()):raise ValueError('请选择要移动的资料及有效文件夹。')
        self.service._current(group['snapshot'],selected,check_folders=False)
        docs={d['id']:d for d in group['snapshot']['documents']};ai={r['document_id']:r['category'] for r in rows}
        items=[dict(document_id=i,filename=docs[i]['filename'],category=choices[i],ai_category=ai[i],target=normalized[choices[i]],before=docs[i]['before']) for i in sorted(selected)]
        return seal(dict(group_id=gid,items=items,targets=normalized,folders=self.org.folder_tree()))

    def apply(self,preview,*,request_key,confirmed=False):
        if confirmed is not True:raise ValueError('请确认以上文件夹和资料调整。')
        self.service._request_key(request_key);check_seal(preview)
        with _transaction(self.db) as c:
            old=c.execute('SELECT preview_json FROM batch_filing_receipts WHERE request_key=?',(request_key,)).fetchone()
            if old:
                if json.loads(old[0])!=preview:raise ValueError('同一执行请求内容已变化。')
                return request_key
            if self.db.scalar("SELECT 1 FROM batch_filing_calls WHERE group_id=? AND state='authorized'",(preview['group_id'],),None):raise ValueError('请先继续处理或取消尚未发送的任务，再整理已完成部分。')
            if filing_busy(self.db):raise ValueError('还有资料正在分析，请先等待或停止队列，再执行分类。')
            choices={i['document_id']:i['category'] for i in preview['items']}
            fresh=self.preview(preview['group_id'],choices,preview['targets'])
            if fresh!=preview:raise ValueError('原文或目录已变化，请重新预览。')
            from luojia.space_folders import SpaceFolders
            owner=None
            if SpaceFolders(self.db).available():
                owners={self.db.scalar('SELECT course_id FROM documents WHERE id=?',(x['document_id'],),None) for x in preview['items']}
                if len(owners)!=1 or None in owners:raise ValueError('请按资料空间分别确认整理，不能将不同空间资料归入同一目录。')
                owner=next(iter(owners))
            destinations={};operations=[]
            for item in preview['items']:
                target=item['target'];identity=canonical(target) if 'folder_id' in target else canonical(dict(name_key=_name(target['name'])[1],parent_id=target['parent_id']))
                if identity not in destinations:
                    if 'folder_id' in target:folder=target['folder_id']
                    else:
                        existing=c.execute('SELECT id FROM pkm_folders WHERE name_key=? AND parent_id IS ?'+(' AND course_id=?' if owner is not None else ''),(_name(target['name'])[1],target['parent_id'],owner) if owner is not None else (_name(target['name'])[1],target['parent_id'])).fetchone()
                        if existing:folder=existing[0]
                        else:
                            folder,operation=self.org.create_folder_on_connection(c,target['name'],target['parent_id'],course_id=owner);operations.append(operation)
                    destinations[identity]=folder
            for identity,folder in destinations.items():
                ids=[]
                for item in preview['items']:
                    t=item['target'];key=canonical(t) if 'folder_id' in t else canonical(dict(name_key=_name(t['name'])[1],parent_id=t['parent_id']))
                    if key==identity and item['before']['folder_id']!=folder:ids.append(item['document_id'])
                if ids:operations.append(self.org.edit_documents_on_connection(c,ids,move=True,folder_id=folder))
            c.execute('INSERT INTO batch_filing_receipts VALUES(?,?,?,?,?)',(request_key,preview['group_id'],canonical(preview),canonical(operations),now()))
        return request_key

    def history(self,gid):
        result=[]
        for row in self.db.query('SELECT * FROM batch_filing_receipts WHERE group_id=? ORDER BY rowid DESC',(gid,)):
            ops=json.loads(row['operations_json']);states=[self.db.query_one('SELECT undone_at FROM pkm_operations WHERE operation_id=?',(op,)) for op in ops]
            state='no_changes' if not ops else 'unavailable' if any(r is None for r in states) else 'undone' if all(r['undone_at'] for r in states) else 'partial' if any(r['undone_at'] for r in states) else 'completed'
            result.append({**dict(row),'state':state})
        return result

    def undo(self,key,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认撤销这次整理。')
        with _transaction(self.db) as c:
            row=c.execute('SELECT operations_json FROM batch_filing_receipts WHERE request_key=?',(key,)).fetchone()
            if row is None:raise ValueError('整理记录不存在。')
            ops=json.loads(row[0]);states=[c.execute('SELECT undone_at FROM pkm_operations WHERE operation_id=?',(op,)).fetchone() for op in ops]
            if not ops or all(r is not None and r['undone_at'] for r in states):return 0
            if any(r is None or r['undone_at'] for r in states):raise ValueError('部分调整已被单独撤销，请在资料管理核对。')
            if filing_busy(self.db):raise ValueError('还有资料正在分析，请等结束或停止队列后撤销。')
            for operation in reversed(ops):self.org.undo(operation,_conn=c)
        return len(ops)
