"""Separate real-provider coordinator, without changing 3A/2A/2B protected code."""

from dataclasses import asdict
from pathlib import Path

from luojia.build_vectors import canonical
from luojia.indexing import file_sha256
from luojia.index_versions import IndexVersionService,VectorInput
from luojia.ingestion_ai import AnalysisRequest,validate_analysis
from luojia.parsing import parse_document
from luojia.source_repository import SourceRepository
from luojia.sources import blocks_from_parsed


class RealAnalysisBuildRunner:
    def __init__(self,*,db,store,embedding_fn,space,sandbox_root):
        self.root=Path(sandbox_root).resolve()
        if not self.root.name.startswith(("phase453a-","phase453b-")) or self.root.parent.name!=".tmp":
            raise ValueError("isolated workspace required")
        if not all(Path(p).resolve().is_relative_to(self.root) for p in (db.path,store.path)):
            raise ValueError("outside workspace")
        self.db,self.sources,self.versions=db,SourceRepository(db),IndexVersionService(db,store)
        self.embed,self.space=embedding_fn,space
    async def execute(self,request,provider,*,timeout_seconds=60):
        if (request.processing_config.provider,request.processing_config.model)!=(provider.provider_id,provider.model_id):
            raise ValueError("provider selection mismatch")
        build=self.sources.get_build(request.build_id)
        if (build.document_id,build.document_hash,build.index_mode)!=(request.document_id,request.document_hash,"ai_assisted"):
            raise ValueError("build identity mismatch")
        path=Path(self.db.query_one("SELECT stored_path FROM documents WHERE id=?",(build.document_id,))[0]).resolve()
        if not path.is_relative_to(self.root) or file_sha256(path)!=build.document_hash or asdict(parse_document(path))!=asdict(request.parsed):
            raise ValueError("source input changed")
        if blocks_from_parsed(request.parsed,document_id=build.document_id,document_hash=build.document_hash,
                              parser_version=build.parser_version)!=request.source_assets:
            raise ValueError("untrusted source snapshot")
        ai_request=AnalysisRequest(build.document_id,build.document_hash,request.source_assets,request.processing_config.prompt_version,request.processing_config.max_output_chars)
        response=await provider.analyze_async(ai_request,timeout_seconds=timeout_seconds)
        checked=validate_analysis(response,ai_request)
        provider.ledger.stage(response.task_id,"running","source_persistence")
        annotations={k:[{**v,"provenance":"real_ai_suggestion","direct_evidence":False} for v in values] for k,values in checked.annotations.items()}
        if provider.cancel.cancelled: raise ValueError("cancelled before source persistence")
        state=self.sources.get_build(build.build_id).build_status
        if state=="created": self.sources.transition(build.build_id,"building");state="building"
        if state=="building":
            self.sources.save_assets(build.build_id,request.source_assets,checked.segments)
            self.sources.transition(build.build_id,"validating");state="validating"
        if state=="validating": self.sources.transition(build.build_id,"ready")
        assets=self.sources.load_assets(build.build_id)
        if assets.segments!=checked.segments: raise ValueError("persisted analysis differs")
        row=self.db.query_one("SELECT vector_status FROM vector_builds WHERE build_id=?",(build.build_id,))
        if row is None: self.versions.prepare(build.build_id,self.space);status="not_started"
        else: status=row[0]
        provider.ledger.stage(response.task_id,"running","vector_building")
        if status=="not_started":
            if provider.cancel.cancelled: raise ValueError("cancelled before vector stage")
            vectors=self.embed([r.content for r in assets.results],engine="local",model_id=self.space.model,base_url="",api_key="")
            self.versions.write_vectors(build.build_id,[VectorInput(s.segment_id,tuple(v)) for s,v in zip(assets.segments,vectors)])
            status="validating"
        if status=="validating": self.versions.verify(build.build_id)
        elif status!="verified": raise ValueError("vector stage requires new build and reconciliation")
        with self.versions._tx() as conn: self.versions._check(conn,build.build_id)
        provider.ledger.stage(response.task_id,"completed","vector_verified")
        return {"build_id":build.build_id,"document_hash":build.document_hash,"observation_kind":response.observation_kind,
                "source_status":"ready","vector_status":"verified","publication_status":"not_requested",
                "annotations":annotations,"usage":response.usage,"model_returned":response.model_returned,
                "prompt_version":response.prompt_version}
