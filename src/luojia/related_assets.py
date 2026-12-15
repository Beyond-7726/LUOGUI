"""Find saved work by document identity; never infer links from file names."""
import hashlib
import json
import sqlite3
from luojia.research_notes import ResearchNotes
from luojia.research_packs import ResearchPacks
from luojia.document_open import resolve_document


class RelatedAssets:
    def __init__(self, db):self.db=db

    def page(self, document_ids, *, before=None, limit=5):
        if type(document_ids) is not list or len(document_ids)>10000 or any(type(i) is not int or i<=0 for i in document_ids):raise ValueError('资料范围无效。')
        if type(limit) is not int or not 1<=limit<=10:raise ValueError('每页显示数量无效。')
        if before is not None and (type(before) not in (list,tuple) or len(before)!=3 or any(type(v) is not str or len(v)>128 for v in before) or before[1] not in ('note','pack')):raise ValueError('请重新打开相关成果列表。')
        if not document_ids:return dict(items=[],more=False,cursor=None)
        wanted=json.dumps(sorted(set(document_ids)));parts=[];args=[]
        if ResearchNotes(self.db).available():
            parts.append("""SELECT 'note' kind,n.note_id id,n.revision_id,n.revision,n.created_at,
                json_extract(CASE WHEN json_valid(n.payload_json) THEN n.payload_json ELSE '{}' END,'$.title') title FROM research_note_versions n
                WHERE n.revision=(SELECT MAX(x.revision) FROM research_note_versions x WHERE x.note_id=n.note_id)
                AND COALESCE(json_extract(CASE WHEN json_valid(n.payload_json) THEN n.payload_json ELSE '{}' END,'$.deleted'),0)=0
                AND EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(n.payload_json) THEN n.payload_json ELSE '{}' END,'$.snapshot.citations') c
                JOIN json_each(?) w ON json_extract(CASE WHEN c.type='object' THEN c.value ELSE '{}' END,'$.document_id')=w.value)""")
            args.append(wanted)
        if ResearchPacks(self.db).available() and self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='research_pack_versions'"):
            safe="CASE WHEN json_valid(p.payload_json) THEN p.payload_json ELSE '{}' END"
            asset="CASE WHEN a.type='object' THEN a.value ELSE '{}' END"
            parts.append(f"""SELECT 'pack' kind,p.pack_id id,p.revision_id,p.revision,p.created_at,
                json_extract({safe},'$.title') title FROM research_pack_versions p
                WHERE p.revision=(SELECT MAX(x.revision) FROM research_pack_versions x WHERE x.pack_id=p.pack_id)
                AND json_extract({safe},'$.status')='active'
                AND EXISTS(SELECT 1 FROM json_each({safe},'$.assets') a WHERE
                  (json_extract({asset},'$.ref.kind')='note' AND EXISTS(
                    SELECT 1 FROM json_each({asset},'$.record.payload.snapshot.citations') c JOIN json_each(?) w
                    ON json_extract(CASE WHEN c.type='object' THEN c.value ELSE '{{}}' END,'$.document_id')=w.value))
                  OR (json_extract({asset},'$.ref.kind')='relation' AND EXISTS(
                    SELECT 1 FROM json_each({asset},'$.record.payload.sides') s JOIN json_each(?) w
                    ON json_extract(CASE WHEN s.type='object' THEN s.value ELSE '{{}}' END,'$.document.id')=w.value)))""")
            args.extend([wanted,wanted])
        if not parts:return dict(items=[],more=False,cursor=None)
        sql='SELECT * FROM ('+' UNION ALL '.join(parts)+')'
        if before is not None:sql+=' WHERE (created_at,kind,id)<(?,?,?)';args.extend(before)
        rows=self.db.query(sql+' ORDER BY created_at DESC,kind DESC,id DESC LIMIT ?',[*args,limit+1])
        items=[dict(r) for r in rows[:limit]]
        return dict(items=items,more=len(rows)>limit,cursor=[items[-1][k] for k in ('created_at','kind','id')] if items else None)

    def load(self, kind, identifier, revision_id):
        if kind=='note':return ResearchNotes(self.db).get(identifier,revision_id)
        if kind=='pack':return ResearchPacks(self.db).get(identifier,revision_id)
        raise ValueError('成果类型无效。')

    def source_status(self, kind, identifier, revision_id, *, max_bytes=50*1024*1024):
        """Bounded byte checks, without parsing, model calls or source table writes."""
        record=self.load(kind,identifier,revision_id)
        assets=[dict(ref=dict(kind='note'),record=record)] if kind=='note' else record['payload']['assets']
        bindings=[]
        for asset in assets:
            p=asset['record']['payload']
            if asset['ref']['kind']=='note':
                for c in (p['snapshot'] or {}).get('citations',[]):
                    did=c.get('document_id');binding=p['source_bindings'].get(str(did))
                    bindings.append((did,binding))
            else:
                bindings.extend((s['document']['id'],{k:s['document'][k] for k in ('id','file_hash','course_id','filename')}) for s in p['sides'])
        states=[];seen=set();used=0
        for did,binding in bindings:
            identity=json.dumps([did,binding],sort_keys=True)
            if identity in seen:continue
            seen.add(identity);state=dict(document_id=did,status='unverified',reason='保存时的来源信息不足，请核对历史引用。')
            current=self.db.query_one('SELECT id,file_hash,course_id,filename FROM documents WHERE id=?',(did,)) if type(did) is int else None
            if current is None:state.update(status='missing',reason='原资料已删除，历史内容仍保留。')
            elif binding is not None and dict(current)!=binding:state.update(status='changed',reason='资料版本或归属已变化，请重新核对来源。')
            elif binding and isinstance(binding.get('file_hash'),str) and len(binding['file_hash'])==64:
                target=resolve_document(did,db=self.db)
                if not target.ok:state.update(status='missing',reason=target.message+'；历史内容仍保留。')
                else:
                    try:
                        stat=target.path.stat()
                        if used+stat.st_size>max_bytes:state['reason']='资料较大，本次未核对全部文件；历史内容仍可阅读。'
                        else:
                            h=hashlib.sha256();total=0
                            with target.path.open('rb') as f:
                                while block:=f.read(1024*1024):
                                    total+=len(block);used+=len(block)
                                    if used>max_bytes:raise ValueError()
                                    h.update(block)
                            after=target.path.stat()
                            if (stat.st_size,stat.st_mtime_ns)!=(after.st_size,after.st_mtime_ns) or total!=stat.st_size:state.update(status='changed',reason='核对期间文件发生变化，请重试。')
                            elif h.hexdigest()!=binding['file_hash']:state.update(status='changed',reason='原资料内容已修改，当前只能保留历史引用。')
                            else:state.update(status='matched',reason='原文件与保存版本一致；不代表回答或结论正确。')
                    except (OSError,ValueError):state['reason']='当前文件暂时无法完成核对，历史内容仍保留。'
            states.append(state)
        return states

    def continue_note(self, identifier, revision_id):
        repo=ResearchNotes(self.db);record=repo.get(identifier,revision_id)
        checks=repo.check(identifier,revision_id)
        if not checks or not all(c['valid'] for c in checks):raise ValueError('原资料缺失、内容变化或引用无法核对，请先查看历史引用；尚未开始新问答。')
        ids=sorted({c['document_id'] for c in checks})
        if len(ids)>50:raise ValueError('这份笔记引用资料较多，请先选择最多50份资料。')
        expected={str(i):record['payload']['source_bindings'][str(i)] for i in ids}
        from luojia.reading_workspace import ReadingWorkspace
        sid=ReadingWorkspace(self.db).new_chat(dict(document_ids=ids),expected_bindings=expected)
        return dict(session_id=sid,document_ids=ids,question=record['payload']['snapshot']['question'])
