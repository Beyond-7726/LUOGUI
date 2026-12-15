"""Explicitly isolated, unpublished dual-mode lab. Existing production entry unchanged.

standard delegates to the real IndexingPipeline; a lab-only embedding dependency
is scoped to that synchronous call. Captured vectors are reused, not recomputed.
AI accepts local Mock suggestions only, through the future provider validation API.
"""

from copy import deepcopy
from dataclasses import asdict,dataclass
import json
import math
from pathlib import Path
import time
from unittest.mock import patch

from luojia.build_vectors import EmbeddingSpace,canonical
from luojia.indexing import IndexingPipeline,file_sha256,_chunk_uid
from luojia.index_versions import IndexVersionService,VectorInput
from luojia.ingestion_ai import AnalysisError,AnalysisRequest,validate_analysis
from luojia.source_repository import SourceRepository
from luojia.parsing import parse_document
from luojia.sources import blocks_from_parsed,validate_block,text_hash
from luojia.standard_provenance import project_standard


@dataclass(frozen=True)
class CloudAuthorization:
    authorized: bool
    provider: str
    model: str
    send_scope: str


@dataclass(frozen=True)
class ProcessingConfig:
    index_mode: str = "standard"
    provider: str | None = None
    model: str | None = None
    prompt_version: str | None = None
    chunk_size: int = 700
    chunk_overlap: int = 120
    max_output_chars: int = 100000
    timeout_seconds: float = 30.0
    cloud_authorization: CloudAuthorization | None = None
    parser_version: str = "parsed-sections-v1"

    def validate(self):
        if self.index_mode not in ("standard","ai_assisted"): raise AnalysisError("invalid_mode")
        if (type(self.chunk_size) is not int or self.chunk_size<=0 or type(self.chunk_overlap) is not int
                or not 0<=self.chunk_overlap<self.chunk_size): raise AnalysisError("invalid_chunk_config")
        if (type(self.max_output_chars) is not int or self.max_output_chars<=0
                or type(self.timeout_seconds) not in (int,float) or not math.isfinite(self.timeout_seconds)
                or self.timeout_seconds<=0): raise AnalysisError("invalid_limits")
        if not isinstance(self.parser_version,str) or not self.parser_version.strip(): raise AnalysisError("invalid_parser_version")
        if self.index_mode=="standard":
            if any(v is not None for v in (self.provider,self.model,self.prompt_version,self.cloud_authorization)):
                raise AnalysisError("standard_cannot_enable_ai")
        elif not all(isinstance(v,str) and v.strip() for v in (self.provider,self.model,self.prompt_version)):
            raise AnalysisError("explicit_ai_identity_required")
        if self.cloud_authorization is not None and not isinstance(self.cloud_authorization,CloudAuthorization):
            raise AnalysisError("invalid_cloud_authorization")


@dataclass(frozen=True)
class BuildRequest:
    document_id: int
    build_id: str
    index_mode: str
    document_hash: str
    processing_config: ProcessingConfig
    source_assets: tuple
    parsed: object


@dataclass(frozen=True)
class BuildResult:
    build_id: str
    document_id: int
    index_mode: str
    source_asset_count: int
    segment_count: int
    chunk_count: int
    validation_status: str
    processing_status: str
    processing_duration: float
    provider: str | None
    model: str | None
    prompt_version: str | None
    analysis_status: str
    source_status: str
    vector_status: str
    publication_status: str
    token_usage: dict
    legacy_chunk_uids: tuple[str,...] = ()
    error_code: str = ""
    error_message: str = ""


def ensure_ingestion_schema(db):
    if db.conn.in_transaction: raise ValueError("ingestion schema needs own transaction")
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for table,column in (("ingestion_runs","request_json TEXT NOT NULL,result_json TEXT"),
                             ("ingestion_analyses","analysis_json TEXT NOT NULL"),
                             ("ingestion_quality","quality_json TEXT NOT NULL")):
            conn.execute(f"CREATE TABLE IF NOT EXISTS {table}(build_id TEXT PRIMARY KEY REFERENCES index_builds(build_id) ON DELETE RESTRICT,{column})")


class _CaptureStore:
    def __init__(self,store): self.store,self.vectors = store,{}
    def __getattr__(self,name): return getattr(self.store,name)
    def add_chunks(self,course_id,**kw):
        self.store.add_chunks(course_id,**kw)
        self.vectors.update({uid:tuple(v) for uid,v in zip(kw["ids"],kw["embeddings"])})


