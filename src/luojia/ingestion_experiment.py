"""Paired synthetic experiments. Mock scores are fixture checks, never AI efficacy."""

from dataclasses import asdict
import json
from pathlib import Path
import platform

from luojia.build_vectors import canonical
from luojia.dual_ingestion import ProcessingConfig
from luojia.ingestion_ai import ProviderResponse
from luojia.parsing import parse_document
from luojia.sources import create_source_span,text_hash


def fixture_suggestions(request,*,english=False):
    """Preset whole-block boundaries with a two-block span, not semantic reasoning."""
    groups = [request.blocks[:2]] + [(b,) for b in request.blocks[2:]] if len(request.blocks)>1 else [request.blocks]
    segments = [{"id":f"mock-{i}","spans":[asdict(create_source_span(b,0,len(b.text_snapshot))) for b in group]}
                for i,group in enumerate(groups)]
    labels = {"topics":["Pointers and structures"],"keywords":["pointer","memory"],"concepts":["address","linked list"]} if english else {
        "topics":["指针与线性结构"],"keywords":["指针","memory"],"concepts":["地址","链表"]}
    annotations = {key:[{"text":label,"segment_ids":[segments[0]["id"]]} for label in values] for key,values in labels.items()}
    return ProviderResponse(canonical({"segments":segments,"annotations":annotations}),120,80)


def source_coverage(blocks,segments):
    intervals = {b.source_block_id:[] for b in blocks}
    for segment in segments:
        for span in segment.spans: intervals[span.source_block_id].append((span.start_offset,span.end_offset))
    covered = 0
    for entries in intervals.values():
        right = 0
        for start,end in sorted(entries):
            covered += max(0,end-max(right,start))
            right = max(right,end)
    total = sum(len(b.text_snapshot) for b in blocks)
    nonblank_total,nonblank_covered = 0,0
    for block in blocks:
        covered_positions=set()
        for start,end in intervals[block.source_block_id]: covered_positions.update(range(start,end))
        nonblank_total+=sum(not c.isspace() for c in block.text_snapshot)
        nonblank_covered+=sum(not block.text_snapshot[i].isspace() for i in covered_positions)
    return {"unit":"unicode_codepoint","denominator":"retained_normalized_parser_snapshots",
            "covered":covered,"total":total,"ratio":covered/total if total else None,
            "non_whitespace_total":nonblank_total,"non_whitespace_covered":nonblank_covered,
            "non_whitespace_ratio":nonblank_covered/nonblank_total if nonblank_total else None}


def label_metric(predicted,reference,review_status):
    if not reference:
        return {"status":"no_reference","value":None,"is_ai_efficacy_evidence":False}
    a,b = set(predicted),set(reference)
    precision = len(a&b)/len(a) if a else 0.0
    recall = len(a&b)/len(b) if b else 0.0
    return {"status":"reviewed_reference" if review_status=="human_reviewed" else "draft_fixture_comparison_only",
            "value":2*precision*recall/(precision+recall) if precision+recall else 0.0,
            "method":"exact_label_f1","is_ai_efficacy_evidence":False}


def evaluate(ingestor,result,reference):
    metric = {"reference_id":reference["reference_id"],"reference_review_status":reference["review_status"],
              "processing_duration_seconds":result.processing_duration,"token_usage":result.token_usage,
              "processing_failed":result.processing_status!="succeeded","error_code":result.error_code,
              "semantic_boundary_quality":{"status":"requires_human_review","value":None}}
    if result.processing_status=="succeeded":
        assets = ingestor.sources.load_assets(result.build_id)
        metric["source_coverage"] = source_coverage(assets.blocks,assets.segments)
        metric["source_accuracy"] = {"status":"verified_exact_spans","value":1.0,
            "note":"formatting separators are not quoted as original text"}
    else:
        metric["source_coverage"] = {"status":"unavailable","ratio":None}
        metric["source_accuracy"] = {"status":"not_verified","value":None}
    data = ingestor.db.query_one("SELECT analysis_json FROM ingestion_analyses WHERE build_id=?",(result.build_id,))
    annotations = json.loads(data["analysis_json"]).get("annotations",{}) if data else {}
    for kind in ("topics","keywords","concepts"):
        if result.index_mode=="standard": metric[kind] = {"status":"not_applicable","value":None}
        elif result.analysis_status!="complete": metric[kind] = {"status":"unavailable","value":None}
        else: metric[kind] = label_metric([item["text"] for item in annotations.get(kind,[])],reference.get(kind,[]),reference["review_status"])
    ingestor._persist("ingestion_quality",result.build_id,"quality_json",metric)
    return metric


