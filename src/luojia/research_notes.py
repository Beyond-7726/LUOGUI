"""Independent, immutable answer snapshots with append-only personal revisions."""
from copy import deepcopy
from datetime import datetime,timezone,timedelta
import hashlib,json,sqlite3
from uuid import uuid4

from luojia.saved_searches import SavedSearches,canonical,digest
from luojia.db import backup_connection


def study_text(record):
    """Return display/export text for a structured study note, preserving its stored body."""
    raw = record['body']
    if record['payload']['snapshot'] is not None or not raw.lstrip().startswith('{'):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get('kind') != 'study_artifact':
        return None
    try:
        result = data['result']
        docs = {d['id']: d['filename'] for d in data['documents']}
        lines = ['学习目标', data['goal'], '', '内容概述', result['overview']]
        def add_outline(nodes, depth=0):
            for node in nodes:
                lines.append('　' * depth + '• ' + node['title'])
                if depth < 2:
                    add_outline(node['children'], depth+1)
        if result.get('outline'):
            lines.extend(['', '复习提纲'])
            add_outline(result['outline'])
        for section in result.get('sections', []):
            lines.extend(['', section['title'], section['summary']])
            lines.extend('• ' + point for point in section['points'])
        if result.get('concepts'):
            lines.extend(['', '核心概念'])
            for c in result['concepts']:
                lines.append(c['term'] + '　' + c['definition'] + '  ' + ' '.join(c['refs']))
        if result.get('relations'):
            lines.extend(['', '知识联系'])
            for r in result['relations']:
                lines.append(r['from'] + ' → ' + r['to'] + '　' + r['basis'])
        for key, label in [('must_master', '复习重点'), ('unresolved', '待补充或核实')]:
            if result.get(key):
                lines.extend(['', label])
                lines.extend('• ' + text for text in result[key])
        if record['payload']['note']:
            lines.extend(['', '个人笔记', record['payload']['note']])
        lines.extend(['', '原文摘录'])
        for c in result['citations']:
            lines.extend([c['ref'] + ' · ' + docs[c['document_id']], c['quote'], ''])
        return '\n'.join(lines)
    except (KeyError, TypeError, AttributeError):
        return '这份学习成果的格式不完整，请查看历史版本。原始记录已保留。'


