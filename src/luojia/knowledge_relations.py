"""User-confirmed document relations with bilateral immutable source evidence."""
from copy import deepcopy
from dataclasses import asdict
import hashlib,json,sqlite3,time
from uuid import uuid4

from luojia.organization import _transaction
from luojia.original_preview import read_original
from luojia.saved_searches import canonical,digest
from luojia.ai_task_store import now
from luojia.sources import SourceBlock,SourceSpan,blocks_from_parsed,create_source_span,extract_span,validate_span
from luojia.db import backup_connection

KINDS={'related':'相关主题','complement':'内容互补','difference':'待核实差异','prerequisite':'前置知识（左侧→右侧）'}
BASES={'user_interpretation':'用户判断','explicit_source':'原文明确表述（用户判断）','synthesis':'结合双方资料归纳','unverified':'尚待进一步核实'}


class KnowledgeRelations:
    PARSER='knowledge-relations-source-v1'
    def __init__(self,db):self.db=db

    def available(self):
        return self.db.get_setting('knowledge_relations_schema_version')=='1' and bool(self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='knowledge_relation_versions' AND type='table'"))

    def enable(self,*,confirmed=False):
        if confirmed is not True:raise ValueError('请明确确认启用知识联系。')
        if self.db.get_setting('knowledge_relations_schema_version') not in ('','1'):raise ValueError('知识联系版本不兼容，未更改数据库。')
        if self.available():return self.db.get_setting('knowledge_relations_backup')
        if self.db.conn.in_transaction:raise ValueError('请先等待当前数据库操作结束。')
        backup=self.db.path.parent/'backups'/('before-knowledge-relations-'+uuid4().hex+'.sqlite');backup.parent.mkdir(exist_ok=True)
        with backup_connection(backup) as copy:self.db.conn.backup(copy)
        self.db.set_setting('knowledge_relations_backup',str(backup))
        with _transaction(self.db) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS knowledge_relation_versions(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,relation_id TEXT NOT NULL,revision INTEGER NOT NULL,
                revision_id TEXT NOT NULL UNIQUE,parent_id TEXT UNIQUE,request_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,payload_json TEXT NOT NULL,payload_hash TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(relation_id,revision))''')
            for action in ('UPDATE','DELETE'):
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS knowledge_relations_no_{action.lower()} BEFORE {action}
                    ON knowledge_relation_versions BEGIN SELECT RAISE(ABORT,'relation version is immutable'); END''')
            conn.execute("INSERT OR IGNORE INTO app_settings VALUES('knowledge_relations_schema_version','1',?)",(now(),))
        return str(backup)

    def _require(self):
        if not self.available():raise ValueError('请先启用受支持版本的知识联系管理。')

    def _source(self,identifier):
        if type(identifier) is not int or identifier<=0:raise ValueError('资料编号无效。')
        row=self.db.query_one('SELECT id,filename,file_hash,course_id FROM documents WHERE id=?',(identifier,))
        if row is None:raise ValueError('原资料记录已不存在。')
        binding=dict(row);original=read_original(self.db,identifier)
        if hashlib.sha256(original.data).hexdigest()!=binding['file_hash'] or not original.parsed:raise ValueError('原文无法解析或文件版本已变化。')
        blocks=blocks_from_parsed(original.parsed,document_id=identifier,document_hash=binding['file_hash'],parser_version=self.PARSER)
        if not blocks:raise ValueError('没有可引用的解析原文。')
        after=self.db.query_one('SELECT id,filename,file_hash,course_id FROM documents WHERE id=?',(identifier,))
        if after is None or dict(after)!=binding:raise ValueError('读取期间资料身份变化，请重新读取。')
        return binding,blocks

    def catalog(self,identifier,query=''):
        if not isinstance(query,str) or len(query)>100:raise ValueError('段落搜索最多100字。')
        document,blocks=self._source(identifier)
        matches=[b for b in blocks if b.text_snapshot.strip() and query in b.text_snapshot]
        return {'document':document,'blocks':[asdict(b) for b in matches[:200]],'truncated':len(matches)>200}

    def _evidence(self,spec):
        if type(spec) is not dict or set(spec)!={'document_id','block_id','quote'}:raise ValueError('请选择原文段落和摘录。')
        quote=spec['quote']
        if not isinstance(quote,str) or not quote.strip() or len(quote)>8000:raise ValueError('双方摘录各为1至8000字。')
        document,blocks=self._source(spec['document_id'])
        block=next((b for b in blocks if b.source_block_id==spec['block_id']),None)
        if block is None:raise ValueError('所选原文段落已变化，请重新读取双方原文。')
        start=block.text_snapshot.find(quote)
        if start<0:raise ValueError('摘录必须是所选原文的完整连续文字，不能改写。')
        span=create_source_span(block,start,start+len(quote))
        return dict(document=document,block=asdict(block),span=asdict(span),quote=quote)

    @staticmethod
    def _root(kind,sides,focus=None):
        if focus is not None:
            from luojia.relation_focus import identity
            endpoints=identity(sides,focus)
            if kind!='prerequisite':endpoints.sort()
            return digest(canonical(['focused-relation-v1',kind,endpoints]))[:32]
        ids=[s['document']['id'] for s in sides]
        if kind!='prerequisite':ids.sort()
        return digest(canonical(['document-relation-v1',kind,ids]))[:32]

    def preview(self,left,right,*,kind,title,description='',basis='user_interpretation',suggestion_ids=None,pair_candidate=None,focus=None,relationship=None):
        self._require()
        if kind not in KINDS or basis not in BASES:raise ValueError('请选择有效关系类型和判断依据。')
        if not isinstance(title,str) or not title.strip() or len(title)>160:raise ValueError('联系标题为1至160字。')
        if not isinstance(description,str) or len(description)>4000:raise ValueError('关系说明最多4000字。')
        if focus is None and left.get('document_id')==right.get('document_id'):raise ValueError('请选择两份不同资料。')
        if focus is not None and suggestion_ids is not None:raise ValueError('此入口的概念/知识点联系需明确双侧原文定位。')
        sides=[self._evidence(left),self._evidence(right)]
        p=dict(kind='document_relation',format_version=1,relation_type=kind,basis=basis,title=title.strip(),description=description,
               provenance='user_confirmed_relation',status='active',sides=sides)
        if focus is not None:
            from luojia.relation_focus import anchors
            p['focus']=anchors(sides,focus)
        if relationship is not None:
            from luojia.pair_analysis import RELATIONSHIPS
            if relationship not in RELATIONSHIPS or RELATIONSHIPS[relationship][1]!=kind:raise ValueError('关系类型不一致。')
            p['relationship']=relationship
        if suggestion_ids is not None:
            if pair_candidate is not None:raise ValueError('只能选择一种AI来源。')
            from luojia.relation_candidates import RelationCandidates
            p['candidate_origin']=RelationCandidates(self.db).pair(suggestion_ids,[s['document']['id'] for s in sides])
        if pair_candidate is not None:
            from luojia.pair_analysis import PairAnalysis
            origin=PairAnalysis(self.db).receipt(pair_candidate,[s['document']['id'] for s in sides])
            if focus is not None:
                candidate=origin['candidate']
                if not all(k in candidate for k in ('left_concept','right_concept')) or focus!=[dict(kind='concept',text=candidate['left_concept']),dict(kind='concept',text=candidate['right_concept'])]:raise ValueError('概念必须与已核验的双侧候选原文一致。')
            if [s['quote'] for s in sides]!=[origin['candidate']['left_quote'],origin['candidate']['right_quote']]:raise ValueError('候选原文摘录不能被替换。')
            p['candidate_origin']=origin
        preview=dict(payload=p,specs=[left,right],relation_id=self._root(kind,sides,p.get('focus')),created=time.time())
        preview['preview_hash']=digest(canonical(preview))
        return preview

    def _decode(self,row):
        self._require()
        return self.decode_snapshot(row)

    @classmethod
    def decode_snapshot(cls,row):
        """Validate a portable saved snapshot without loading a database or original file."""
        if row is None:raise ValueError('知识联系不存在。')
        try:
            if digest(row['payload_json'])!=row['payload_hash']:raise ValueError()
            p=json.loads(row['payload_json'])
            if p['kind']!='document_relation' or p['format_version']!=1 or p['status'] not in ('active','archived'):raise ValueError()
            if p['relation_type'] not in KINDS or p['basis'] not in BASES or p['provenance']!='user_confirmed_relation':raise ValueError()
            if 'relationship' in p:
                from luojia.pair_analysis import RELATIONSHIPS
                if p['relationship'] not in RELATIONSHIPS or RELATIONSHIPS[p['relationship']][1]!=p['relation_type']:raise ValueError()
            if len(p['sides'])!=2 or ('focus' not in p and p['sides'][0]['document']['id']==p['sides'][1]['document']['id']):raise ValueError()
            if 'focus' in p:
                from luojia.relation_focus import validate
                validate(p['sides'],p['focus'])
            if cls._root(p['relation_type'],p['sides'],p.get('focus'))!=row['relation_id'] or p['created_at']!=row['created_at']:raise ValueError()
            if 'candidate_origin' in p:
                from luojia.relation_candidates import RelationCandidates
                if p['candidate_origin'].get('kind')=='ai_pair_analysis':
                    from luojia.pair_analysis import PairAnalysis
                    PairAnalysis.validate_saved(p['candidate_origin'],[s['document']['id'] for s in p['sides']])
                else:RelationCandidates.validate_saved(p['candidate_origin'],[s['document']['id'] for s in p['sides']])
            for side in p['sides']:
                block=SourceBlock(**{**side['block'],'transformations':tuple(side['block']['transformations'])});span=SourceSpan(**side['span'])
                if (block.document_id,block.document_hash)!=(side['document']['id'],side['document']['file_hash']):raise ValueError()
                if not validate_span(block,span).valid or extract_span(block,span)!=side['quote']:raise ValueError()
            return dict(relation_id=row['relation_id'],revision_id=row['revision_id'],revision=row['revision'],seq=row['seq'],payload=p)
        except (ValueError,TypeError,KeyError):raise ValueError('联系或双侧证据完整性验证失败，未显示内容。') from None

    def get(self,identifier,revision_id=None):
        return self._decode(self.db.query_one('SELECT * FROM knowledge_relation_versions WHERE relation_id=? '+('AND revision_id=? ' if revision_id else '')+'ORDER BY revision DESC LIMIT 1',
            (identifier,revision_id) if revision_id else (identifier,)))

    def _prior(self,conn,key,intent):
        if not isinstance(key,str) or not 1<=len(key)<=128:raise ValueError('操作请求标识无效。')
        row=conn.execute('SELECT * FROM knowledge_relation_versions WHERE request_key=?',(key,)).fetchone()
        if row:
            if row['request_hash']!=intent:raise ValueError('同一请求的内容已改变，请重新预览。')
            return self._decode(row)

    def _append(self,conn,root,old,payload,key,intent):
        self._require();p=deepcopy(payload);p['created_at']=now();body=canonical(p)
        if len(body.encode('utf8'))>2*1024*1024:raise ValueError('联系证据超过2MiB，请选较短段落。')
        revision_id=uuid4().hex
        conn.execute('''INSERT INTO knowledge_relation_versions(relation_id,revision,revision_id,parent_id,request_key,request_hash,payload_json,payload_hash,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)''',(root,old['revision']+1 if old else 1,revision_id,old['revision_id'] if old else None,key,intent,body,digest(body),p['created_at']))
        return root

    def save(self,preview,*,request_key,confirmed=False,expected_revision_id=None):
        self._require()
        if confirmed is not True:raise ValueError('请先核对双方原文并明确确认联系。')
        intent=digest(canonical(dict(preview=preview,expected=expected_revision_id)))
        with _transaction(self.db) as conn:
            prior=self._prior(conn,request_key,intent)
            if prior:return prior['relation_id']
            if not 0<=time.time()-preview['created']<=1800 or digest(canonical({k:v for k,v in preview.items() if k!='preview_hash'}))!=preview['preview_hash']:
                raise ValueError('预览过期或内容变化，请重新生成。')
            p=preview['payload'];origin=p.get('candidate_origin')
            pair_ref=dict(run_id=origin['run_id'],index=origin['index']) if origin is not None and origin.get('kind')=='ai_pair_analysis' else None
            suggestions=[c['suggestion_id'] for c in origin['clues']] if origin is not None and pair_ref is None else None
            focus=[dict(kind=f['kind'],text=f['text']) for f in p['focus']] if 'focus' in p else None
            fresh=self.preview(*preview['specs'],kind=p['relation_type'],title=p['title'],description=p['description'],basis=p['basis'],suggestion_ids=suggestions,pair_candidate=pair_ref,focus=focus,relationship=p.get('relationship'))
            if fresh['payload']!=p or fresh['relation_id']!=preview['relation_id']:raise ValueError('双方原文或文档身份已变化，请重新预览。')
            row=conn.execute('SELECT * FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 1',(preview['relation_id'],)).fetchone()
            old=self._decode(row) if row else None
            if old and expected_revision_id is None:raise ValueError('这两份资料已存在同类联系，请打开已有联系更新。')
            if (old is None and expected_revision_id is not None) or (old and old['revision_id']!=expected_revision_id):raise ValueError('联系已更新，请刷新后操作。')
            if old and 'candidate_origin' in old['payload'] and origin is None:
                p=deepcopy(p);p['candidate_origin']=old['payload']['candidate_origin']
            root=self._append(conn,preview['relation_id'],old,p,request_key,intent)
            if pair_ref is not None:
                from luojia.pair_analysis import PairAnalysis
                PairAnalysis(self.db).accept_on_connection(conn,p['candidate_origin'],self.get(root))
            return root

    def check(self,identifier,revision_id=None):
        return self.check_record(self.get(identifier,revision_id),self._source)

    @staticmethod
    def check_record(record,load_source):
        checks=[]
        for side in record['payload']['sides']:
            item={'document_id':side['document']['id'],'valid':False}
            try:
                document,blocks=load_source(item['document_id'])
                if document!=side['document']:raise ValueError('文档身份或文件版本已变化。')
                block=next((b for b in blocks if b.source_block_id==side['block']['source_block_id']),None)
                if block is None or asdict(block)!=side['block'] and canonical(asdict(block))!=canonical(side['block']):raise ValueError('来源段落已变化。')
                if extract_span(block,SourceSpan(**side['span']))!=side['quote']:raise ValueError('原文摘录已变化。')
                item.update(valid=True,reason='当前原文件与保存版本、来源段落及摘录一致。')
            except (ValueError,OSError) as exc:item['reason']=str(exc)
            checks.append(item)
        return checks

    def metadata_state(self,record):
        for side in record['payload']['sides']:
            row=self.db.query_one('SELECT id,filename,file_hash,course_id FROM documents WHERE id=?',(side['document']['id'],))
            if row is None:return '原资料缺失'
            if dict(row)!=side['document']:return '资料记录版本已变化'
        return '当前原文待核验'

    def archive(self,identifier,*,expected_revision_id,request_key,confirmed=False,restore=False):
        if confirmed is not True:raise ValueError('请明确确认归档或恢复联系。')
        intent=digest(canonical(dict(id=identifier,expected=expected_revision_id,restore=restore)))
        with _transaction(self.db) as conn:
            old=self._prior(conn,request_key,intent)
            if old:return old['relation_id']
            old=self.get(identifier)
            if old['revision_id']!=expected_revision_id:raise ValueError('联系已更新，请刷新后操作。')
            target='active' if restore else 'archived'
            if old['payload']['status']==target:return identifier
            if restore and not all(c['valid'] for c in self.check(identifier)):raise ValueError('原文已变化，请更新双方证据后恢复。')
            p=deepcopy(old['payload']);p['status']=target
            return self._append(conn,identifier,old,p,request_key,intent)

    def page(self,*,query='',status='active',document_id=None,before=0,limit=25,scope='all',course_id=None):
        self._require()
        if status not in ('active','archived') or not isinstance(query,str) or len(query)>100 or type(limit) is not int or not 1<=limit<=25 or type(before) is not int or before<0:raise ValueError('筛选或分页参数无效。')
        sql='SELECT r.* FROM knowledge_relation_versions r WHERE revision=(SELECT MAX(x.revision) FROM knowledge_relation_versions x WHERE x.relation_id=r.relation_id) AND json_extract(payload_json,\'$.status\')=?';args=[status]
        if course_id is not None:
            sql+=" AND EXISTS(SELECT 1 FROM documents a WHERE a.id=json_extract(r.payload_json,'$.sides[0].document.id') AND a.course_id=?) AND EXISTS(SELECT 1 FROM documents b WHERE b.id=json_extract(r.payload_json,'$.sides[1].document.id') AND b.course_id=?)";args.extend([course_id,course_id])
        if scope not in ('all','documents','focused'):raise ValueError('联系层级筛选无效。')
        if scope!='all':sql+=" AND json_type(payload_json,'$.focus') IS "+('NOT NULL' if scope=='focused' else 'NULL')
        if document_id is not None:
            if type(document_id) is not int or document_id<=0:raise ValueError('资料筛选编号无效。')
            sql+=" AND (json_extract(payload_json,'$.sides[0].document.id')=? OR json_extract(payload_json,'$.sides[1].document.id')=?)";args.extend([document_id,document_id])
        if query:
            escaped=query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
            sql+=" AND (json_extract(payload_json,'$.title')||json_extract(payload_json,'$.description')||json_extract(payload_json,'$.sides[0].document.filename')||json_extract(payload_json,'$.sides[1].document.filename')||COALESCE(json_extract(payload_json,'$.focus[0].text'),'')||COALESCE(json_extract(payload_json,'$.focus[1].text'),'')) LIKE ? ESCAPE '\\'";args.append('%'+escaped+'%')
        if before:sql+=' AND r.seq<?';args.append(before)
        rows=self.db.query(sql+' ORDER BY r.seq DESC LIMIT ?',[*args,limit+1])
        return [self._decode(row) for row in rows[:limit]],len(rows)>limit

    def history(self,identifier):
        return [self._decode(r) for r in self.db.query('SELECT * FROM knowledge_relation_versions WHERE relation_id=? ORDER BY revision DESC LIMIT 100',(identifier,))]
