"""Strict AI suggestion boundary. Phase 3A only permits local mock transport."""

import json
from dataclasses import dataclass
from typing import Protocol

from luojia.source_repository import SourceSegment
from luojia.sources import SourceSpan,reconstruct_segment


class AnalysisError(ValueError):
    def __init__(self,code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AnalysisRequest:
    document_id: int
    document_hash: str
    blocks: tuple
    prompt_version: str
    max_output_chars: int


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    simulated_prompt_tokens: int | None = None
    simulated_completion_tokens: int | None = None


class AIProvider(Protocol):
    provider_id: str
    model_id: str
    transport: str

    def analyze(self,request: AnalysisRequest, *, timeout_seconds: float) -> ProviderResponse: ...


class MockAIProvider:
    transport = "mock_local"

    def __init__(self,response,*,provider_id="fixture-mock",model_id="scripted-v1"):
        self.response,self.provider_id,self.model_id = response,provider_id,model_id
        self.calls = 0

    def analyze(self,request,*,timeout_seconds):
        self.calls += 1
        value = self.response(request) if callable(self.response) else self.response
        return value if isinstance(value,ProviderResponse) else ProviderResponse(value)


@dataclass(frozen=True)
class ValidatedAnalysis:
    segments: tuple[SourceSegment,...]
    annotations: dict


def _check(condition,code):
    if not condition: raise AnalysisError(code)


def validate_analysis(response: ProviderResponse,request: AnalysisRequest) -> ValidatedAnalysis:
    """Same validation boundary for a future real provider; no trusted AI prose."""
    _check(isinstance(response,ProviderResponse) and isinstance(response.text,str),"invalid_response")
    _check(len(response.text)<=request.max_output_chars,"output_too_long")
    try:
        def unique(pairs):
            result = {}
            for key,value in pairs:
                _check(key not in result,"duplicate_json_key")
                result[key]=value
            return result
        data = json.loads(response.text,object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(AnalysisError("invalid_json_number")))
    except (json.JSONDecodeError,RecursionError) as exc:
        raise AnalysisError("invalid_json") from exc
    _check(type(data) is dict and set(data)=={"segments","annotations"},"invalid_analysis_schema")
    _check(type(data["segments"]) is list and 0<len(data["segments"])<=1000,"empty_or_excess_segments")
    segments,ids = [],set()
    fields = {"source_block_id","snapshot_hash","start_offset","end_offset","quote_hash","offset_unit"}
    for entry in data["segments"]:
        _check(type(entry) is dict and set(entry) in ({"id","spans"},{"id","spans","claimed_text"}),"invalid_segment_schema")
        sid = entry["id"]
        _check(isinstance(sid,str) and 0<len(sid)<=128 and sid not in ids,"invalid_segment_id")
        _check(type(entry["spans"]) is list and 0<len(entry["spans"])<=1000,"invalid_span_list")
        spans = []
        for raw in entry["spans"]:
            _check(type(raw) is dict and set(raw)==fields,"invalid_span_schema")
            _check(all(isinstance(raw[k],str) for k in fields-{"start_offset","end_offset"}),"invalid_span_types")
            spans.append(SourceSpan(**raw))
        if "claimed_text" in entry: _check(isinstance(entry["claimed_text"],str),"invalid_claimed_text")
        result = reconstruct_segment(request.blocks,spans,document_id=request.document_id,
                    document_hash=request.document_hash,claimed_text=entry.get("claimed_text"))
        _check(result.validation.valid,"invalid_source_spans")
        ids.add(sid)
        segments.append(SourceSegment(sid,tuple(spans)))
    annotations = data["annotations"]
    allowed = {"topics","chapters","knowledge_points","keywords","concepts","summaries","relations"}
    _check(type(annotations) is dict and set(annotations)<=allowed,"invalid_annotations")
    normalized = {}
    for kind,items in annotations.items():
        _check(type(items) is list and len(items)<=100,"invalid_annotation_list")
        normalized[kind] = []
        for item in items:
            _check(type(item) is dict and set(item)=={"text","segment_ids"},"invalid_annotation_schema")
            _check(isinstance(item["text"],str) and 0<len(item["text"])<=2000,"invalid_annotation_text")
            _check(type(item["segment_ids"]) is list and bool(item["segment_ids"])
                   and all(isinstance(s,str) and s in ids for s in item["segment_ids"]),"invalid_annotation_evidence")
            normalized[kind].append({**item,"provenance":"mock_ai_suggestion","direct_evidence":False})
    for count in (response.simulated_prompt_tokens,response.simulated_completion_tokens):
        _check(count is None or (type(count) is int and count>=0),"invalid_simulated_usage")
    return ValidatedAnalysis(tuple(segments),normalized)
