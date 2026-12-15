"""Metadata-scoped local keyword search; no model, vector store or schema writes."""
from luojia import lexical
from luojia.organization import OrganizationRepository
from luojia.duplicate_files import DuplicateAudit


class LibrarySearch:
    def __init__(self, db):
        self.db = db
        self.org = OrganizationRepository(db)

    def documents(self, filters):
        metadata=dict(filters);selected=metadata.pop('document_ids',None)
        if selected is not None and (not isinstance(selected,(list,tuple)) or any(type(i) is not int or i<=0 for i in selected)):
            raise ValueError('文档范围无效。')
        if selected is not None:metadata['document_ids']=selected
        rows,total = self.org.list_documents(**metadata, limit=500)
        if total > 2000:
            raise ValueError('范围超过2000份资料，请缩小筛选范围。')
        for offset in range(500,total,500):
            page,current_total = self.org.list_documents(**metadata,limit=500,offset=offset)
            if current_total != total:
                raise ValueError('资料范围正在变化，请重新检索。')
            rows.extend(page)
        if self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='document_lifecycle'"):
            archived = {r['document_id'] for r in self.db.query('SELECT document_id FROM document_lifecycle')}
            rows = [r for r in rows if r['id'] not in archived]
        return rows

    def search(self, query, *, filters, top_k=10):
        if type(top_k) is not int or not 1 <= top_k <= 50:
            raise ValueError('Top-K必须为1至50。')
        if not lexical.query_terms(query):
            raise ValueError('请输入至少连续3个中文字符或3位英文/数字。')
        if not lexical.is_ready(self.db):
            raise ValueError('本地词法索引尚不可用；本页不会自动创建或重建索引。')
        docs = {r['id']:r for r in self.documents(filters)}
        hits = lexical.search(self.db,query,document_ids=list(docs),top_k=top_k,strict=True)
        result=[]
        for hit in hits:
            row=self.db.query_one('SELECT * FROM chunks WHERE chunk_uid=?',(hit.chunk_uid,))
            if row is None or row['document_id'] not in docs:
                raise ValueError('检索期间资料发生变化，请重新检索。')
            doc=docs[row['document_id']]
            result.append(dict(chunk=dict(row),document=dict(doc),score=hit.rank_score))
        return dict(hits=result,document_count=len(docs),query=query,filters=dict(filters))

    def validate(self, hit, *, filters):
        docs={r['id']:r for r in self.documents(filters)}
        doc_id=hit['document']['id']
        if doc_id not in docs or docs[doc_id]['file_hash']!=hit['document']['file_hash']:
            raise ValueError('资料范围或版本已变化，请重新检索。')
        row=self.db.query_one('SELECT * FROM chunks WHERE chunk_uid=?',(hit['chunk']['chunk_uid'],))
        if row is None or dict(row)!=hit['chunk']:
            raise ValueError('原分块快照已变化，请重新检索。')
        audit=DuplicateAudit(self.db)
        originals=audit.documents([doc_id])
        if not originals:
            raise ValueError('原资料不存在。')
        checked=audit.verify(originals[0])
        if checked['state']!='verified' or checked['changed_since_import'] or checked['actual_hash']!=hit['document']['file_hash']:
            raise ValueError('原文件无法核实或已变化，旧片段不能作为当前原文。')
        return doc_id
