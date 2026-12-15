"""S3 presentation service. All writes delegate to the existing S1/S2/organization APIs."""
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
from uuid import uuid4

from luojia.ai_suggestions import SuggestionService, SuggestionError
from luojia.ai_task_store import canonical
from luojia.ingestion_ai import MockAIProvider, ProviderResponse
from luojia.sources import SourceSpan, create_source_span, reconstruct_segment

KINDS = {'overview':'文档概览','topic':'主题','keyword':'关键词','knowledge_point':'知识点',
         'structure':'文档结构','tag':'标签建议','folder':'文件夹建议'}
STATES = {'pending':'待审核','accepted':'已接受','modified_accepted':'已修改并接受','rejected':'已拒绝','expired':'已过期'}


class SuggestionWorkspace:
    def __init__(self, db):
        self.db, self.service = db, SuggestionService(db)

    def available(self):
        return self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='ai_org_suggestions'")==1

    def page(self, *, document_id=0, kind='', status='', after=0, limit=25):
        """Keyset scan, validate before status filtering. Bounded scan avoids an all-library parse."""
        if not 1<=limit<=100: raise SuggestionError('page_limit')
        clauses, args = ['rowid>?'],[after]
        if document_id: clauses.append('document_id=?'); args.append(document_id)
        if kind: clauses.append('kind=?'); args.append(kind)
        candidates=self.db.query('SELECT rowid AS cursor,suggestion_id FROM ai_org_suggestions WHERE '+
            ' AND '.join(clauses)+' ORDER BY rowid LIMIT 200',args)
        rows, cursor=[],after
        with self.service.display_snapshot():
            for item in candidates:
                cursor=item['cursor']; row=self.service.get(item['suggestion_id'])
                if status=='expired' and row['validity']!='expired': continue
                if status and status!='expired' and row['status']!=status: continue
                rows.append(row)
                if len(rows)>=limit: break
        more=self.db.scalar('SELECT COUNT(*) FROM ai_org_suggestions WHERE '+ ' AND '.join(clauses),args)>len(candidates) or (bool(candidates) and cursor<candidates[-1]['cursor'])
        return rows,cursor,more

    def evidence(self, identifier):
        row=self.service.get(identifier)
        if not row['evidence_valid']: return [],'来源或建议上下文已失效，不能作为当前有效依据。'
        request=self.service.tasks.request(row['task_id'])
        by_id={b.source_block_id:b for b in request.blocks}
        result=[]
        for raw in row['verified_spans']:
            span=SourceSpan(**raw)
            reconstructed=reconstruct_segment(request.blocks,[span],document_id=row['document_id'],document_hash=row['document_hash'])
            if not reconstructed.validation.valid: raise SuggestionError('source_invalid')
            block=by_id[span.source_block_id]
            result.append({'text':reconstructed.content,'locator':block.locator,'page_no':block.page_no,
                'section':block.section,'start':span.start_offset,'end':span.end_offset,'block_id':span.source_block_id})
        return result,''

    def describe(self, row, payload=None):
        payload=json.loads(row['payload']) if payload is None else payload
        if row['kind']=='tag':
            return ('已有标签：'+self.service.org._require('pkm_tags',payload['tag_id'])['name']) if 'tag_id' in payload else '新标签候选：'+payload['name']
        if row['kind']=='folder' and 'name' in payload:
            paths={f['id']:f['path'] for f in self.service.org.folder_tree()}
            return '新建分类：'+(paths[payload['parent_id']]+' / ' if payload['parent_id'] is not None else '')+payload['name']
        if row['kind']=='folder':
            paths={f['id']:f['path'] for f in self.service.org.folder_tree()}
            return '移动到：'+paths.get(payload['folder_id'],f"已删除目录 #{payload['folder_id']}")
        return payload['text']

    def history(self, identifier):
        return [dict(r) for r in self.db.query('SELECT * FROM ai_org_review_events WHERE suggestion_id=? ORDER BY created_at DESC LIMIT 50',(identifier,))]

    def expiry_reason(self,row):
        if row['evidence_valid']: return ''
        try: self.service._analysis(row['task_id'])
        except ValueError: return '原文件、文件Hash或任务来源快照已失效。'
        try:
            context=json.loads(row['context'])
            if row['status'] not in ('accepted','modified_accepted') and context['document']!=self.service.org.document_state(row['document_id']):
                return '资料标签或文件夹归属在建议生成后发生变化。'
            return '目标标签、文件夹或其父级目录已删除、重命名或变更。'
        except ValueError: return '关联组织对象已失效。'

    def can_regenerate(self):
        root=Path(__file__).resolve().parents[2]/'.tmp'
        return os.getenv('LUOJIA_MOCK_ORGANIZATION')=='1' and self.db.path.resolve().is_relative_to(root)

    def regenerate_mock(self, identifier, request_key):
        if not self.can_regenerate(): raise SuggestionError('隔离Mock生成器未启用。')
        row=self.service.get(identifier)
        task=self.service.tasks.task(row['task_id']); data=json.loads(task['request_json'])
        grant=self.service.tasks._grant(task['grant_id'])
        if grant['transport']!='mock': raise SuggestionError('only_mock_grants')
        new=self.service.tasks.enqueue(request_key=request_key,grant_id=task['grant_id'],document_id=row['document_id'],
            parser_version=data['parser_version'],prompt_version=data['prompt_version'],purpose=data['purpose'],context_hash=data['context_hash'])
        def response(request):
            return ProviderResponse(canonical({'segments':[{'id':f's{i}','spans':[asdict(create_source_span(b,0,len(b.text_snapshot)))]}
                for i,b in enumerate(request.blocks)],'annotations':{}}))
        provider=MockAIProvider(response,provider_id=grant['approval']['provider'],model_id=grant['approval']['model'])
        asyncio.run(self.service.tasks.execute_fixture(new,provider))
        payload=json.loads(row['payload'])
        if row['kind']=='tag' and 'name' in payload:
            from luojia.organization import _name
            tag=self.db.query_one('SELECT id FROM pkm_tags WHERE name_key=?',(_name(payload['name'])[1],))
            if tag: payload={'tag_id':tag[0]}
        return self.service.regenerate(identifier,new,[{'kind':row['kind'],'payload':payload,
            'reason':'确定性Mock再次模拟上一代候选，不代表真实AI重新分析。','evidence_ids':['s0']}])
