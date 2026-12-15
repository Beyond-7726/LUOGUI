"""Reviewed single-document AI clues; never claim a generated bilateral conclusion."""
from dataclasses import asdict
import json
from luojia.ai_suggestions import SuggestionService,ORIGIN_PROVENANCE
from luojia.saved_searches import canonical,digest
from luojia.sources import SourceSpan,extract_span

CONTENT_KINDS=('overview','topic','keyword','knowledge_point','structure')


class RelationCandidates:
    def __init__(self,db):self.db=db

    def available(self):
        return (self.db.get_setting('ai_suggestion_schema_version')=='1' and
                self.db.get_setting('ai_org_schema_version')=='1')

    def page(self,query='',*,document_id=None,before=0,course_id=None):
        """Metadata only: no files, model clients, expiry writes or implicit install."""
        if not isinstance(query,str) or len(query)>100 or type(before) is not int or before<0:raise ValueError('线索搜索参数无效。')
        if not self.available():return [],False
        clauses=["s.status IN ('accepted','modified_accepted')","s.validity='current'","s.kind IN ('overview','topic','keyword','knowledge_point','structure')"]
        args=[]
        if course_id is not None:
            clauses.append('d.course_id=?');args.append(course_id)
        if document_id is not None:
            if type(document_id) is not int or document_id<=0:raise ValueError('资料编号无效。')
            clauses.append('s.document_id=?');args.append(document_id)
        if before:clauses.append('s.rowid<?');args.append(before)
        if query:
            clauses.append("(d.filename||json_extract(s.review_context,'$.payload.text')) LIKE ? ESCAPE '\\'")
            args.append('%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        rows=self.db.query('''SELECT s.rowid AS cursor,s.suggestion_id,s.document_id,s.kind,s.provenance,
            d.filename,json_extract(s.review_context,'$.payload.text') AS text
            FROM ai_org_suggestions s JOIN documents d ON d.id=s.document_id WHERE '''+' AND '.join(clauses)+' ORDER BY s.rowid DESC LIMIT 51',args)
        return [dict(r) for r in rows[:50]],len(rows)>50

    def snapshot(self,identifier):
        if not self.available():raise ValueError('请先生成并审核 AI 内容建议。')
        svc=SuggestionService(self.db);row=svc._row(identifier)
        if row['kind'] not in CONTENT_KINDS or row['status'] not in ('accepted','modified_accepted') or row['validity']!='current':
            raise ValueError('只能使用已接受且有效的 AI 内容线索；请先完成建议审核。')
        if not svc._valid(row):raise ValueError('AI线索的原文或上下文已失效，请重新核对资料。')
        event=self.db.query_one('SELECT * FROM ai_org_review_events WHERE suggestion_id=? AND decision=? ORDER BY rowid DESC LIMIT 1',(identifier,row['status']))
        if event is None:raise ValueError('缺少对应的审核记录。')
        effective=json.loads(row['review_context'])['payload']
        expected=json.loads(event['edited_payload']) if row['status']=='modified_accepted' else json.loads(row['payload'])
        if effective!=expected or set(effective)!={'text'}:raise ValueError('审核内容与审核记录不一致。')
        task,analysis=svc._analysis(row['task_id']);request=svc.tasks.request(row['task_id'])
        refs=json.loads(row['evidence'])['segment_ids'];blocks={b.source_block_id:b for b in request.blocks}
        evidence=[]
        for segment in analysis.segments:
            if segment.segment_id in refs:
                for span in segment.spans:
                    block=blocks[span.source_block_id];quote=extract_span(block,span)
                    if quote.strip() and len(quote)<=8000:evidence.append({'quote':quote,'span':asdict(span)})
        if not evidence:raise ValueError('AI线索没有可带入的连续原文摘录，请手动建立联系。')
        grant=svc.tasks._grant(task['grant_id'],active=False)
        result=dict(suggestion_id=identifier,task_id=row['task_id'],document_id=row['document_id'],document_hash=row['document_hash'],
                    kind=row['kind'],provenance=row['provenance'],original_payload=json.loads(row['payload']),text=effective['text'],reason=row['reason'],
                    generated_at=row['generated_at'],provider=grant['approval']['provider'],model=grant['approval']['model'],
                    review={k:event[k] for k in ('event_id','decision','actor','created_at')},evidence=evidence)
        result['snapshot_hash']=digest(canonical(result));return result

    def pair(self,identifiers,document_ids):
        if not isinstance(identifiers,list) or len(identifiers)!=2 or any(not isinstance(i,str) or not i for i in identifiers) or len(set(identifiers))!=2:raise ValueError('请选择两条不同资料的 AI 内容线索。')
        clues=[self.snapshot(i) for i in identifiers]
        if [c['document_id'] for c in clues]!=document_ids or document_ids[0]==document_ids[1]:raise ValueError('双方 AI 线索与联系资料不一致。')
        return dict(kind='reviewed_ai_content_clues',format_version=1,clues=clues)

    @staticmethod
    def validate_saved(origin,document_ids):
        try:
            if origin['kind']!='reviewed_ai_content_clues' or origin['format_version']!=1 or len(origin['clues'])!=2:raise ValueError()
            if [c['document_id'] for c in origin['clues']]!=document_ids:raise ValueError()
            for c in origin['clues']:
                if c['provenance'] not in ORIGIN_PROVENANCE.values() or c['kind'] not in CONTENT_KINDS:raise ValueError()
                if c['review']['decision'] not in ('accepted','modified_accepted'):raise ValueError()
                if c['snapshot_hash']!=digest(canonical({k:v for k,v in c.items() if k!='snapshot_hash'})):raise ValueError()
                if not c['evidence'] or not isinstance(c['text'],str):raise ValueError()
                for evidence in c['evidence']:SourceSpan(**evidence['span'])
        except (ValueError,TypeError,KeyError):raise ValueError('历史 AI 线索快照完整性验证失败。') from None

    def prepare(self,repo,identifiers,indices=(0,0)):
        if not isinstance(identifiers,list) or len(identifiers)!=2 or any(not isinstance(i,str) or not i for i in identifiers):raise ValueError('请选择两条内容线索。')
        if len(indices)!=2 or any(type(i) is not int or i<0 for i in indices):raise ValueError('请选择有效摘录。')
        clues=[self.snapshot(i) for i in identifiers];ids=[c['document_id'] for c in clues]
        origin=self.pair(identifiers,ids);specs=[]
        for clue,index in zip(clues,indices):
            if index>=len(clue['evidence']):raise ValueError('摘录选择已变化。')
            doc,blocks=repo._source(clue['document_id'])
            if doc['file_hash']!=clue['document_hash']:raise ValueError('AI线索与当前资料版本不一致。')
            quote=clue['evidence'][index]['quote']
            matches=[b for b in blocks if quote in b.text_snapshot]
            if len(matches)!=1:raise ValueError('摘录不能唯一对应当前段落，请在手动建立联系中选择原文。')
            specs.append(dict(document_id=doc['id'],block_id=matches[0].source_block_id,quote=quote))
        return dict(origin=origin,specs=specs)
