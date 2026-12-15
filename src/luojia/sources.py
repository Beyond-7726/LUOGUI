"""Pure-memory source contracts; no database, model, filesystem or index access.

Offsets are Python str indices (Unicode code points), [start, end). Hashes use
SHA-256 over exact UTF-8, with no implicit Unicode or whitespace normalization.
Hashes detect mismatch, not authenticity: callers must supply trusted blocks and
pin the expected document identity. A model may propose spans, never source text.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from luojia.parsing import ParsedDocument

OFFSET_UNIT = "unicode_codepoint"
PARSED_NORMALIZATION_VERSION = "luojia-parsed-section-v1"
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SNAPSHOT_TYPES = ("raw_extracted", "normalized")


def text_hash(text: str) -> str:
    """Hash exact text, including empty strings and combining characters."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SourceBlock:
    source_block_id: str
    document_id: int
    document_hash: str
    parser_version: str
    ordinal: int
    text_snapshot: str
    text_hash: str
    page_no: int | None = None
    section: str = ""
    locator: str = ""
    snapshot_type: str = "raw_extracted"
    normalization_version: str | None = None
    transformations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SourceSpan:
    source_block_id: str
    snapshot_hash: str
    start_offset: int
    end_offset: int
    quote_hash: str
    offset_unit: str = OFFSET_UNIT


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    message: str
    span_index: int | None = None


@dataclass(frozen=True, slots=True)
class ValidationResult:
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.issues


@dataclass(frozen=True, slots=True)
class SegmentProposal:
    """Manual boundary proposal. claimed_text, if present, is only a check."""

    spans: tuple[SourceSpan, ...]
    claimed_text: str | None = None


@dataclass(frozen=True, slots=True)
class SegmentResult:
    content: str | None
    spans: tuple[SourceSpan, ...]
    validation: ValidationResult


class SourceValidationError(ValueError):
    def __init__(self, result: ValidationResult):
        self.validation = result
        super().__init__("; ".join(f"{i.code}: {i.message}" for i in result.issues))


def _failure(code: str, message: str) -> ValidationResult:
    return ValidationResult((ValidationIssue(code, message),))


def _block_id(block: SourceBlock) -> str:
    # Bind content, provenance AND locator metadata. Never use Python hash().
    payload = ["source-block-v1", block.document_id, block.document_hash,
               block.parser_version, block.ordinal, block.text_hash,
               block.snapshot_type, block.normalization_version,
               block.transformations, block.page_no, block.section, block.locator]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return "sb1-" + text_hash(encoded)


def validate_block(block: SourceBlock) -> ValidationResult:
    """Also verifies directly constructed/deserialized blocks, not just factories."""
    if type(block.document_id) is not int or block.document_id <= 0:
        return _failure("invalid_document", "document_id must be a positive integer")
    if not isinstance(block.document_hash, str) or not _HASH.fullmatch(block.document_hash):
        return _failure("invalid_document_hash", "expected lowercase SHA-256")
    if not isinstance(block.parser_version, str) or not block.parser_version.strip():
        return _failure("invalid_parser_version", "parser_version is required")
    if type(block.ordinal) is not int or block.ordinal < 0:
        return _failure("invalid_ordinal", "ordinal must be a nonnegative integer")
    if block.page_no is not None and (type(block.page_no) is not int or block.page_no <= 0):
        return _failure("invalid_page", "unknown page must be None, not a fabricated value")
    if not all(isinstance(s, str) for s in (block.text_snapshot, block.section, block.locator)):
        return _failure("invalid_text", "snapshot and location labels must be strings")
    if block.snapshot_type not in _SNAPSHOT_TYPES:
        return _failure("invalid_snapshot_type", "unsupported snapshot type")
    if (type(block.transformations) is not tuple
            or any(not isinstance(t, str) or not t.strip() for t in block.transformations)):
        return _failure("invalid_transformations", "transformations must be an immutable tuple of names")
    if block.snapshot_type == "raw_extracted":
        if block.normalization_version is not None or block.transformations:
            return _failure("invalid_provenance", "raw extraction must not claim normalization")
    elif (not isinstance(block.normalization_version, str)
          or not block.normalization_version.strip() or not block.transformations):
        return _failure("invalid_provenance", "normalized snapshots need version and transformation history")
    if block.text_hash != text_hash(block.text_snapshot):
        return _failure("text_hash_mismatch", "source text has changed")
    if block.source_block_id != _block_id(block):
        return _failure("block_id_mismatch", "block identity or provenance has changed")
    return ValidationResult()