class DualModeIngestor:
    def __init__(self,*,db,legacy_store,build_store,embedding_fn,space: EmbeddingSpace,
                 sandbox_root,provider=None,clock=time.perf_counter):
        self.root = Path(sandbox_root).resolve()
        # Explicit experimental placement prevents accidentally selecting default user data.
        if not self.root.name.startswith("phase453a-") or self.root.parent.name!=".tmp":
            raise ValueError("an explicit phase453a isolated workspace is required")
        for path in (db.path,legacy_store.path,build_store.path): self._confined(path)
        self.db,self.legacy_store,self.build_store = db,legacy_store,build_store
        self.embedding_fn,self.space,self.provider,self.clock = embedding_fn,space,provider,clock
        self.sources,self.versions = SourceRepository(db),IndexVersionService(db,build_store)

    def _confined(self,path):
        if not Path(path).resolve().is_relative_to(self.root): raise ValueError("outside isolated ingestion workspace")

    def new_request(self,document_id,parsed,config=ProcessingConfig()):
        config.validate()
        row = self.db.query_one("SELECT stored_path,file_hash FROM documents WHERE id=?",(document_id,))
        if row is None: raise ValueError("document_not_found")
        self._confined(row["stored_path"])
        digest = file_sha256(Path(row["stored_path"]))
        if row["file_hash"]!=digest: raise ValueError("document_hash_mismatch")
        build = self.sources.create_build(document_id=document_id,document_hash=digest,index_mode=config.index_mode,
            parser_version=config.parser_version,chunker_version="legacy-recursive-v1" if config.index_mode=="standard" else "mock-analysis-contract-v1",
            embedding_model=self.space.model,embedding_dimension=self.space.dimension)
        parsed = deepcopy(parsed)
        blocks = blocks_from_parsed(parsed,document_id=document_id,document_hash=digest,parser_version=config.parser_version)
        return BuildRequest(document_id,build.build_id,config.index_mode,digest,config,blocks,parsed)

    def _persist(self,table,build_id,column,value):
        if (table,column) not in (("ingestion_runs","result_json"),("ingestion_analyses","analysis_json"),
                                  ("ingestion_quality","quality_json")): raise ValueError("invalid lab persistence target")
        with self.db.transaction() as conn:
            if table=="ingestion_runs":
                conn.execute("UPDATE ingestion_runs SET result_json=? WHERE build_id=?",(canonical(value),build_id))
            else: conn.execute(f"INSERT INTO {table}(build_id,{column}) VALUES(?,?)",(build_id,canonical(value)))

    def execute(self,request: BuildRequest) -> BuildResult:
        config = request.processing_config
        config.validate()
        build = self.sources.get_build(request.build_id)
        if (build.document_id,build.document_hash,build.index_mode,build.parser_version,build.build_status)!=(
            request.document_id,request.document_hash,request.index_mode,config.parser_version,"created") or request.index_mode!=config.index_mode:
            raise ValueError("request/build identity or mode mismatch")
        row = self.db.query_one("SELECT stored_path FROM documents WHERE id=?",(request.document_id,))
        self._confined(row["stored_path"])
        if file_sha256(Path(row["stored_path"]))!=request.document_hash: raise ValueError("input_file_changed")
        self.db.execute("INSERT INTO ingestion_runs(build_id,request_json) VALUES(?,?)",
                        (request.build_id,canonical({"document_id":request.document_id,"document_hash":request.document_hash,
                            "processing_config":asdict(config),"embedding_space":asdict(self.space)})))
        start = self.clock()
        count,legacy_ids,annotations = 0,(),{}
        validation,analysis,vector = "not_run","not_applicable","not_started"
        usage = {"kind":"not_applicable","prompt_tokens":0,"completion_tokens":0,"estimated_cost":None}
        self.sources.transition(request.build_id,"building")
        try:
            if asdict(parse_document(row["stored_path"]))!=asdict(request.parsed):
                raise AnalysisError("source_snapshot_mismatch")
            expected = blocks_from_parsed(request.parsed,document_id=request.document_id,
                        document_hash=request.document_hash,parser_version=config.parser_version)
            if expected!=request.source_assets or not all(validate_block(b).valid for b in expected):
                raise AnalysisError("source_snapshot_mismatch")
            if config.index_mode=="standard":
                chunks,projections = project_standard(request.parsed,expected,chunk_size=config.chunk_size,chunk_overlap=config.chunk_overlap)
                capture = _CaptureStore(self.legacy_store)
                pipeline = IndexingPipeline(self.db,capture,chunk_size=config.chunk_size,chunk_overlap=config.chunk_overlap)
                # Lab-only scoped substitution: the original parser, splitter, UID,
                # embedding batching and course Chroma write code all execute.
                with patch("luojia.indexing.embed_texts",self.embedding_fn):
                    pipeline.index_document(request.document_id)
                actual = pipeline.chunk_repo.list_by_document(request.document_id)
                if [(c.content,c.page_no,c.section,c.locator) for c in actual] != [
                    (c.content,c.page_no,c.section,c.locator) for c in chunks]:
                    raise AnalysisError("legacy_parsed_result_drift")
                course_id = self.db.scalar("SELECT course_id FROM documents WHERE id=?",(request.document_id,))
                legacy_ids = tuple(_chunk_uid(course_id,request.document_id,c.chunk_index) for c in chunks)
                if tuple(c.chunk_uid for c in actual)!=legacy_ids: raise AnalysisError("legacy_uid_drift")
                segments = tuple(p.segment for p in projections)
                vectors = [VectorInput(s.segment_id,capture.vectors[uid]) for s,uid in zip(segments,legacy_ids)]
                self._persist("ingestion_analyses",request.build_id,"analysis_json",{
                    "kind":"standard_provenance_projection","ai_annotations":{},
                    "projections":[{"legacy_uid":uid,"layout":p.layout,"legacy_text":p.legacy_text,
                                    "embedding_input_hash":text_hash(p.legacy_text),
                                    "source_segment_id":p.segment.segment_id} for uid,p in zip(legacy_ids,projections)]})
            else:
                analysis = "failed"
                if self.provider is None: raise AnalysisError("provider_unavailable")
                if self.provider.transport!="mock_local":
                    consent = config.cloud_authorization
                    if (consent is None or consent.authorized is not True or consent.provider!=config.provider
                        or consent.model!=config.model or consent.send_scope!="retained_normalized_blocks"):
                        raise AnalysisError("cloud_not_authorized")
                    raise AnalysisError("cloud_disabled_in_phase453a")
                if config.cloud_authorization is not None: raise AnalysisError("mock_does_not_need_cloud_authorization")
                if (self.provider.provider_id,self.provider.model_id)!=(config.provider,config.model):
                    raise AnalysisError("provider_identity_mismatch")
                ai_request = AnalysisRequest(request.document_id,request.document_hash,expected,config.prompt_version,config.max_output_chars)
                before = self.clock()
                try: response = self.provider.analyze(ai_request,timeout_seconds=config.timeout_seconds)
                except TimeoutError as exc: raise AnalysisError("provider_timeout") from exc
                except InterruptedError as exc: raise AnalysisError("analysis_interrupted") from exc
                except Exception as exc: raise AnalysisError("provider_failed") from exc
                if self.clock()-before>config.timeout_seconds: raise AnalysisError("provider_timeout")
                parsed_ai = validate_analysis(response,ai_request)
                segments,annotations = parsed_ai.segments,parsed_ai.annotations
                analysis = "complete"
                usage = {"kind":"simulated","prompt_tokens":response.simulated_prompt_tokens,
                         "completion_tokens":response.simulated_completion_tokens,"estimated_cost":None}
                self._persist("ingestion_analyses",request.build_id,"analysis_json",{
                    "kind":"mock_ai_suggestions","annotations":annotations,"provider":config.provider,
                    "model":config.model,"prompt_version":config.prompt_version,"direct_evidence":False})
                vectors = None
            count = len(segments)
            self.sources.save_assets(request.build_id,expected,segments)
            self.sources.transition(request.build_id,"validating")
            self.sources.transition(request.build_id,"ready")
            validation = "passed"
            assets = self.sources.load_assets(request.build_id)
            if vectors is None:
                computed = self.embedding_fn([r.content for r in assets.results],engine="local",model_id=self.space.model,base_url="",api_key="")
                if len(computed)!=count: raise AnalysisError("embedding_count_mismatch")
                vectors = [VectorInput(s.segment_id,tuple(v)) for s,v in zip(segments,computed)]
            self.versions.prepare(request.build_id,self.space)
            self.versions.write_vectors(request.build_id,vectors)
            self.versions.verify(request.build_id)
            vector = "verified"
            result = BuildResult(request.build_id,request.document_id,config.index_mode,len(expected),count,count,
                validation,"succeeded",self.clock()-start,config.provider,config.model,config.prompt_version,
                analysis,"ready",vector,"not_requested",usage,legacy_ids)
        except Exception as exc:
            code = exc.code if isinstance(exc,AnalysisError) else "build_processing_failed"
            # Do not persist raw provider exceptions/payloads: they may contain secrets.
            current = self.sources.get_build(request.build_id)
            if current.build_status in ("created","building","validating"):
                self.sources.transition(request.build_id,"failed",error_code=code,error_message=code)
            vr = self.db.query_one("SELECT vector_status FROM vector_builds WHERE build_id=?",(request.build_id,))
            vector = vr["vector_status"] if vr else "not_started"
            result = BuildResult(request.build_id,request.document_id,config.index_mode,len(request.source_assets),count,count,
                "failed" if isinstance(exc,AnalysisError) and code in ("invalid_source_spans","source_snapshot_mismatch") else validation,
                "failed",self.clock()-start,config.provider,config.model,config.prompt_version,analysis,
                self.sources.get_build(request.build_id).build_status,vector,"not_requested",usage,legacy_ids,code,code)
        self._persist("ingestion_runs",request.build_id,"result_json",asdict(result))
        return result
