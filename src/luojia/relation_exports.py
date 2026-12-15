"""Self-contained, bounded evidence exports; never read original files or call models."""
from io import BytesIO
import hashlib,json,re,zipfile
from luojia.ai_task_store import now
from luojia.knowledge_relations import KnowledgeRelations,KINDS,BASES
from luojia.saved_searches import canonical,digest

NOTICE='用户确认建立的知识联系及历史证据；本次导出未核验当前原文，不证明关系结论正确。JSON包含保存时完整来源段落、摘录和AI审核快照，请确认分享范围。'
MAX_BYTES=20*1024*1024


def text(value):
    value=str(value).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')
    return re.sub(r'([\\`*_\[\]#|])',r'\\\1',value)


def code(value):
    fence='`'*max(3,1+max([len(m.group()) for m in re.finditer(r'`+',value)] or [0]))
    return fence+'text\n'+value+'\n'+fence


class RelationExports:
    def __init__(self,db):self.db=db;self.relations=KnowledgeRelations(db)

    def markdown(self,record):
        p=record['payload']
        lines=['# '+text(p['title']).replace('\n',' '),'',NOTICE,'',
               '联系编号：'+record['relation_id'],f"版本：{record['revision']} · 修订编号：{record['revision_id']}",
               '保存时间（UTC）：'+text(p['created_at']),'状态：'+('已归档' if p['status']=='archived' else '使用中'),
               '类型：'+KINDS[p['relation_type']],'判断依据：'+BASES[p['basis']],'','## 用户的联系说明','',text(p['description'] or '未填写'),'']
        if p['relation_type']=='prerequisite':lines.extend(['方向：左侧 → 右侧；这是用户确认的前置判断。',''])
        if 'focus' in p:
            from luojia.relation_focus import FOCUS_KINDS
            lines.extend(['## 概念与知识点端点','', '端点按资料区分；同名不代表同一概念，也未自动做同义归并。',''])
            for label,side,f in zip(['左侧','右侧'],p['sides'],p['focus']):
                lines.extend([label+' · '+FOCUS_KINDS[f['kind']]+'：'+text(f['text']),f"资料 #{side['document']['id']} · Unicode codepoint [{f['span']['start_offset']}, {f['span']['end_offset']})",'定位Hash：'+f['span']['quote_hash'],''])
        for label,side in zip(['左侧','右侧'],p['sides']):
            d,b,s=side['document'],side['block'],side['span']
            lines.extend(['## '+label+'原文证据','',text(d['filename']),f"文档编号：{d['id']} · 归属编号：{d['course_id']}",
                          '文件SHA256：'+d['file_hash'],'位置：'+text(b['locator'] or b['section'] or '文本'),
                          '来源块：'+b['source_block_id'],'解析版本：'+text(b['parser_version']),
                          f"摘录范围：Unicode codepoint [{s['start_offset']}, {s['end_offset']})",'摘录SHA256：'+s['quote_hash'],'',code(side['quote']),''])
        if p.get('candidate_origin',{}).get('kind')=='ai_pair_analysis':
            o=p['candidate_origin'];c=o['candidate'];label='实际云端分析' if o['origin']=='real_provider' else 'HTTP模拟分析'
            lines.extend(['## 双资料AI原始判断','',label+' · '+text(o['provider']+' / '+o['model']),text(c['title']),text(c['description']),
                          '分析编号：'+o['run_id'],'候选编号：'+str(o['index']+1),'授权时间（UTC）：'+o['approved_at'],
                          '模型候选需用户审核；判断不是原文事实。',''])
        elif 'candidate_origin' in p:
            lines.extend(['## 历史AI内容线索与审核','', '两份单文档建议提供线索，跨资料联系由用户确认。',''])
            for clue in p['candidate_origin']['clues']:
                origin='实际模型生成' if clue['provenance']=='real_ai_suggestion' else '模拟生成'
                lines.extend(['### '+origin,'', '模型：'+text(clue['provider']+' / '+clue['model']),
                              '生成时间（UTC）：'+text(clue['generated_at']),'原始建议：'+text(clue['original_payload']['text']),
                              '审核后内容：'+text(clue['text']),'推荐理由：'+text(clue['reason']),
                              '审核人：'+text(clue['review']['actor']),'审核时间（UTC）：'+text(clue['review']['created_at']),
                              '任务：'+clue['task_id'],'建议：'+clue['suggestion_id'],'审核事件：'+clue['review']['event_id'],''])
        return '\n'.join(lines).encode('utf8')

    def bundle(self,selection,*,require_latest=True):
        if not isinstance(selection,list) or not 1<=len(selection)<=25:raise ValueError('每次导出1至25条联系。')
        for item in selection:
            if type(item) is not dict or set(item)!={'relation_id','revision_id'} or any(not isinstance(v,str) or re.fullmatch(r'[a-f0-9]{32}',v) is None for v in item.values()):raise ValueError('导出版本选择无效。')
        if len({s['relation_id'] for s in selection})!=len(selection):raise ValueError('不能重复选择同一联系。')
        if self.db.conn.in_transaction:raise ValueError('请等待当前数据库操作完成。')
        records=[];conn=self.db.conn
        conn.execute('BEGIN')
        try:
            for item in selection:
                record=self.relations.get(item['relation_id'],item['revision_id'])
                if require_latest and self.relations.get(item['relation_id'])['revision_id']!=item['revision_id']:
                    raise ValueError('导出列表已有新版，请刷新后重新选择。')
                records.append(record)
        finally:conn.rollback()  # Read-only snapshot; never commits another operation.
        stamp=now();files={};entries=[];size=0
        for record in records:
            base=record['relation_id']+'_'+record['revision_id']
            envelope=dict(kind='luogui_knowledge_relation',format_version=1,exported_at=stamp,notice=NOTICE,record=record,record_sha256=digest(canonical(record)))
            data=json.dumps(envelope,ensure_ascii=False,indent=2,allow_nan=False).encode('utf8')
            pair={base+'.md':self.markdown(record),base+'.json':data}
            size+=sum(len(v) for v in pair.values())
            if size>MAX_BYTES:raise ValueError('导出内容超过20MiB，请减少所选联系。')
            files.update(pair)
            entries.append(dict(relation_id=record['relation_id'],revision_id=record['revision_id'],revision=record['revision'],
                                files={k:hashlib.sha256(v).hexdigest() for k,v in pair.items()}))
        manifest=dict(kind='luogui_relation_export',format_version=1,exported_at=stamp,count=len(entries),notice=NOTICE,entries=entries)
        files['manifest.json']=json.dumps(manifest,ensure_ascii=False,indent=2).encode('utf8')
        lines=['# 洛龟知识联系导出','',NOTICE,'','Markdown用于阅读；JSON保留完整证据及校验信息。此包不含原始文件，不提供自动导入或执行功能。','']
        for record in records:
            base=record['relation_id']+'_'+record['revision_id']
            lines.append('- '+text(record['payload']['title']).replace('\n',' ')+' · v'+str(record['revision'])+' · [阅读]('+base+'.md) · [完整快照]('+base+'.json)')
        files['README.md']='\n'.join(lines).encode('utf8')
        if sum(len(v) for v in files.values())>MAX_BYTES:raise ValueError('导出内容超过20MiB，请减少所选联系。')
        output=BytesIO()
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
            for name,body in files.items():z.writestr(name,body)
        return dict(data=output.getvalue(),count=len(entries),uncompressed_bytes=sum(len(v) for v in files.values()),
                    exported_at=stamp,selection=selection)