def create_source_block(*, document_id: int, document_hash: str, parser_version: str,
                        ordinal: int, text_snapshot: str, page_no: int | None = None,
                        section: str = "", locator: str = "",
                        snapshot_type: str = "raw_extracted",
                        normalization_version: str | None = None,
                        transformations: tuple[str, ...] = ()) -> SourceBlock:
    """Create an immutable, self-consistent snapshot. Empty blocks are allowed."""
    from dataclasses import replace

    block = SourceBlock("", document_id, document_hash, parser_version, ordinal,
                        text_snapshot, text_hash(text_snapshot), page_no, section,
                        locator, snapshot_type, normalization_version, transformations)
    # Validate before computing the final identity; only this expected error is skipped.
    result = validate_block(block)
    if result.issues and result.issues[0].code != "block_id_mismatch":
        raise SourceValidationError(result)
    return replace(block, source_block_id=_block_id(block))


def blocks_from_parsed(parsed: ParsedDocument, *, document_id: int,
                       document_hash: str, parser_version: str) -> tuple[SourceBlock, ...]:
    """Copy sections without mutating or re-normalizing existing parser output.

    The legacy parser has already lost raw extraction/cleaning details. Record that
    fact, not an invented raw-to-normalized offset map. parser_version is explicit
    because this adapter cannot determine installed parser/library revisions.
    """
    return tuple(create_source_block(
        document_id=document_id, document_hash=document_hash, parser_version=parser_version,
        ordinal=i, text_snapshot=s.text, page_no=s.page_no, section=s.section,
        locator=s.locator, snapshot_type="normalized",
        normalization_version=PARSED_NORMALIZATION_VERSION,
        transformations=("legacy-parser-cleaning:raw-text-and-edit-map-unavailable",),
    ) for i, s in enumerate(parsed.sections))


def validate_span(block: SourceBlock, span: SourceSpan) -> ValidationResult:
    result = validate_block(block)
    if not result.valid:
        return result
    if span.source_block_id != block.source_block_id:
        return _failure("block_not_found", "span does not address this source block")
    if span.snapshot_hash != block.text_hash:
        return _failure("snapshot_hash_mismatch", "span addresses a different text snapshot")
    if span.offset_unit != OFFSET_UNIT:
        return _failure("invalid_offset_unit", "only Unicode code point offsets are supported")
    start, end = span.start_offset, span.end_offset
    if type(start) is not int or type(end) is not int:
        return _failure("invalid_offset_type", "offsets must be integers, not bool or float")
    if start < 0 or end > len(block.text_snapshot) or start >= end:
        return _failure("invalid_range", "expected 0 <= start < end <= snapshot length")
    if span.quote_hash != text_hash(block.text_snapshot[start:end]):
        return _failure("quote_hash_mismatch", "quote does not match the exact source slice")
    return ValidationResult()


def create_source_span(block: SourceBlock, start_offset: int, end_offset: int) -> SourceSpan:
    """Trusted convenience factory; invalid boundary proposals raise explicitly."""
    # Avoid slicing before range/type validation (Python would silently clamp).
    span = SourceSpan(block.source_block_id, block.text_hash, start_offset, end_offset, "")
    result = validate_span(block, span)
    if result.issues and result.issues[0].code != "quote_hash_mismatch":
        raise SourceValidationError(result)
    return SourceSpan(block.source_block_id, block.text_hash, start_offset, end_offset,
                      text_hash(block.text_snapshot[start_offset:end_offset]))


def extract_span(block: SourceBlock, span: SourceSpan) -> str:
    result = validate_span(block, span)
    if not result.valid:
        raise SourceValidationError(result)
    return block.text_snapshot[span.start_offset:span.end_offset]


