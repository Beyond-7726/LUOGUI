"""Independent, local-only reading snapshots. Never modifies ordinary/vector chunks."""
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import threading

from luojia.chunking import TextChunk, chunk_document
from luojia.config import is_image
from luojia.document_open import resolve_document
from luojia import lexical
from luojia.original_preview import read_original, PreviewError

_lock = threading.RLock()
_active = set()
VERSION = 'local-text-v1'


class LocalText:
    MAX_CHARS = 4_000_000
    MAX_CHUNKS = 10000

    def __init__(self, db):
        self.db = db

    def available(self):
        return bool(self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='reading_documents'", (), None))

    def enable(self):
        if self.db.conn.in_transaction:
            raise ValueError('资料库正忙，请稍后重试。')
        if self.available() and self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name IN ('reading_chunks','reading_fts','reading_ai','reading_ad','reading_au')")==5:
            return
        # One explicit transaction, including the search table and all triggers.
        with self.db.transaction() as c:
            c.execute('BEGIN IMMEDIATE')
            missing_chunks=c.execute("SELECT 1 FROM sqlite_master WHERE name='reading_chunks'").fetchone() is None
            missing_index=c.execute("SELECT 1 FROM sqlite_master WHERE name='reading_fts'").fetchone() is None
            c.execute('CREATE TABLE IF NOT EXISTS reading_documents (document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE, file_hash TEXT NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, updated_at TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS reading_chunks (id INTEGER PRIMARY KEY AUTOINCREMENT, chunk_uid TEXT NOT NULL UNIQUE, document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE, course_id INTEGER NOT NULL, chunk_index INTEGER NOT NULL, page_no INTEGER, section TEXT NOT NULL, locator TEXT NOT NULL, content TEXT NOT NULL, char_count INTEGER NOT NULL)')
            c.execute('CREATE INDEX IF NOT EXISTS reading_chunks_document ON reading_chunks(document_id)')
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS reading_fts USING fts5(content, content='reading_chunks', content_rowid='id', tokenize='trigram')")
            c.execute('CREATE TRIGGER IF NOT EXISTS reading_ai AFTER INSERT ON reading_chunks BEGIN INSERT INTO reading_fts(rowid,content) VALUES(new.id,new.content); END')
            c.execute("CREATE TRIGGER IF NOT EXISTS reading_ad AFTER DELETE ON reading_chunks BEGIN INSERT INTO reading_fts(reading_fts,rowid,content) VALUES('delete',old.id,old.content); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS reading_au AFTER UPDATE ON reading_chunks BEGIN INSERT INTO reading_fts(reading_fts,rowid,content) VALUES('delete',old.id,old.content); INSERT INTO reading_fts(rowid,content) VALUES(new.id,new.content); END")
            if missing_chunks or missing_index:c.execute("INSERT INTO reading_fts(reading_fts) VALUES('rebuild')")

    def _key(self, identifier):
        return str(self.db.path.resolve()), identifier

    def status(self, identifier):
        row = self.db.query_one('SELECT file_hash FROM documents WHERE id=?', (identifier,))
        if row is None:
            return dict(state='missing', reason='资料已移除。')
        saved = self.db.query_one('SELECT * FROM reading_documents WHERE document_id=?', (identifier,)) if self.available() else None
        with _lock:
            if self._key(identifier) in _active:
                return dict(state='preparing', reason='正在准备正文…')
        if not saved or saved['state'] == 'preparing':
            return dict(state='waiting', reason='等待准备正文。')
        if saved['file_hash'] != row['file_hash'] or saved['version'] != VERSION:
            return dict(state='waiting', reason='正文需要更新。')
        if saved['state']=='ready':
            tables=self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name IN ('reading_chunks','reading_fts')")
            if tables!=2 or not self.db.scalar('SELECT 1 FROM reading_chunks WHERE document_id=? LIMIT 1',(identifier,),None):
                return dict(state='waiting',reason='正文或检索记录缺失，需要重新准备。')
        return dict(state=saved['state'], reason=saved['reason'])

    def verify_source(self, identifier, expected):
        target = resolve_document(identifier, db=self.db)
        if not target.ok or not expected:
            raise ValueError('原文件无法核对，请在资料管理检查。')
        try:
            if target.path.stat().st_size > 50 * 1024 * 1024:
                raise ValueError('文件超过当前阅读限制。')
            h = hashlib.sha256()
            total = 0
            with target.path.open('rb') as f:
                for data in iter(lambda: f.read(1024 * 1024), b''):
                    total += len(data)
                    if total > 50 * 1024 * 1024:raise ValueError('读取期间文件变大，请核对原文件。')
                    h.update(data)
            if h.hexdigest() != expected:
                raise ValueError('原文件已变化，请核对后重新导入，未使用旧正文。')
        except OSError as exc:
            raise ValueError('原文件无法读取，请检查文件是否仍在。') from exc

    def prepare(self, identifier):
        self.enable()
        row = self.db.query_one('SELECT * FROM documents WHERE id=?', (identifier,))
        if row is None:
            return
        digest = row['file_hash']
        stamp = datetime.now(timezone.utc).isoformat()
        self.db.execute('INSERT OR REPLACE INTO reading_documents VALUES(?,?,?,?,?,?)', (identifier, digest, VERSION, 'preparing', '', stamp))
        try:
            preview = read_original(self.db, identifier)
            if not preview.parsed or preview.parsed.is_empty:
                if is_image(row['filename']):
                    raise ValueError('图片资料没有文字正文；请用「打开原文」查看图片，检索仍使用识别出的文字。')
                raise ValueError('没有读到有效文字；扫描件请先转成可复制文字的文件。')
            if preview.parsed.char_count > self.MAX_CHARS:
                raise ValueError('文字量超过当前阅读限制，请拆分后导入。')
            parts = chunk_document(preview.parsed)
            if not parts:
                parts = [TextChunk(s.text, i, s.page_no, s.section, s.locator) for i, s in enumerate(preview.parsed.sections) if s.text]
            if not parts or len(parts) > self.MAX_CHUNKS:
                raise ValueError('文字量超过当前阅读限制，请拆分后导入。')
            self.verify_source(identifier, digest)
            with self.db.transaction() as c:
                c.execute('BEGIN IMMEDIATE')
                current = c.execute('SELECT file_hash,course_id FROM documents WHERE id=?', (identifier,)).fetchone()
                if current is None or current['file_hash'] != digest or current['course_id'] != row['course_id']:
                    raise ValueError('资料记录已变化，请刷新后重试。')
                c.execute('DELETE FROM reading_chunks WHERE document_id=?', (identifier,))
                stem = Path(preview.parsed.filename).stem
                for i, part in enumerate(parts):
                    section = '' if part.section == stem else part.section
                    locator = part.locator.replace(stem, '正文') if stem in part.locator else part.locator
                    locator = locator or section or '正文'
                    uid = f'text:{identifier}:{digest}:{i}'
                    c.execute('INSERT INTO reading_chunks(chunk_uid,document_id,course_id,chunk_index,page_no,section,locator,content,char_count) VALUES(?,?,?,?,?,?,?,?,?)', (uid, identifier, row['course_id'], i, part.page_no, section, locator, part.content, len(part.content)))
                c.execute("UPDATE reading_documents SET state='ready',reason='',updated_at=? WHERE document_id=?", (stamp, identifier))
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (ValueError, PreviewError)) else '正文准备失败，请重试或检查文件格式。'
            self.db.execute("UPDATE reading_documents SET state='attention',reason=?,updated_at=? WHERE document_id=?", (reason[:300], stamp, identifier))

    def start(self, identifiers, *, retry=False):
        if not isinstance(identifiers, (list, tuple)) or len(identifiers) > 50 or any(type(i) is not int or i <= 0 for i in identifiers):
            raise ValueError('每次最多准备50份资料。')
        self.enable()
        with _lock:
            todo = [i for i in dict.fromkeys(identifiers) if self._key(i) not in _active and (self.status(i)['state'] == 'waiting' or retry and self.status(i)['state'] == 'attention')]
            if not todo:
                return None
            _active.update(self._key(i) for i in todo)
            def work():
                try:
                    for identifier in todo:
                        try:
                            self.prepare(identifier)
                        finally:
                            with _lock:
                                _active.discard(self._key(identifier))
                finally:
                    with _lock:
                        for identifier in todo:
                            _active.discard(self._key(identifier))
                    self.db.conn.close()
            thread = threading.Thread(target=work, daemon=True, name='local-reading')
            thread.start()
            return thread

    def search(self, query, *, filters, top_k=10):
        from luojia.library_search import LibrarySearch
        if type(top_k) is not int or not 1 <= top_k <= 50:
            raise ValueError('最多显示1至50条结果。')
        terms = lexical.query_terms(query)
        if not terms:
            raise ValueError('请输入至少3个连续汉字或3位英文、数字。')
        # Natural questions often insert a word after a three-character noun
        # (二叉树有几个孩子). Four-character windows alone lose that exact noun.
        for run in re.findall(r'[\u3400-\u4dbf\u4e00-\u9fff]+',query):
            for i in range(len(run)-2):
                term=run[i:i+3]
                if term not in terms:terms.append(term)
                if len(terms)>=96:break
            if len(terms)>=96:break
        docs = {d['id']: dict(d) for d in LibrarySearch(self.db).documents(filters)}
        if len(docs) > 50:
            raise ValueError('请先缩小到50份以内，再查找正文。')
        if not docs:
            return dict(hits=[], query=query, filters=dict(filters), document_count=0)
        for identifier, doc in docs.items():
            if self.status(identifier)['state'] != 'ready':
                raise ValueError('部分资料正文尚未准备好，请等准备完成或取消选择需要处理的资料。')
            try:
                self.verify_source(identifier, doc['file_hash'])
            except ValueError as exc:
                self.db.execute("UPDATE reading_documents SET state='attention',reason=? WHERE document_id=?", (str(exc), identifier))
                raise
        ids = list(docs)
        rows = self.db.query('SELECT c.*,bm25(reading_fts) AS rank FROM reading_fts JOIN reading_chunks c ON c.id=reading_fts.rowid WHERE reading_fts MATCH ? AND c.document_id IN (' + ','.join('?' for _ in ids) + ') ORDER BY rank,c.chunk_uid LIMIT ?', (lexical.match_expr(terms), *ids, top_k))
        hits = [dict(chunk={k:r[k] for k in r.keys() if k != 'rank'}, document=docs[r['document_id']], score=-r['rank']) for r in rows]
        return dict(hits=hits, query=query, filters=dict(filters), document_count=len(docs))

    def validate(self, hit, *, filters):
        from luojia.library_search import LibrarySearch
        docs = {d['id']: d for d in LibrarySearch(self.db).documents(filters)}
        identifier = hit['document']['id']
        doc = docs.get(identifier)
        if doc is None or doc['file_hash'] != hit['document']['file_hash'] or self.status(identifier)['state'] != 'ready':
            raise ValueError('资料范围或正文已变化，请重新查找。')
        row = self.db.query_one('SELECT * FROM reading_chunks WHERE chunk_uid=?', (hit['chunk']['chunk_uid'],))
        if row is None or dict(row) != hit['chunk'] or row['document_id'] != identifier:
            raise ValueError('原文片段已变化，请重新查找。')
        self.verify_source(identifier, doc['file_hash'])
        return identifier


