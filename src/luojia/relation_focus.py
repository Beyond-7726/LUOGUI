"""Literal, document-scoped concepts and knowledge points, without semantic merging."""
from dataclasses import asdict
import json
from luojia.sources import SourceBlock,SourceSpan,create_source_span,validate_span,extract_span
from luojia.saved_searches import canonical,digest

FOCUS_KINDS={'concept':'概念','knowledge_point':'知识点'}


def anchors(sides,choices):
    if not isinstance(choices,list) or len(choices)!=2:raise ValueError('请填写双方概念或知识点。')
    result=[]
    for side,choice in zip(sides,choices):
        if type(choice) is not dict or set(choice)!={'kind','text'} or choice['kind'] not in FOCUS_KINDS:raise ValueError('概念/知识点类型无效。')
        value=choice['text'];limit=100 if choice['kind']=='concept' else 300
        if not isinstance(value,str) or not value.strip() or value!=value.strip() or len(value)>limit:raise ValueError('概念为1至100字，知识点为1至300字，首尾不能有空白。')
        start=side['quote'].find(value)
        if start<0:raise ValueError('概念或知识点必须逐字出现在本侧所选摘录中，不能仅凭名称改写或推断。')
        block=SourceBlock(**{**side['block'],'transformations':tuple(side['block']['transformations'])})
        absolute=side['span']['start_offset']+start
        result.append(dict(kind=choice['kind'],text=value,span=asdict(create_source_span(block,absolute,absolute+len(value)))))
    identities=[(s['document']['id'],c['kind'],c['text']) for s,c in zip(sides,result)]
    if identities[0]==identities[1]:raise ValueError('不能建立同一资料内同一概念/知识点指向自身的联系。')
    return result


def validate(sides,focus):
    try:
        expected=anchors(sides,[dict(kind=f['kind'],text=f['text']) for f in focus])
        if canonical(expected)!=canonical(focus):raise ValueError()
        for side,f in zip(sides,focus):
            block=SourceBlock(**{**side['block'],'transformations':tuple(side['block']['transformations'])});span=SourceSpan(**f['span'])
            if not validate_span(block,span).valid or extract_span(block,span)!=f['text']:raise ValueError()
    except (TypeError,KeyError,ValueError):raise ValueError('概念/知识点原文定位完整性检查失败。') from None


def identity(sides,focus):
    return [(s['document']['id'],f['kind'],f['text']) for s,f in zip(sides,focus)]


def graph(records):
    """At most one visible page. Nodes have document-scoped identities, not global terms."""
    if not isinstance(records,list) or len(records)>25:raise ValueError('联系图每次最多展示25条联系。')
    from luojia.knowledge_relations import KINDS
    nodes={};edges=[]
    for record in records:
        p=record['payload'];ids=[]
        focus=p.get('focus')
        if focus is not None:validate(p['sides'],focus)
        for index,side in enumerate(p['sides']):
            d=side['document']
            item=(d['id'],focus[index]['kind'],focus[index]['text']) if focus else (d['id'],'document','')
            nid='n'+digest(canonical(item))[:24];ids.append(nid)
            term=(FOCUS_KINDS[focus[index]['kind']]+': '+focus[index]['text'][:65]+('…' if len(focus[index]['text'])>65 else '')+'\n') if focus else ''
            nodes[nid]=term+'资料 #'+str(d['id'])+': '+d['filename'][:80]
        edges.append((ids,p['relation_type'],p['status']))
    quote=lambda value:json.dumps(value,ensure_ascii=False)
    lines=['digraph G {','graph [rankdir=LR];','node [shape=box];']
    for nid,label in nodes.items():lines.append(nid+' [label='+quote(label)+'];')
    for ids,kind,status in edges:
        attrs=['label='+quote(KINDS[kind]),'dir='+('forward' if kind=='prerequisite' else 'none')]
        if status=='archived':attrs.append('style=dashed')
        lines.append(ids[0]+' -> '+ids[1]+' ['+','.join(attrs)+'];')
    lines.append('}');return '\n'.join(lines)