def reconstruct_segment(blocks: Sequence[SourceBlock], spans: Sequence[SourceSpan], *,
                        document_id: int, document_hash: str,
                        claimed_text: str | None = None) -> SegmentResult:
    """Fail closed; concatenate exact slices, with NO implicit separators.

    Gaps are allowed but remain explicit spans. Overlap, duplicate spans, reverse
    order, mixed documents or parser/snapshot lineages are not. No partial content
    is returned on failure. Blocks form one trusted document snapshot catalog.
    """
    spans = tuple(spans)

    def fail(code: str, message: str, index: int | None = None) -> SegmentResult:
        return SegmentResult(None, spans, ValidationResult((ValidationIssue(code, message, index),)))

    if type(document_id) is not int or document_id <= 0:
        return fail("invalid_document", "expected document identity must be a positive integer")
    if not isinstance(document_hash, str) or not _HASH.fullmatch(document_hash):
        return fail("invalid_document_hash", "expected document SHA-256 must be explicit")
    catalog: dict[str, SourceBlock] = {}
    ordinals: set[int] = set()
    lineage = None
    for block in blocks:
        check = validate_block(block)
        if not check.valid:
            return SegmentResult(None, spans, check)
        if (block.document_id, block.document_hash) != (document_id, document_hash):
            return fail("document_mismatch", "source belongs to another document or revision")
        current = (block.parser_version, block.snapshot_type,
                   block.normalization_version, block.transformations)
        if lineage is not None and current != lineage:
            return fail("lineage_mismatch", "cannot combine different parser/snapshot lineages")
        lineage = current
        if block.source_block_id in catalog or block.ordinal in ordinals:
            return fail("duplicate_block", "duplicate block ID or ambiguous ordinal")
        catalog[block.source_block_id] = block
        ordinals.add(block.ordinal)
    if not spans:
        return fail("empty_spans", "a segment requires at least one nonempty span")
    previous: tuple[int, int] | None = None
    parts: list[str] = []
    for i, span in enumerate(spans):
        block = catalog.get(span.source_block_id)
        if block is None:
            return fail("block_not_found", "source block is absent from trusted catalog", i)
        check = validate_span(block, span)
        if not check.valid:
            issue = check.issues[0]
            return fail(issue.code, issue.message, i)
        if previous is not None:
            ordinal, end = previous
            if block.ordinal < ordinal or (block.ordinal == ordinal and span.start_offset < end):
                return fail("span_order", "spans must be ordered and nonoverlapping", i)
        previous = (block.ordinal, span.end_offset)
        parts.append(extract_span(block, span))
    content = "".join(parts)
    if claimed_text is not None and claimed_text != content:
        return fail("content_mismatch", "external text is not the reconstructed original")
    return SegmentResult(content, spans, ValidationResult())


def validate_snapshot_mapping(source: SourceBlock, target: SourceBlock) -> ValidationResult:
    """Only an exact identity map is provable here; never guess cleaned offsets."""
    for block in (source, target):
        check = validate_block(block)
        if not check.valid:
            return check
    if ((source.document_id, source.document_hash, source.parser_version, source.ordinal)
            != (target.document_id, target.document_hash, target.parser_version, target.ordinal)):
        return _failure("mapping_source_mismatch", "blocks do not identify the same extraction unit")
    if source.text_snapshot != target.text_snapshot:
        return _failure("mapping_unproven", "no verified edit map exists for changed text")
    return ValidationResult()


def validate_manual_segments(blocks: Sequence[SourceBlock], proposals: Sequence[SegmentProposal], *,
                             document_id: int, document_hash: str) -> tuple[SegmentResult, ...]:
    """Boundary-only prototype. Each segment validates independently.

    Across segments overlaps/gaps are allowed (as in normal chunk overlap). This
    is not a whole-document coverage validator, nor an AI semantic chunker.
    """
    return tuple(reconstruct_segment(blocks, p.spans, document_id=document_id,
                                    document_hash=document_hash, claimed_text=p.claimed_text)
                 for p in proposals)