class LocalTextRetriever:
    """RAG adapter with exact document bounds; no embeddings or vector fallback."""
    min_score = 0

    def __init__(self, db):
        self.db = db

    def search_in_scope(self, query, *, scope, top_k=10):
        from luojia.retrieval import RetrievalResult, RetrievedChunk, RetrievalError
        if scope is None or scope.document_ids is None:
            raise RetrievalError('请先选择本次提问使用的资料。')
        result = RetrievalResult(query=query, chunks=[], courses_searched=len(scope.course_ids), total_candidates=0, min_score=0, embedding_model='local-keyword', warnings=['本次按原文关键词查找；未运行语义检索。'], course_ids=list(scope.course_ids), scope=scope)
        if not scope.searchable:
            return result
        try:
            filters = dict(document_ids=scope.document_ids, **({'course_id': scope.course_ids[0]} if len(scope.course_ids) == 1 else {}))
            found = LocalText(self.db).search(query, filters=filters, top_k=top_k)
            for hit in found['hits']:
                if hit['document']['course_id'] not in scope.course_ids:
                    raise ValueError('资料范围已变化，请重新选择。')
                LocalText(self.db).validate(hit, filters=filters)
                c, d = hit['chunk'], hit['document']
                result.chunks.append(RetrievedChunk(chunk_uid=c['chunk_uid'], course_id=d['course_id'], course_name=d['course_name'], document_id=d['id'], filename=d['filename'], content=c['content'], score=hit['score'], page_no=c['page_no'], section=c['section'], locator=c['locator']))
            result.total_candidates = result.lexical_candidates = len(result.chunks)
            return result
        except ValueError as exc:
            raise RetrievalError(str(exc)) from exc
