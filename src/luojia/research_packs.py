"""Independent, versioned research dossiers containing pinned note/relation snapshots."""
from copy import deepcopy
from io import BytesIO
import hashlib,json,re,sqlite3,time,zipfile
from uuid import uuid4
from luojia.ai_task_store import now
from luojia.knowledge_relations import KnowledgeRelations
from luojia.research_notes import ResearchNotes
from luojia.relation_exports import RelationExports,text,code
from luojia.organization import _transaction
from luojia.saved_searches import canonical,digest
from luojia.db import backup_connection

MAX_BYTES=20*1024*1024
NOTICE='研究资料包包含固定版本的历史笔记、联系与引用快照。个人结论与AI回答分开；未核验当前原文，不证明任何结论正确。分享前请确认原文、AI回答、审核人等内容的范围。'


class ResearchPacks:
    def __init__(self,db):self.db=db

    def available(self):return self.db.get_setting('research_packs_version')=='1'

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请明确确认启用研究资料包。')
        if self.db.get_setting('research_packs_version') not in ('','1'):raise ValueError('研究资料包版本不兼容。')
        if self.available():return self.db.get_setting('research_packs_backup')
        if self.db.conn.in_transaction:raise ValueError('请等待当前数据库操作结束。')
        backup=self.db.path.parent/'backups'/('before-research-packs-'+uuid4().hex+'.sqlite');backup.parent.mkdir(exist_ok=True)
        with backup_connection(backup) as c:self.db.conn.backup(c)
        with _transaction(self.db) as c:
            c.execute('''CREATE TABLE IF NOT EXISTS research_pack_versions(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                pack_id TEXT NOT NULL,revision INTEGER NOT NULL,revision_id TEXT UNIQUE NOT NULL,parent_id TEXT UNIQUE,
                request_key TEXT UNIQUE NOT NULL,request_hash TEXT NOT NULL,payload_json TEXT NOT NULL,payload_hash TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(pack_id,revision))''')
            for action in ('UPDATE','DELETE'):
                c.execute(f"CREATE TRIGGER IF NOT EXISTS research_packs_no_{action.lower()} BEFORE {action} ON research_pack_versions BEGIN SELECT RAISE(ABORT,'immutable research pack'); END")
            for k,v in [('research_packs_version','1'),('research_packs_backup',str(backup))]:c.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',(k,v,now()))
        return str(backup)

    def _require(self):
        if not self.available():raise ValueError('请先启用受支持版本的研究资料包。')

    @staticmethod
    def _ref(value):
        if type(value) is not dict or set(value)!={'kind','id','revision_id'} or value['kind'] not in ('note','relation') or any(not isinstance(value[k],str) or re.fullmatch('[a-f0-9]{32}',value[k]) is None for k in ('id','revision_id')):raise ValueError('成果引用编号无效。')
        return value['kind'],value['id'],value['revision_id']

    @staticmethod
    def _fields(title,question,conclusion):
        if not isinstance(title,str) or not title.strip() or len(title)>160:raise ValueError('资料包标题为1至160字。')
        if not isinstance(question,str) or len(question)>4000 or not isinstance(conclusion,str) or len(conclusion)>12000:raise ValueError('研究问题最多4000字，个人结论最多12000字。')

    def _source(self,ref):
        self._ref(ref)
        if self.source_label(ref) is None:raise ValueError('所选原成果已不存在，请移出草稿；已有资料包中的快照仍可保留。')
        if ref['kind']=='note':return ResearchNotes(self.db).get(ref['id'],ref['revision_id'])
        return KnowledgeRelations(self.db).get(ref['id'],ref['revision_id'])

    def _asset(self,ref,record):
        return dict(ref=deepcopy(ref),record=record,record_hash=digest(canonical(record)))

    def _validate_asset(self,asset):
        ref=asset['ref'];self._ref(ref);record=asset['record'];p=record['payload'];body=canonical(p)
        if asset['record_hash']!=digest(canonical(record)) or ref['revision_id']!=record['revision_id'] or record['revision']<1:raise ValueError('成果快照校验失败。')
        id_key='note_id' if ref['kind']=='note' else 'relation_id'
        if record[id_key]!=ref['id']:raise ValueError('成果身份不一致。')
        row={**record,'payload_json':body,'payload_hash':digest(body),'created_at':p['created_at']}
        if ref['kind']=='note':ResearchNotes(self.db)._decode(row)
        else:KnowledgeRelations.decode_snapshot(row)

    def preview(self,selection,*,title,question='',conclusion='',pack_id=None,expected_revision_id=None):
        self._require();self._fields(title,question,conclusion)
        if not isinstance(selection,list) or not 1<=len(selection)<=25:raise ValueError('请加入1至25份已保存笔记或知识联系。')
        refs=[self._ref(r) for r in selection]
        if len(set(refs))!=len(refs):raise ValueError('不能重复加入同一成果的同一版本。')
        if self.db.conn.in_transaction:raise ValueError('请等待数据库操作完成。')
        self.db.conn.execute('BEGIN')
        try:
            old=self.get(pack_id) if pack_id else None
            if (old is None and expected_revision_id is not None) or (old and old['revision_id']!=expected_revision_id):raise ValueError('资料包已有新版本，请重新打开后编辑。')
            previous={self._ref(a['ref']):a for a in old['payload']['assets']} if old else {}
            # Editing an existing pack must remain possible after original assets disappear.
            assets=[deepcopy(previous[key]) if key in previous else self._asset(ref,self._source(ref)) for key,ref in zip(refs,selection)]
            p=dict(kind='research_pack',format_version=1,title=title.strip(),question=question,conclusion=conclusion,status='active',assets=assets)
            if len(canonical(p).encode('utf8'))>MAX_BYTES:raise ValueError('资料包超过20MiB，请减少成果。')
            estimate=dict(pack_id=pack_id or '0'*32,revision=old['revision']+1 if old else 1,revision_id='0'*32,seq=9223372036854775807,
                          payload={**p,'created_at':'9999-12-31T23:59:59.999999+00:00'})
            if sum(len(v) for v in self._export_files(estimate).values())+2048>MAX_BYTES:raise ValueError('资料包及完整导出内容超过20MiB，请减少成果。')
            result=dict(payload=p,selection=deepcopy(selection),pack_id=pack_id,expected=expected_revision_id,created=time.time())
            result['preview_hash']=digest(canonical(result));return result
        finally:self.db.conn.rollback()

    def _decode(self,row):
        if row is None:raise ValueError('研究资料包不存在。')
        try:
            if digest(row['payload_json'])!=row['payload_hash']:raise ValueError()
            p=json.loads(row['payload_json']);self._fields(p['title'],p['question'],p['conclusion'])
            if p['kind']!='research_pack' or p['format_version']!=1 or p['status'] not in ('active','archived') or p['created_at']!=row['created_at'] or not 1<=len(p['assets'])<=25:raise ValueError()
            refs=[]
            for a in p['assets']:self._validate_asset(a);refs.append(self._ref(a['ref']))
            if len(set(refs))!=len(refs):raise ValueError()
            return dict(pack_id=row['pack_id'],revision=row['revision'],revision_id=row['revision_id'],seq=row['seq'],payload=p)
        except (KeyError,TypeError,ValueError):raise ValueError('资料包或其成果快照完整性验证失败。') from None

    def get(self,identifier,revision_id=None):
        self._require()
        return self._decode(self.db.query_one('SELECT * FROM research_pack_versions WHERE pack_id=? '+('AND revision_id=? ' if revision_id else '')+'ORDER BY revision DESC LIMIT 1',(identifier,revision_id) if revision_id else (identifier,)))

    def _prior(self,conn,key,intent):
        if not isinstance(key,str) or not 1<=len(key)<=128:raise ValueError('保存请求编号无效。')
        old=conn.execute('SELECT * FROM research_pack_versions WHERE request_key=?',(key,)).fetchone()
        if old:
            if old['request_hash']!=intent:raise ValueError('同一请求内容已改变。')
            return self._decode(old)

    def _append(self,conn,identifier,old,payload,key,intent):
        p=deepcopy(payload);p['created_at']=now();body=canonical(p)
        if len(body.encode('utf8'))>MAX_BYTES:raise ValueError('资料包超过20MiB。')
        conn.execute('''INSERT INTO research_pack_versions(pack_id,revision,revision_id,parent_id,request_key,request_hash,payload_json,payload_hash,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)''',(identifier,old['revision']+1 if old else 1,uuid4().hex,old['revision_id'] if old else None,key,intent,body,digest(body),p['created_at']))
        return identifier

    def save(self,preview,*,request_key,confirmed=False):
        if confirmed is not True:raise ValueError('请确认资料包内容与固定引用版本。')
        self._require();intent=digest(canonical(preview))
        # Build/validate the comparison snapshot before entering the independent write transaction.
        with _transaction(self.db) as c:
            prior=self._prior(c,request_key,intent)
            if prior:return prior['pack_id']
        if not 0<=time.time()-preview['created']<=1800 or digest(canonical({k:v for k,v in preview.items() if k!='preview_hash'}))!=preview['preview_hash']:raise ValueError('预览过期或内容变化，请重新预览。')
        p=preview['payload'];fresh=self.preview(preview['selection'],title=p['title'],question=p['question'],conclusion=p['conclusion'],pack_id=preview['pack_id'],expected_revision_id=preview['expected'])
        if canonical(fresh['payload'])!=canonical(p):raise ValueError('所选成果已变化，请重新预览。')
        with _transaction(self.db) as c:
            prior=self._prior(c,request_key,intent)
            if prior:return prior['pack_id']
            old=self.get(preview['pack_id']) if preview['pack_id'] else None
            if old and old['revision_id']!=preview['expected']:raise ValueError('资料包已有新版本，请刷新。')
            # Validate the copied immutable snapshots, independent of subsequent source deletion.
            for asset in p['assets']:self._validate_asset(asset)
            return self._append(c,old['pack_id'] if old else uuid4().hex,old,p,request_key,intent)

    def archive(self,identifier,*,expected_revision_id,request_key,restore=False,confirmed=False):
        if confirmed is not True:raise ValueError('请确认资料包归档或恢复。')
        intent=digest(canonical([identifier,expected_revision_id,restore]))
        with _transaction(self.db) as c:
            prior=self._prior(c,request_key,intent)
            if prior:return prior['pack_id']
            old=self.get(identifier)
            if old['revision_id']!=expected_revision_id:raise ValueError('资料包已有新版本。')
            p=deepcopy(old['payload']);p['status']='active' if restore else 'archived'
            return self._append(c,identifier,old,p,request_key,intent)

    def page(self,*,query='',status='active',before=0):
        self._require()
        if not isinstance(query,str) or len(query)>100 or status not in ('active','archived') or type(before) is not int or before<0:raise ValueError('资料包筛选无效。')
        sql="SELECT p.* FROM research_pack_versions p WHERE revision=(SELECT MAX(x.revision) FROM research_pack_versions x WHERE x.pack_id=p.pack_id) AND json_extract(payload_json,'$.status')=?";args=[status]
        if before:sql+=' AND p.seq<?';args.append(before)
        if query:
            sql+=" AND (json_extract(payload_json,'$.title')||json_extract(payload_json,'$.question')||json_extract(payload_json,'$.conclusion')) LIKE ? ESCAPE '\\'"
            args.append('%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        sql=sql.replace('SELECT p.*',"SELECT p.pack_id,p.revision,p.revision_id,p.seq,p.created_at,json_extract(payload_json,'$.title') AS title")
        rows=self.db.query(sql+' ORDER BY p.seq DESC LIMIT 26',args)
        return [dict(pack_id=r['pack_id'],revision=r['revision'],revision_id=r['revision_id'],seq=r['seq'],payload=dict(title=r['title'],created_at=r['created_at'])) for r in rows[:25]],len(rows)>25

    def history(self,identifier):return [self._decode(r) for r in self.db.query('SELECT * FROM research_pack_versions WHERE pack_id=? ORDER BY revision DESC LIMIT 100',(identifier,))]

    def asset_state(self,asset):
        ref=asset['ref'];self._ref(ref)
        table,id_column=('research_note_versions','note_id') if ref['kind']=='note' else ('knowledge_relation_versions','relation_id')
        if not self.db.scalar('SELECT COUNT(*) FROM sqlite_master WHERE name=?',(table,)):return '原成果记录已不可用，保留资料包快照'
        row=self.db.query_one(f'SELECT revision_id FROM {table} WHERE {id_column}=? ORDER BY revision DESC LIMIT 1',(ref['id'],))
        if not row:return '原成果已删除，保留资料包快照'
        return '原成果已有新版，本包仍保留所选旧版' if row[0]!=ref['revision_id'] else '引用版本与原成果最新记录一致，当前原文未核验'

    @staticmethod
    def _note_markdown(record):
        p=record['payload'];s=p['snapshot'] or dict(question='',answer='',citations=[]);lines=['# '+text(p['title']),'','用户手动笔记。' if p['snapshot'] is None else 'AI回答来源笔记，未核验当前来源。',f"固定版本：v{record['revision']}",'','## 笔记正文','',code(p.get('body',s['answer'])),'','## 原始问题','',code(s['question']),'','## AI回答','',code(s['answer']),'','## 个人备注','',text(p['note']),'','## 历史引用','']
        lines[4:4]=['模型：'+text(s.get('model') or '未记录'),'保存时间（UTC）：'+text(p['created_at'])]
        for c in s['citations']:lines.extend(['### '+text(c.get('filename','未知资料')),'位置：'+text(c.get('locator','')),code(c['excerpt']),''])
        return '\n'.join(lines).encode('utf8')

    def _export_files(self,record):
        p=record['payload'];files={};entries=[]
        lines=['# '+text(p['title']),'',NOTICE,'',f"资料包版本：v{record['revision']} · 保存时间（UTC）：{p['created_at']}",'','## 研究问题','',text(p['question'] or '未填写'),'','## 个人结论（用户撰写）','',text(p['conclusion'] or '未填写'),'','## 固定版本成果目录','']
        for n,a in enumerate(p['assets']):
            ref=a['ref'];r=a['record'];base=f'{n+1:02d}_'+ref['kind']+'_'+ref['id']+'_'+ref['revision_id']
            md=self._note_markdown(r) if ref['kind']=='note' else RelationExports(self.db).markdown(r)
            files[base+'.md']=md;files[base+'.json']=json.dumps(a,ensure_ascii=False,indent=2).encode('utf8')
            entries.append(dict(ref=ref,files={base+'.md':hashlib.sha256(md).hexdigest(),base+'.json':hashlib.sha256(files[base+'.json']).hexdigest()}))
            lines.append('- '+text(r['payload']['title']).replace('\n',' ')+f" · v{r['revision']} · [阅读]({base}.md) · [完整快照]({base}.json)")
        files['README.md']='\n'.join(lines).encode('utf8')
        files['research-pack.json']=json.dumps(dict(record=record,record_hash=digest(canonical(record)),notice=NOTICE),ensure_ascii=False,indent=2).encode('utf8')
        files['manifest.json']=json.dumps(dict(kind='luogui_research_pack',format_version=1,pack_id=record['pack_id'],revision_id=record['revision_id'],entries=entries,files={k:hashlib.sha256(v).hexdigest() for k,v in files.items()}),ensure_ascii=False,indent=2).encode('utf8')
        if sum(len(v) for v in files.values())>MAX_BYTES:raise ValueError('导出包超过20MiB，请减少保存的成果。')
        return files

    def bundle(self,identifier,revision_id=None):
        files=self._export_files(self.get(identifier,revision_id))
        stream=BytesIO()
        with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as z:
            for k,v in files.items():z.writestr(k,v)
        return stream.getvalue()

    def catalog(self,kind,*,query='',before=0):
        if kind not in ('note','relation') or not isinstance(query,str) or len(query)>100 or type(before) is not int or before<0:raise ValueError('成果搜索参数无效。')
        table,id_key=('research_note_versions','note_id') if kind=='note' else ('knowledge_relation_versions','relation_id')
        if not self.db.scalar('SELECT COUNT(*) FROM sqlite_master WHERE name=?',(table,)):return [],False
        sql=f"SELECT r.{id_key} AS id,r.revision_id,r.revision,r.seq,json_extract(r.payload_json,'$.title') AS title FROM {table} r WHERE revision=(SELECT MAX(x.revision) FROM {table} x WHERE x.{id_key}=r.{id_key})";args=[]
        if before:sql+=' AND r.seq<?';args.append(before)
        if query:
            sql+=" AND json_extract(r.payload_json,'$.title') LIKE ? ESCAPE '\\'";args.append('%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        rows=self.db.query(sql+' ORDER BY r.seq DESC LIMIT 26',args)
        return [dict(r) for r in rows[:25]],len(rows)>25

    def source_label(self,ref):
        self._ref(ref)
        table,id_key=('research_note_versions','note_id') if ref['kind']=='note' else ('knowledge_relation_versions','relation_id')
        if not self.db.scalar('SELECT COUNT(*) FROM sqlite_master WHERE name=?',(table,)):return None
        row=self.db.query_one(f"SELECT revision,json_extract(payload_json,'$.title') AS title FROM {table} WHERE {id_key}=? AND revision_id=?",(ref['id'],ref['revision_id']))
        return dict(payload=dict(title=row['title']),revision=row['revision']) if row else None