class ResearchNotes:
    def __init__(self,db):self.db=db

    def available(self):
        return bool(self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='research_note_versions'"))

    def ready(self):
        return self.available() and self.db.get_setting('knowledge_notes_schema_version')=='2' and self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name IN ('research_note_catalog','research_note_tags','research_note_location','research_note_updated','research_note_tag_lookup')")==5

    @staticmethod
    def fingerprint(snapshot):
        keys=('message_id','session_id','question_id','question','answer','citations','model','message_created_at')
        return digest(canonical({k:snapshot[k] for k in keys}))

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请确认启用成果保存。')
        if self.ready():return self.db.get_setting('research_notes_backup')
        if self.db.get_setting('research_notes_schema_version') not in ('','1'):raise ValueError('研究笔记版本不兼容。')
        if self.db.conn.in_transaction:raise ValueError('请等待当前数据库操作完成。')
        directory=self.db.path.parent/'backups';directory.mkdir(exist_ok=True)
        backup=directory/('before-saved-assets-'+uuid4().hex+'.sqlite')
        with backup_connection(backup) as copy:self.db.conn.backup(copy)
        self.db.set_setting('research_notes_backup',str(backup))
        SavedSearches(self.db).install()
        with SavedSearches(self.db)._tx() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS research_note_versions(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,note_id TEXT NOT NULL,revision INTEGER NOT NULL,
                revision_id TEXT NOT NULL UNIQUE,parent_id TEXT UNIQUE,request_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,payload_json TEXT NOT NULL,payload_hash TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(note_id,revision))''')
            for action in ('UPDATE','DELETE'):
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS research_notes_no_{action.lower()}
                    BEFORE {action} ON research_note_versions BEGIN SELECT RAISE(ABORT,'research version is immutable'); END''')
            conn.execute("INSERT OR IGNORE INTO app_settings VALUES('research_notes_schema_version','1',?)",(self._now(),))
        from luojia.note_schema import install
        install(self.db)
        return str(backup)

    @staticmethod
    def _now():return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def display_time(value):
        return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')

    @staticmethod
    def _validate_text(title,note):
        if not isinstance(title,str) or not title.strip() or len(title)>160:raise ValueError('标题为1至160字。')
        if not isinstance(note,str) or len(note)>4000:raise ValueError('个人备注最多4000字。')

    def preview_message(self,message_id):
        if type(message_id) is not int or message_id<=0:raise ValueError('回答编号无效。')
        row=self.db.query_one('SELECT * FROM messages WHERE id=?',(message_id,))
        if not row or row['role']!='assistant' or row['status']!='ok' or not row['content'].strip():
            raise ValueError('只能保存已成功生成且非空的回答。')
        question=self.db.query_one("SELECT id,content FROM messages WHERE session_id=? AND id<? AND role='user' ORDER BY id DESC LIMIT 1",(row['session_id'],message_id))
        try:
            citations=json.loads(row['citations_json'] or '[]')
            if type(citations) is not list or len(citations)>50:raise ValueError()
            for cite in citations:
                if type(cite) is not dict or type(cite.get('document_id')) is not int or cite['document_id']<=0:raise ValueError()
                if type(cite.get('index')) is not int or cite['index']<=0 or not isinstance(cite.get('excerpt'),str):raise ValueError()
            trace=json.loads(row['trace_json'] or '{}')
            if type(trace) is not dict:raise ValueError()
        except (ValueError,TypeError):raise ValueError('原回答引用格式无效，未保存。') from None
        session=self.db.query_one('SELECT title,course_scope,course_ids_json FROM sessions WHERE id=?',(row['session_id'],))
        snapshot=dict(message_id=message_id,session_id=row['session_id'],question_id=question['id'] if question else None,
            question=question['content'] if question else '',answer=row['content'],citations=citations,
            model=row['model'],message_created_at=row['created_at'],mode='agent' if trace.get('agent') else 'rag',
            session=dict(session) if session else None)
        return {'snapshot':snapshot,'snapshot_hash':digest(canonical(snapshot))}

    def _decode(self,row):
        if row is None:raise ValueError('笔记不存在。')
        try:
            if digest(row['payload_json'])!=row['payload_hash']:raise ValueError()
            p=json.loads(row['payload_json']);s=p['snapshot']
            if type(p['format_version']) is not int:raise ValueError()
            if p['created_at']!=row['created_at'] or digest(canonical(s))!=p['snapshot_hash']:raise ValueError()
            self._validate_text(p['title'],p['note'])
            if (p['kind'],p['format_version'])==('answer_research_note',1):
                body=s['answer'];kind='ai_answer'
            elif (p['kind'],p['format_version'])==('knowledge_note',2):
                body=p['body'];kind=p['content_kind']
                if type(body) is not str or not body.strip() or len(body)>100000:raise ValueError()
                if kind not in ('ai_answer','user_edited_note','manual_note'):raise ValueError()
                if type(p.get('deleted',False)) is not bool:raise ValueError()
                stamp=datetime.fromisoformat(p['created_at'])
                if stamp.tzinfo is None or stamp.utcoffset()!=timedelta(0):raise ValueError()
            else:raise ValueError()
            if s is None:
                if kind!='manual_note' or p['source_bindings']!={}:raise ValueError()
            else:
                if kind=='manual_note' or type(s) is not dict:raise ValueError()
                for key in ('message_id','session_id'):
                    if type(s[key]) is not int or s[key]<=0:raise ValueError()
                if s['question_id'] is not None and (type(s['question_id']) is not int or s['question_id']<=0):raise ValueError()
                if type(s['answer']) is not str or type(s['question']) is not str or type(s['citations']) is not list or len(s['citations'])>50:raise ValueError()
                ids=set()
                for cite in s['citations']:
                    if type(cite) is not dict or type(cite.get('document_id')) is not int or cite['document_id']<=0 or type(cite.get('index')) is not int or cite['index']<=0 or type(cite.get('excerpt')) is not str:raise ValueError()
                    if cite.get('page_no') is not None and (type(cite['page_no']) is not int or cite['page_no']<=0):raise ValueError()
                    ids.add(str(cite['document_id']))
                if type(p['source_bindings']) is not dict or set(p['source_bindings'])!=ids:raise ValueError()
                for did,binding in p['source_bindings'].items():
                    if binding is not None and (type(binding) is not dict or binding.get('id')!=int(did)):raise ValueError()
                if kind=='ai_answer' and body!=s['answer']:raise ValueError()
            return dict(note_id=row['note_id'],revision_id=row['revision_id'],revision=row['revision'],seq=row['seq'],payload=p,body=body,content_kind=kind)
        except (KeyError,ValueError,TypeError,AttributeError):raise ValueError('笔记完整性验证失败，未显示内容。') from None

    def get(self,note_id,revision_id=None):
        rows=self.db.query('SELECT * FROM research_note_versions WHERE note_id=? ORDER BY revision',(note_id,))
        previous=None;selected=None
        for row in rows:
            value=self._decode(row)
            if row['revision']!=(previous['revision']+1 if previous else 1) or row['parent_id']!=(previous['revision_id'] if previous else None):raise ValueError('笔记版本链不完整。')
            if previous:
                if previous['content_kind']=='user_edited_note' and value['content_kind']=='ai_answer':raise ValueError('用户编辑状态不能被重置。')
                for key in ('snapshot','snapshot_hash','source_bindings'):
                    if canonical(value['payload'][key])!=canonical(previous['payload'][key]):raise ValueError('原始来源被修改。')
            previous=value
            if revision_id is None or value['revision_id']==revision_id:selected=value
        if selected is None:raise ValueError('笔记不存在。')
        return selected

    def organization(self,note_id):
        row=self.db.query_one('SELECT * FROM research_note_catalog WHERE note_id=?',(note_id,))
        if not row:raise ValueError('笔记尚未升级，请先启用新版笔记。')
        anchor=self.db.query_one('SELECT note_id,revision FROM research_note_versions WHERE revision_id=?',(row['anchor_revision_id'],))
        if not anchor or anchor['note_id']!=note_id or anchor['revision']!=1:raise ValueError('笔记身份登记异常。')
        return dict(row)

    def tag_ids(self,note_id):
        return [r[0] for r in self.db.query('SELECT tag_id FROM research_note_tags WHERE note_id=? ORDER BY tag_id',(note_id,))]

    def saved_for_message(self,message_id):
        if not self.ready():return None
        row=self.db.query_one('SELECT * FROM research_note_catalog WHERE canonical_answer_id=?',(message_id,))
        if row:
            n=self.get(row['note_id']);s=n['payload']['snapshot']
            if s is None or s['message_id']!=message_id or self.fingerprint(s)!=row['canonical_answer_hash']:raise ValueError('笔记来源身份不一致。')
            return n
        return None

    def _location(self,course_id,folder_id,tag_ids):
        if len(tag_ids)>100 or any(type(t) is not int or t<=0 for t in tag_ids):raise ValueError('请选择有效标签，最多100个。')
        for table,value in [('courses',course_id),('pkm_folders',folder_id),*[('pkm_tags',t) for t in tag_ids]]:
            if value is not None and (type(value) is not int or value<=0 or not self.db.scalar('SELECT 1 FROM '+table+' WHERE id=?',(value,),None)):raise ValueError('所选知识库、文件夹或标签已不存在。')

    def _organize(self,conn,note_id,course_id,folder_id,tag_ids,stamp):
        self._location(course_id,folder_id,tag_ids)
        conn.execute('UPDATE research_note_catalog SET course_id=?,folder_id=?,updated_at=?,organization_revision=organization_revision+1 WHERE note_id=?',(course_id,folder_id,stamp,note_id))
        conn.execute('DELETE FROM research_note_tags WHERE note_id=?',(note_id,))
        conn.executemany('INSERT INTO research_note_tags VALUES(?,?)',[(note_id,t) for t in sorted(set(tag_ids))])

    def _insert(self,conn,*,note_id,revision,parent_id,request_key,request_hash,payload):
        body=canonical(payload)
        if len(body.encode('utf8'))>2*1024*1024:raise ValueError('笔记超过2MiB，请减少保存内容。')
        identifier=uuid4().hex
        conn.execute('''INSERT INTO research_note_versions(note_id,revision,revision_id,parent_id,request_key,request_hash,payload_json,payload_hash,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)''',(note_id,revision,identifier,parent_id,request_key,request_hash,body,digest(body),payload['created_at']))
        return identifier

    def _prior(self,conn,key,intent):
        if not isinstance(key,str) or not 1<=len(key)<=128:raise ValueError('保存请求标识无效。')
        row=conn.execute('SELECT * FROM research_note_versions WHERE request_key=?',(key,)).fetchone()
        if row:
            if row['request_hash']!=intent:raise ValueError('同一保存请求的内容已变化。')
            return self._decode(row)

    def save_message(self,*,request_key,message_id,expected_snapshot_hash,title,note='',body=None,course_id=None,folder_id=None,tag_ids=(),as_copy=False):
        return self._save(request_key=request_key,message_id=message_id,expected_snapshot_hash=expected_snapshot_hash,title=title,note=note,body=body,course_id=course_id,folder_id=folder_id,tag_ids=tag_ids,as_copy=as_copy)

    def create(self,*,request_key,title,body,course_id=None,folder_id=None,tag_ids=()):
        return self._save(request_key=request_key,title=title,body=body,course_id=course_id,folder_id=folder_id,tag_ids=tag_ids)

    def _save(self,*,request_key,title,body=None,note='',message_id=None,expected_snapshot_hash=None,course_id=None,folder_id=None,tag_ids=(),as_copy=False):
        if not self.ready():raise ValueError('请先启用新版笔记。')
        self._validate_text(title,note)
        if type(as_copy) is not bool:raise ValueError('副本选择无效。')
        intent=digest(canonical(dict(title=title,body=body,note=note,message_id=message_id,expected=expected_snapshot_hash,course_id=course_id,folder_id=folder_id,tag_ids=sorted(set(tag_ids)),as_copy=as_copy)))
        with SavedSearches(self.db)._tx() as conn:
            previous=self._prior(conn,request_key,intent)
            if previous:return previous['note_id']
            preview=self.preview_message(message_id) if message_id is not None else None
            s=preview['snapshot'] if preview else None
            if preview and preview['snapshot_hash']!=expected_snapshot_hash:raise ValueError('原回答或引用已变化，请重新查看后保存。')
            if s and not as_copy:
                old=self.saved_for_message(message_id)
                if old:
                    if self.fingerprint(old['payload']['snapshot'])!=self.fingerprint(s):raise ValueError('同一回答的来源内容已变化。')
                    return old['note_id']
            self._location(course_id,folder_id,tag_ids)
            bindings={}
            for cite in (s or {}).get('citations',[]):
                d=self.db.query_one('SELECT id,file_hash,course_id,filename FROM documents WHERE id=?',(cite['document_id'],))
                bindings[str(cite['document_id'])]=dict(d) if d else None
            actual=s['answer'] if body is None and s else body
            stamp=self._now();identifier=uuid4().hex
            p=dict(kind='knowledge_note',format_version=2,title=title.strip(),note=note,body=actual,
                content_kind='manual_note' if s is None else 'ai_answer' if actual==s['answer'] else 'user_edited_note',
                snapshot=s,snapshot_hash=digest(canonical(s)),source_bindings=bindings,created_at=stamp,
                provenance='独立笔记；AI回答及引用为历史快照，文档Hash仅在保存时绑定，不代表结论正确。')
            rid=self._insert(conn,note_id=identifier,revision=1,parent_id=None,request_key=request_key,request_hash=intent,payload=p)
            self.get(identifier)
            conn.execute('INSERT INTO research_note_catalog VALUES(?,?,?,?,?,?,?,?,?)',(identifier,rid,message_id if s and not as_copy else None,self.fingerprint(s) if s and not as_copy else None,course_id,folder_id,0,stamp,stamp))
            conn.executemany('INSERT INTO research_note_tags VALUES(?,?)',[(identifier,t) for t in sorted(set(tag_ids))])
            return identifier

    def revise(self,note_id,*,expected_revision_id,request_key,title,note='',body=None,organization=None):
        self._validate_text(title,note)
        intent=digest(canonical(dict(note_id=note_id,expected=expected_revision_id,title=title,note=note,body=body,organization=organization)))
        with SavedSearches(self.db)._tx() as conn:
            previous=self._prior(conn,request_key,intent)
            if previous:return previous['revision_id']
            old=self.get(note_id);cat=self.organization(note_id)
            if old['revision_id']!=expected_revision_id:raise ValueError('笔记已被更新，请刷新后编辑。')
            if old['payload'].get('deleted'):raise ValueError('请先恢复笔记再编辑。')
            p=deepcopy(old['payload']);actual=old['body'] if body is None else body
            kind='manual_note' if p['snapshot'] is None else 'user_edited_note' if old['content_kind']=='user_edited_note' or actual!=p['snapshot']['answer'] else 'ai_answer'
            p.update(kind='knowledge_note',format_version=2,title=title.strip(),body=actual,content_kind=kind,note=note,created_at=self._now())
            rid=self._insert(conn,note_id=note_id,revision=old['revision']+1,parent_id=old['revision_id'],request_key=request_key,request_hash=intent,payload=p)
            self.get(note_id)
            conn.execute('UPDATE research_note_catalog SET updated_at=? WHERE note_id=?',(p['created_at'],note_id))
            if organization is not None:
                if organization['expected']!=cat['organization_revision']:raise ValueError('笔记位置已更新，请刷新后再试。')
                self._organize(conn,note_id,organization['course_id'],organization['folder_id'],organization['tag_ids'],p['created_at'])
            return rid

    def copy_note(self,note_id,*,request_key,expected_revision_id):
        intent=digest(canonical(dict(copy=note_id,expected=expected_revision_id)))
        with SavedSearches(self.db)._tx() as conn:
            previous=self._prior(conn,request_key,intent)
            if previous:return previous['note_id']
            old=self.get(note_id);cat=self.organization(note_id)
            if old['revision_id']!=expected_revision_id:raise ValueError('笔记已变化，请重新查看。')
            p=deepcopy(old['payload']);stamp=self._now()
            p.update(kind='knowledge_note',format_version=2,title=(p['title'][:156]+'（副本）'),body=old['body'],content_kind=old['content_kind'],deleted=False,created_at=stamp)
            nid=uuid4().hex
            rid=self._insert(conn,note_id=nid,revision=1,parent_id=None,request_key=request_key,request_hash=intent,payload=p)
            self.get(nid)
            conn.execute('INSERT INTO research_note_catalog VALUES(?,?,?,?,?,?,?,?,?)',(nid,rid,None,None,cat['course_id'],cat['folder_id'],0,stamp,stamp))
            conn.executemany('INSERT INTO research_note_tags VALUES(?,?)',[(nid,t) for t in self.tag_ids(note_id)])
            return nid

    def set_deleted(self,note_id,*,expected_revision_id,request_key,deleted=True):
        if type(deleted) is not bool:raise ValueError('删除状态无效。')
        intent=digest(canonical(dict(note_id=note_id,expected=expected_revision_id,deleted=deleted)))
        with SavedSearches(self.db)._tx() as conn:
            previous=self._prior(conn,request_key,intent)
            if previous:return previous['revision_id']
            old=self.get(note_id)
            if old['revision_id']!=expected_revision_id:raise ValueError('笔记已变化，请刷新。')
            p=deepcopy(old['payload']);p.update(kind='knowledge_note',format_version=2,body=old['body'],content_kind=old['content_kind'],deleted=deleted,created_at=self._now())
            rid=self._insert(conn,note_id=note_id,revision=old['revision']+1,parent_id=old['revision_id'],request_key=request_key,request_hash=intent,payload=p)
            self.get(note_id)
            # Trash keeps content/canonical identity; release current location, never source files.
            if deleted:self._organize(conn,note_id,None,None,(),p['created_at'])
            else:conn.execute('UPDATE research_note_catalog SET updated_at=? WHERE note_id=?',(p['created_at'],note_id))
            return rid

    def page(self,*,query='',before=0,limit=25,offset=0,course_id=None,folder_id=None,tag_ids=(),sort='updated',deleted=False,unfiled=False,include_descendants=False):
        if not isinstance(query,str) or len(query)>100 or type(limit) is not int or not 1<=limit<=25 or type(before) is not int or before<0 or type(offset) is not int or offset<0:raise ValueError('搜索或分页参数无效。')
        if sort not in ('updated','created'):raise ValueError('排序无效。')
        self._location(course_id,folder_id,tag_ids)
        sql="""SELECT n.* FROM research_note_versions n JOIN research_note_catalog c ON c.note_id=n.note_id
            WHERE n.revision=(SELECT MAX(x.revision) FROM research_note_versions x WHERE x.note_id=n.note_id)
            AND COALESCE(json_extract(n.payload_json,'$.deleted'),0)=?"""
        args=[int(deleted)]
        if before:sql+=' AND n.seq<?';args.append(before)
        if course_id is not None:sql+=' AND c.course_id=?';args.append(course_id)
        if unfiled:
            if folder_id is not None:raise ValueError('不能同时选择文件夹和未分类。')
            sql+=' AND c.folder_id IS NULL'
        elif folder_id is not None:
            if include_descendants:
                sql+=' AND c.folder_id IN (WITH RECURSIVE branch(id) AS (SELECT ? UNION SELECT f.id FROM pkm_folders f JOIN branch b ON f.parent_id=b.id) SELECT id FROM branch)'
            else:sql+=' AND c.folder_id=?'
            args.append(folder_id)
        for tag in sorted(set(tag_ids)):
            sql+=' AND EXISTS(SELECT 1 FROM research_note_tags t WHERE t.note_id=n.note_id AND t.tag_id=?)';args.append(tag)
        if query:
            sql+=""" AND instr(lower(COALESCE(json_extract(n.payload_json,'$.title'),'')||char(10)||
                COALESCE(json_extract(n.payload_json,'$.body'),json_extract(n.payload_json,'$.snapshot.answer'),'')||char(10)||
                COALESCE(json_extract(n.payload_json,'$.note'),'')||char(10)||COALESCE(json_extract(n.payload_json,'$.snapshot.question'),'')||char(10)||
                COALESCE((SELECT group_concat(json_extract(j.value,'$.filename'),char(10)) FROM json_each(n.payload_json,'$.snapshot.citations') j),'')||char(10)||
                COALESCE((SELECT group_concat(t.name,char(10)) FROM research_note_tags nt JOIN pkm_tags t ON t.id=nt.tag_id WHERE nt.note_id=n.note_id),'')),lower(?))>0""";args.append(query)
        rows=self.db.query(sql+' ORDER BY c.'+('updated_at' if sort=='updated' else 'created_at')+' DESC,n.note_id DESC LIMIT ? OFFSET ?',[*args,limit+1,offset])
        return [self.get(r['note_id']) for r in rows[:limit]],len(rows)>limit

    def versions(self,note_id):
        return [self._decode(r) for r in self.db.query('SELECT * FROM research_note_versions WHERE note_id=? ORDER BY revision DESC',(note_id,))]

    def check(self,note_id,revision_id=None):
        from luojia.original_preview import read_original
        record=self.get(note_id,revision_id);p=record['payload'];result=[];sources={}
        for cite in (p['snapshot'] or {}).get('citations',[]):
            did=cite['document_id']
            if did not in sources:
                binding=p['source_bindings'].get(str(did))
                try:
                    current=self.db.query_one('SELECT id,file_hash,course_id,filename FROM documents WHERE id=?',(did,))
                    if binding is None or current is None:raise ValueError('原资料缺失，保留历史引用快照。')
                    if dict(current)!=binding:raise ValueError('文档身份或保存时版本已变化，不能确认当前来源。')
                    if not isinstance(binding['file_hash'],str) or len(binding['file_hash'])!=64:raise ValueError('保存时未绑定有效文件Hash，仅保留历史引用。')
                    original=read_original(self.db,did)
                    if hashlib.sha256(original.data).hexdigest()!=binding['file_hash']:raise ValueError('当前文件与保存时版本不一致。')
                    after=self.db.query_one('SELECT id,file_hash,course_id,filename FROM documents WHERE id=?',(did,))
                    if after is None or dict(after)!=binding:raise ValueError('核验期间资料身份已变化，请重新核验。')
                    text='\n'.join(s.text for s in original.parsed.sections) if original.parsed else ''
                    sources[did]={'text':text}
                except (ValueError,OSError) as exc:sources[did]={'error':str(exc)}
            source=sources[did];item={'index':cite['index'],'document_id':did,'valid':False}
            if source.get('error'):item['reason']=source['error']
            elif not cite['excerpt'] or cite['excerpt'] not in source['text']:
                item['reason']='历史摘录未在当前解析原文中完整找到，请手工核查。'
            else:item.update(valid=True,reason='本次已在当前原文中找到该历史摘录；不验证AI结论。')
            result.append(item)
        return result

    def continue_research(self,note_id):
        if getattr(self.db,'s5_retriever',None) is None:
            raise ValueError('当前限定资料问答尚未启用，可搜索或导出笔记后继续普通问答。')
        checks=self.check(note_id)
        if not checks or not all(c['valid'] for c in checks):raise ValueError('请先核实全部引用；无引用或来源失效时不能自动扩大问答范围。')
        from luojia.scoped_workspace import new_scoped_chat
        return new_scoped_chat(self.db,{'document_ids':sorted({c['document_id'] for c in checks})})

    def export_markdown(self,note_id,revision_id=None):
        record=self.get(note_id,revision_id);p=record['payload'];s=p['snapshot'] or dict(question='',answer='',citations=[])
        report=study_text(record)
        if report is not None:
            return ('# '+p['title']+'\n\n'+'\n'.join('    '+line for line in report.splitlines())).encode('utf8')
        lines=['# '+p['title'],'','> '+('用户手动笔记。' if p['snapshot'] is None else 'AI回答来源的独立笔记；未核验当前原文，不代表结论已证实。'),
               '','## 笔记正文','',record['body'],'',f"版本：{record['revision']} · 保存时间（北京时间）：{self.display_time(p['created_at'])}",'','## 原始问题','',s['question'],
               '','## 回答快照','',s['answer'],'','## 个人备注','',p['note'],'','## 历史引用快照','']
        for c in s['citations']:
            lines.extend([f"### [S{c['index']}] {c.get('filename','未知资料')} · {c.get('locator','')}",'',c['excerpt'],''])
        if not s['citations']:lines.append('此回答未提供引用。')
        return '\n'.join(lines).encode('utf8')