"""Deterministic, complete source partitions; no AI, IO, billing or truncation."""
from dataclasses import dataclass
from luojia.ai_task_store import canonical
from luojia.ingestion_ai import AnalysisRequest
from luojia.sources import create_source_block
from luojia.sources import text_hash

VERSION='organization-parts-v2'
PROMPT='s6-organization-prompt-v4'
BLOCK_CHARS=6000
MESSAGE_CHARS=60000
MAX_PARTS=200


@dataclass(frozen=True)
class PartRequest(AnalysisRequest):
    source_partition: dict


def scope(index,total,blocks=()):
    return dict(version=VERSION,index=index,total=total,blocks_hash=text_hash(canonical([b.source_block_id for b in blocks])))


def partition_blocks(blocks,context):
    """Preserve all nonempty text, Unicode offsets and parser provenance."""
    from luojia.organization_protocol import organizing_messages
    slices=[]
    for b in blocks:
        for start in range(0,len(b.text_snapshot),BLOCK_CHARS):
            end=min(start+BLOCK_CHARS,len(b.text_snapshot))
            slices.append(create_source_block(document_id=b.document_id,document_hash=b.document_hash,parser_version=b.parser_version,
                ordinal=len(slices),text_snapshot=b.text_snapshot[start:end],page_no=b.page_no,section=b.section,
                locator=b.locator+f' · 解析段{b.ordinal+1}字符[{start},{end}) · '+b.source_block_id,snapshot_type='normalized',
                normalization_version=b.normalization_version,transformations=(*b.transformations,f'{VERSION}:unicode-codepoint-slices:{BLOCK_CHARS}')))
    if not slices:raise ValueError('empty_or_invalid_sources')
    groups=[];current=[]
    def fits(items):
        request=PartRequest(items[0].document_id,items[0].document_hash,tuple(items),PROMPT,64000,scope(MAX_PARTS-1,MAX_PARTS,items))
        return len(canonical(organizing_messages(request,context)))<=MESSAGE_CHARS
    for b in slices:
        if not fits([*current,b]):
            if not current or not fits([b]):raise ValueError('分段后整理上下文仍过长，请减少文件夹或标签后再预览。')
            groups.append(tuple(current));current=[]
        current.append(b)
    if current:groups.append(tuple(current))
    if len(groups)>MAX_PARTS:raise ValueError('这份资料需要超过200段，请先拆分文件后整理。')
    return groups


def select_partition(blocks,context,part):
    if type(part) is not dict or set(part)!={'version','index','total','blocks_hash'} or part['version']!=VERSION:
        raise ValueError('invalid_source_partition')
    if type(part['index']) is not int or type(part['total']) is not int or not 0<=part['index']<part['total']<=MAX_PARTS:
        raise ValueError('invalid_source_partition')
    groups=partition_blocks(blocks,context)
    if part['total']!=len(groups) or part!=scope(part['index'],len(groups),groups[part['index']]):raise ValueError('source_partition_changed')
    return groups[part['index']]
