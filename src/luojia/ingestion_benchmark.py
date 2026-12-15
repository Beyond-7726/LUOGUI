"""Human review/pre-registration gates and separately reported quality/performance."""

import json
import math
import statistics
from pathlib import Path

from luojia.build_vectors import canonical
from luojia.sources import text_hash


def freeze_registration(path,registration):
    if not registration.get("approved_by") or registration.get("status")!="approved":
        raise ValueError("human approval required before formal experiment")
    required={"dataset_hashes","thresholds","annotation_version","scoring_version","approved_by","status"}
    if not required<=set(registration) or not registration["thresholds"]:
        raise ValueError("incomplete preregistration")
    text=canonical(registration)
    with Path(path).open("x",encoding="utf-8") as f: f.write(text)
    return text_hash(text)


def validate_human_reference(reference,*,document_hash,require_two=True):
    if reference.get("document_hash")!=document_hash or reference.get("status")!="human_reviewed":
        raise ValueError("unreviewed reference")
    reviewers=reference.get("reviewers",[])
    if len(set(reviewers))<(2 if require_two else 1) or any(not r for r in reviewers):
        raise ValueError("independent human reviewers required")
    if not reference.get("version") or (reference.get("disagreement") and not reference.get("arbitrator")):
        raise ValueError("unresolved annotation disagreement")
    return True


def labels(predicted,expected):
    a,b=set(predicted),set(expected)
    if not b: return {"status":"no_reference","precision":None,"recall":None,"f1":None}
    p=len(a&b)/len(a) if a else 0;r=len(a&b)/len(b)
    return {"status":"scored","precision":p,"recall":r,"f1":2*p*r/(p+r) if p+r else 0}


def performance(calls):
    elapsed=[c["latency"] for c in calls if c.get("latency") is not None]
    known=[json.loads(c["usage_json"]) for c in calls if c.get("usage_json")]
    n=len(calls)
    return {"calls":n,"mean_seconds":statistics.mean(elapsed) if elapsed else None,
        "p50_seconds":statistics.median(elapsed) if elapsed else None,
        "p95_seconds_nearest_rank":sorted(elapsed)[math.ceil(.95*len(elapsed))-1] if elapsed else None,
        "usage_known_calls":len(known),"usage_unknown_calls":n-len(known),
        "input_tokens":sum(k.get("prompt_tokens",0) for k in known) if known else None,
        "output_tokens":sum(k.get("completion_tokens",0) for k in known) if known else None,
        "timeout_rate":sum(c["state"]=="timed_out" for c in calls)/n if n else None,
        "failure_rate":sum(c["state"]!="response_received" for c in calls)/n if n else None,
        "automatic_retries":0,"retrieval_metrics":{"status":"not_measured","recall_at_k":None,"precision_at_k":None,"mrr":None,"ndcg":None}}
