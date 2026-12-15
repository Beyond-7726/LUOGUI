"""Read-only metadata diagnostics. Recorded state is never a live index proof."""
import sqlite3


class LibraryHealth:
    def __init__(self, db):
        self.db = db

    def summary(self):
        ordinary = {r['status']: r['n'] for r in self.db.query(
            'SELECT status,COUNT(*) AS n FROM documents GROUP BY status')}
        tables = {r['name'] for r in self.db.query("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {'active_index_versions', 'index_builds', 'vector_builds'}
        extension = 'absent' if not tables & {'active_index_versions', 'vector_builds'} else 'complete' if required <= tables else 'incomplete'
        result = dict(ordinary=ordinary, extension=extension, registered_versions=None, error=None)
        if extension == 'complete':
            try:
                result['registered_versions'] = self.db.scalar('SELECT COUNT(*) FROM active_index_versions')
            except sqlite3.Error as exc:
                result['error'] = type(exc).__name__
        return result

    def document(self, identifier):
        row = self.db.query_one('SELECT id,filename,status,file_hash FROM documents WHERE id=?', (identifier,))
        if row is None:
            raise ValueError('document_not_found')
        result = dict(row)
        result.update(version=None, version_state='not_registered', live_index_verified=False)
        summary = self.summary()
        if summary['extension'] != 'complete':
            result['version_state'] = summary['extension']
            return result
        try:
            active = self.db.query_one('''SELECT a.build_id,a.revision,b.document_id,b.document_hash,b.build_status,
                v.vector_status,v.manifest_hash,v.verified_hash,v.space_hash,v.store_identity
                FROM active_index_versions a LEFT JOIN index_builds b ON b.build_id=a.build_id
                LEFT JOIN vector_builds v ON v.build_id=a.build_id WHERE a.document_id=?''', (identifier,))
        except sqlite3.Error:
            result['version_state'] = 'unreadable'
            return result
        if active:
            result['version'] = dict(active)
            consistent = (active['document_id'] == identifier and active['document_hash'] == row['file_hash']
                and active['build_status'] == 'ready' and active['vector_status'] == 'verified'
                and bool(active['manifest_hash']) and active['manifest_hash'] == active['verified_hash'])
            result['version_state'] = 'recorded' if consistent else 'inconsistent'
        return result

    def inspect(self,identifier):
        """On-demand read-only checks. No repair, schema install or status updates."""
        from luojia.duplicate_files import DuplicateAudit
        result=self.document(identifier);audit=DuplicateAudit(self.db)
        originals=audit.documents([identifier]);checked=audit.verify(originals[0])
        result['original']=checked
        result['chunks']=self.db.scalar('SELECT COUNT(*) FROM chunks WHERE document_id=?',(identifier,))
        result['sources']='not_registered';result['vectors']='not_connected';result['embedding']='not_checked'
        if result['version']:
            try:
                from luojia.source_repository import SourceRepository
                assets=SourceRepository(self.db).load_assets(result['version']['build_id'])
                result['sources']='verified' if assets.blocks else 'empty'
            except (ValueError,sqlite3.Error):result['sources']='invalid_or_unreadable'
        versions=getattr(self.db,'s5_versions',None)
        if versions is not None and result['version']:
            try:
                with versions._tx() as conn:
                    _,space,*_=versions._check(conn,result['version']['build_id'])
                from luojia.model_configs import EmbeddingConfigRepository
                config=EmbeddingConfigRepository(self.db).get_active()
                actual=getattr(self.db,'s5_embedding_space',None)
                matches=bool(config and config.engine=='local' and config.model_id==space.model and config.dim==space.dimension)
                result['embedding']='verified' if matches and actual and actual.fingerprint()==space.fingerprint() else 'snapshot_unconfirmed_or_mismatched'
                result['vectors']='verified'
            except (ValueError,RuntimeError,sqlite3.Error):result['vectors']='invalid_or_unreadable'
        result['live_index_verified']=bool(result['vectors']=='verified' and result['sources']=='verified' and result['embedding']=='verified' and checked['state']=='verified'
            and checked['actual_hash']==result['file_hash'])
        result['tasks']=None;result['suggestions']=None
        tables={r['name'] for r in self.db.query("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'ai_org_tasks' in tables:
            result['tasks']=[dict(r) for r in self.db.query('SELECT state,COUNT(*) n FROM ai_org_tasks WHERE document_id=? GROUP BY state',(identifier,))]
        if 'ai_org_suggestions' in tables:
            from luojia.ai_suggestions import SuggestionService
            service=SuggestionService(self.db)
            result['suggestions']=[]
            for row in self.db.query('SELECT * FROM ai_org_suggestions WHERE document_id=?',(identifier,)):
                result['suggestions'].append(dict(status=row['status'],valid=service._valid(row)))
        return result