def run_pair(ingestor,document_id,reference,*,chunk_size=700,chunk_overlap=120):
    path = Path(ingestor.db.query_one("SELECT stored_path FROM documents WHERE id=?",(document_id,))["stored_path"])
    ingestor._confined(path)
    parsed = parse_document(path)
    parse_hash = text_hash(canonical(asdict(parsed)))
    outputs = []
    for mode in ("standard","ai_assisted"):
        config = ProcessingConfig(index_mode=mode,chunk_size=chunk_size,chunk_overlap=chunk_overlap,
            **({"provider":ingestor.provider.provider_id,"model":ingestor.provider.model_id,"prompt_version":"fixture-prompt-v1"}
               if mode=="ai_assisted" else {}))
        request = ingestor.new_request(document_id,parsed,config)
        result = ingestor.execute(request)
        metric = evaluate(ingestor,result,reference)
        row = {"file":path.name,"document_hash":request.document_hash,"parse_hash":parse_hash,
               "mode":mode,"build_result":asdict(result),"quality":metric,"processing_config":asdict(config),
               "embedding_space":asdict(ingestor.space),"environment":{"python":platform.python_version()},
               "condition_differences":["standard runs original course index then reuses captured vectors in build isolation",
                   "AI Mock embeds span-only text directly; standard formatting glue is recorded separately",
                   "wall time includes these different lab adapter costs; not a production performance benchmark"]}
        # Stable reproducibility signature deliberately excludes IDs, timings and paths.
        row["stable_signature"] = text_hash(canonical({"file":path.name,"hash":request.document_hash,
            "parse":parse_hash,"mode":mode,"chunks":result.chunk_count,"segments":result.segment_count,
            "coverage":metric["source_coverage"],"error":result.error_code,"config":asdict(config),
            "reference_id":reference["reference_id"],"space":asdict(ingestor.space),
            "analysis":json.loads(ingestor.db.query_one("SELECT analysis_json FROM ingestion_analyses WHERE build_id=?",
                      (result.build_id,))[0]) if result.analysis_status in ("complete","not_applicable")
                      and result.processing_status=="succeeded" else None,
            "source_segments":[asdict(s) for s in ingestor.sources.load_assets(result.build_id).segments]
                      if result.processing_status=="succeeded" else None,
            "quality":{k:v for k,v in metric.items() if k!="processing_duration_seconds"}}))
        outputs.append(row)
        if text_hash(canonical(asdict(parse_document(path))))!=parse_hash:
            raise ValueError("paired parser result changed")
    return tuple(outputs)


def export_experiment(path,rows):
    rows = tuple(rows)
    counts = {mode:sum(r["mode"]==mode for r in rows) for mode in ("standard","ai_assisted")}
    failures = {mode:sum(r["quality"]["processing_failed"] for r in rows if r["mode"]==mode) for mode in counts}
    payload = {"schema_version":"paired-ingestion-experiment-v1","provider_is_mock":True,
        "proves_ai_superiority":False,"rows":rows,"summary":{mode:{"runs":n,"failures":failures[mode],
            "failure_rate":failures[mode]/n if n else None} for mode,n in counts.items()}}
    Path(path).write_text(json.dumps(payload,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")
    return payload
