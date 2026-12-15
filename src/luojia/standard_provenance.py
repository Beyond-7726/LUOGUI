"""Verified provenance projection for the unchanged legacy recursive splitter.

This is a positional execution trace, not text search/alignment. Every stage is
checked against the existing helpers. Generated separator newlines are marked as
formatting, never quoted as source. Drift fails closed; this is not a new splitter.
"""

from dataclasses import dataclass

from luojia import chunking as legacy
from luojia.source_repository import SourceSegment
from luojia.sources import create_source_span, extract_span


@dataclass(frozen=True)
class _Piece:
    text: str
    positions: tuple[int | None, ...]

    def part(self, start, end=None):
        return _Piece(self.text[start:end], self.positions[start:end])

    def strip(self):
        left = len(self.text) - len(self.text.lstrip())
        end = len(self.text.rstrip())
        return self.part(left, max(left, end))


def _join(a, b):
    return _Piece(a.text + "\n" + b.text, a.positions + (None,) + b.positions)


def _split(piece, separators, size):
    if len(piece.text) <= size:
        return [piece] if piece.text else []
    if not separators:
        return [piece.part(i,i+size) for i in range(0,len(piece.text),size)]
    parts = legacy._split_keep_separator(piece.text,separators[0])
    if len(parts) <= 1:
        return _split(piece,separators[1:],size)
    cursor, output, buffer = 0, [], _Piece("",())
    for text in parts:
        part = piece.part(cursor,cursor+len(text))
        cursor += len(text)
        if len(text) > size:
            if buffer.text: output.append(buffer)
            buffer = _Piece("",())
            output.extend(_split(part,separators[1:],size))
        elif len(buffer.text)+len(text) <= size:
            buffer = _Piece(buffer.text+text,buffer.positions+part.positions)
        else:
            if buffer.text: output.append(buffer)
            buffer = part
    if buffer.text: output.append(buffer)
    return [p for p in output if p.text.strip()]


def _trace_section(block, size, overlap):
    root = _Piece(block.text_snapshot,tuple(range(len(block.text_snapshot)))).strip()
    pieces = _split(root,legacy._SEPARATORS,size)
    if [p.text for p in pieces] != legacy._recursive_split(root.text,legacy._SEPARATORS,size):
        raise ValueError("legacy recursive trace drift")
    pieces = [p.strip() for p in pieces if p.text.strip()]
    merged = []
    for p in pieces:
        if merged and len(p.text.strip()) < legacy.MIN_CHUNK_CHARS:
            merged[-1] = _join(merged[-1],p).strip()
        else: merged.append(p)
    if len(merged)>1 and len(merged[0].text.strip()) < legacy.MIN_CHUNK_CHARS:
        head = merged.pop(0)
        merged[0] = _join(head,merged[0]).strip()
    if len(merged)>1 and len(merged[-1].text.strip()) < legacy.MIN_CHUNK_CHARS:
        tail = merged.pop()
        merged[-1] = _join(merged[-1],tail).strip()
    if [p.text for p in merged] != legacy._merge_short_chunks([p.text for p in pieces],legacy.MIN_CHUNK_CHARS):
        raise ValueError("legacy merge trace drift")
    texts = legacy._apply_overlap([p.text for p in merged],overlap)
    output = []
    for i,(text,p) in enumerate(zip(texts,merged)):
        if i == 0 or text == p.text:
            output.append(p)
            continue
        # Existing helper adds only a stripped previous-tail + '\n' prefix.
        length = len(text)-len(p.text)-1
        previous = merged[i-1]
        end = len(previous.text.rstrip())
        tail = previous.part(end-length,end)
        traced = _join(tail,p)
        if traced.text != text or length < 1:
            raise ValueError("legacy overlap trace drift")
        output.append(traced)
    return output


@dataclass(frozen=True)
class StandardProjection:
    segment: SourceSegment
    legacy_text: str
    layout: tuple[dict, ...]

    def render(self, blocks):
        by_id = {b.source_block_id:b for b in blocks}
        return "".join(part["format"] if "format" in part else
                       extract_span(by_id[self.segment.spans[part["span"]].source_block_id],
                                    self.segment.spans[part["span"]]) for part in self.layout)


def project_standard(parsed, blocks, *, chunk_size, chunk_overlap):
    """Return unchanged TextChunks and proven source segments/formatting layout."""
    if len(blocks) != len(parsed.sections):
        raise ValueError("parsed/source block count mismatch")
    expected = legacy.chunk_document(parsed,chunk_size=chunk_size,overlap=chunk_overlap)
    projections = []
    for block, section in zip(blocks,parsed.sections):
        if (block.text_snapshot,block.page_no,block.section,block.locator) != (
                section.text,section.page_no,section.section,section.locator):
            raise ValueError("parsed/source snapshot mismatch")
        for piece in _trace_section(block,chunk_size,chunk_overlap):
            spans, layout = [], []
            i = 0
            while i < len(piece.text):
                position = piece.positions[i]
                j = i+1
                if position is None:
                    while j < len(piece.text) and piece.positions[j] is None: j += 1
                    layout.append({"format":piece.text[i:j]})
                else:
                    while j < len(piece.text) and piece.positions[j] == position+j-i: j += 1
                    spans.append(create_source_span(block,position,position+j-i))
                    layout.append({"span":len(spans)-1})
                i = j
            segment = SourceSegment(f"standard-{len(projections):05d}",tuple(spans))
            projection = StandardProjection(segment,piece.text,tuple(layout))
            if projection.render(blocks) != piece.text:
                raise ValueError("legacy source projection failed")
            projections.append(projection)
    if [p.legacy_text for p in projections] != [c.content for c in expected]:
        raise ValueError("legacy chunk output drift")
    return tuple(expected),tuple(projections)
