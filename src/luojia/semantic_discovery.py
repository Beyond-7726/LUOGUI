"""S4-B isolated, verified-build discovery. No production index writer or remote calls."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict
import json
from pathlib import Path
import re
import time

from luojia.build_vectors import BuildVectorStore,EmbeddingSpace
from luojia.duplicate_files import DuplicateAudit
from luojia.index_versions import IndexVersionService
from luojia.sources import reconstruct_segment
from luojia.concepts import extract_concepts


class DiscoveryError(ValueError): pass


class SemanticDiscovery:
    def __init__(self,db,store,space,*,sandbox_root):
        root=Path(sandbox_root).resolve();workspace=Path(__file__).resolve().parents[2]/'.tmp'
        if not root.is_relative_to(workspace) or not Path(db.path).resolve().is_relative_to(root) or not Path(store.path).resolve().is_relative_to(root):
            raise DiscoveryError('index_isolation_unproven')
        if space.provider!='local':raise DiscoveryError('remote_embedding_blocked_no_production_authorization_bridge')
        self.db,self.store,self.space,self.root=db,store,space,root
        self.versions=IndexVersionService(db,store);self.files=DuplicateAudit(db)

    def _load(self,identifier):
        documents=self.files.documents([identifier])
        if not documents:raise DiscoveryError('document_missing')
        document=self.files.verify(documents[0])
        if document['state']!='verified' or document['changed_since_import']:
            raise DiscoveryError('original_file_unavailable_or_changed')
        active=self.versions.active_version(identifier)
        if not active:raise DiscoveryError('no_verified_active_build')
        with self.versions._tx() as conn:
            row,space,build,_,_=self.versions._check(conn,active['build_id'])
            _,assets=self.versions._source(conn,build.build_id)
            if row['vector_status']!='verified' or build.document_hash!=document['actual_hash'] or space.fingerprint()!=self.space.fingerprint():
                raise DiscoveryError('stale_or_incompatible_index')
            self.versions._not_archived(conn,identifier)
            vectors={r['segment_id']:json.loads(r['embedding_json']) for r in conn.execute('SELECT segment_id,embedding_json FROM vector_records WHERE build_id=?',(build.build_id,))}
        return document,build,assets,vectors

    @staticmethod
    def _check(deadline,cancelled):
        if cancelled():raise DiscoveryError('cancelled')
        if time.monotonic()>=deadline:raise DiscoveryError('timed_out')

    def source_segments(self,document_id):
        _,_,assets,_=self._load(document_id)
        return [(s.segment_id,r.content) for s,r in zip(assets.segments,assets.results)]

    def _query(self,identifier,vector,k,deadline,cancelled):
        # Native reads cannot safely be killed. Stop waiting, discard late results,
        # and never retry automatically; executor has no write operation.
        pool=ThreadPoolExecutor(max_workers=1)
        future=pool.submit(self.versions.query_active,identifier,vector,space_hash=self.space.fingerprint(),top_k=k)
        try:
            while True:
                self._check(deadline,cancelled)
                try:return future.result(timeout=min(.02,max(.001,deadline-time.monotonic())))
                except FutureTimeout:continue
        finally:pool.shutdown(wait=False,cancel_futures=True)

    def search(self,document_id,*,top_k=5,threshold=.5,segment_id=None,mode='document',timeout=30,cancelled=lambda:False):
        if type(top_k) is not int or not 1<=top_k<=50 or type(threshold) not in (int,float) or not -1<=threshold<=1 or not 0<timeout<=600 or mode not in ('document','chunk'):
            raise DiscoveryError('invalid_search_parameters')
        deadline=time.monotonic()+timeout;self._check(deadline,cancelled)
        source,source_build,source_assets,vectors=self._load(document_id)
        chosen=[segment_id] if segment_id is not None else list(vectors)
        if not chosen or len(chosen)>128 or any(s not in vectors for s in chosen):raise DiscoveryError('select_valid_source_segments_max128')
        source_text={s.segment_id:r.content for s,r in zip(source_assets.segments,source_assets.results)}
        skipped=[];hits=[];seen_hashes={}
        for document in self.files.documents():
            self._check(deadline,cancelled)
            if document['id']==document_id:continue
            try:
                target,build,assets,_=self._load(document['id'])
                if target['actual_hash']==source['actual_hash']:
                    skipped.append({'document_id':document['id'],'reason':'exact_duplicate_excluded'});continue
                if target['actual_hash'] in seen_hashes:
                    skipped.append({'document_id':document['id'],'reason':'duplicate_target_excluded',
                        'representative_document_id':seen_hashes[target['actual_hash']]});continue
                best={}
                for sid in chosen:
                    for hit in self._query(document['id'],vectors[sid],top_k,deadline,cancelled):
                        self._check(deadline,cancelled)
                        if hit.score<threshold:continue
                        key=hit.segment_id
                        if key not in best or best[key]['score']<hit.score:
                            best[key]={'source_id':document_id,'document_id':document['id'],'source_build':source_build.build_id,
                                'target_build':build.build_id,'source_segment':sid,'target_segment':hit.segment_id,
                                'source_text':source_text[sid],'target_text':hit.content,'score':hit.score,
                                'document':target,'space':asdict(self.space),'space_hash':self.space.fingerprint(),
                                'status':'candidate_not_a_fact','analysis_origin':'local_vector_and_literal_rules_no_llm'}
                ordered=sorted(best.values(),key=lambda h:(-h['score'],h['target_segment']))
                hits.extend(ordered[:1] if mode=='document' else ordered)
                seen_hashes[target['actual_hash']]=document['id']
            except DiscoveryError as exc:
                if str(exc) in ('cancelled','timed_out'):raise
                skipped.append({'document_id':document['id'],'reason':str(exc)})
            except Exception as exc:
                # No silent retry and no inference that a read error means no relation.
                skipped.append({'document_id':document['id'],'reason':'index_read_failed','error_type':type(exc).__name__})
        self._check(deadline,cancelled)
        hits=sorted(hits,key=lambda h:(-h['score'],h['document_id'],h['target_segment']))[:top_k]
        for hit in hits:self.validate_candidate(hit)
        return {'candidates':hits,'skipped':skipped,'source_build':source_build.build_id,'mode':mode,
            'score_definition':'1 - Chroma cosine distance; document score is maximum matching chunk-pair score, not probability',
            'automatic_retries':0,'space_hash':self.space.fingerprint()}

    def validate_candidate(self,hit):
        if hit['space_hash']!=self.space.fingerprint():raise DiscoveryError('space_mismatch')
        sides=[]
        for key,build_key,segment_key,text_key in [('source_id','source_build','source_segment','source_text'),('document_id','target_build','target_segment','target_text')]:
            document,build,assets,_=self._load(hit[key])
            if build.build_id!=hit[build_key]:raise DiscoveryError('active_index_version_changed')
            segment=next((s for s in assets.segments if s.segment_id==hit[segment_key]),None)
            if segment is None:raise DiscoveryError('source_span_missing')
            reconstructed=reconstruct_segment(assets.blocks,segment.spans,document_id=document['id'],document_hash=document['actual_hash'])
            if not reconstructed.validation.valid or reconstructed.content!=hit[text_key]:raise DiscoveryError('source_invalid')
            sides.append({'document':document,'text':reconstructed.content,'spans':[asdict(s) for s in segment.spans],
                'build_id':build.build_id})
        return sides

    def literal_analysis(self,hit):
        sides=self.validate_candidate(hit)
        # Literal tokens are evidence-backed hints, never inferred equivalence,
        # complementarity or contradiction. Chinese phrases remain unsegmented.
        tokens=[set(re.findall(r'[A-Za-z][A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}',s['text'])) for s in sides]
        concepts=extract_concepts([{'ref':str(i),'course':s['document']['course_name'],'excerpt':s['text']} for i,s in enumerate(sides)])
        shared=set(tokens[0]&tokens[1])|{c['term'] for c in concepts if all(c['term'] in s['text'] for s in sides)}
        return {'shared_literal_terms':sorted(shared)[:20],
            'theme_hints':[{'term':term,'direct_evidence':True,'meaning':'literal occurrence only',
                'evidence':[{'document_id':s['document']['id'],'quote':term,'verified_spans':s['spans']} for s in sides]} for term in sorted(shared)[:20]],
            'left_only_literal_terms':sorted(tokens[0]-tokens[1])[:20],
            'right_only_literal_terms':sorted(tokens[1]-tokens[0])[:20],
            'interpretation':'字面线索，不等于共同主题、独有知识点、观点一致、矛盾或互补。',
            'complementarity':'待人工核查，未作AI归纳','viewpoint_difference':'未判定，须对照双方原文。','sides':sides}
