"""Bounded local UI drafts. Drafts never grant spending or execute changes."""
import json
from luojia.ai_task_store import canonical
from luojia.batch_filing import seal,check_seal
from luojia.sources import text_hash


class FilingDrafts:
    PREFIX='batch.filing.draft.'

    def __init__(self,service):self.service=service;self.db=service.db

    def _scope(self,gid,phase,categories):
        if phase not in ('catalog','review'):raise ValueError('未知草稿类型。')
        group=self.service.get(gid)
        basis=text_hash(canonical([group['snapshot_hash'],phase,categories]))
        folder_ids={f['id'] for f in group['snapshot']['folders']}
        document_ids={d['id'] for d in group['snapshot']['documents']}
        keys={c['key'] for c in categories};rules={}
        prefix=('bf_catalog_' if phase=='catalog' else 'bf_review_')+gid
        for key in keys:
            rules[prefix+'_mode_'+key]=lambda v:type(v) is str and v in ('新建文件夹','使用已有文件夹','合并到其他分类')
            rules[prefix+'_name_'+key]=lambda v:type(v) is str and len(v)<=100
            rules[prefix+'_parent_'+key]=lambda v:v is None or type(v) is int and v in folder_ids
            rules[prefix+'_existing_'+key]=lambda v:type(v) is int and v in folder_ids
            rules[prefix+'_merge_'+key]=lambda v:type(v) is str and v in keys
            if phase=='review':
                member='bf_members_'+gid+'_'+key
                for field in (member,member+'_context'):
                    rules[field]=lambda v:type(v) is list and len(v)<=200 and all(type(i) is int and i in document_ids for i in v) and len(set(v))==len(v)
        if phase=='review':
            def overrides(v):
                return type(v) is dict and len(v)<=200 and all(type(i) is str and i.isascii() and i.isdigit() and int(i) in document_ids and (k is None or type(k) is str and k in keys) for i,k in v.items())
            rules['bf_file_overrides']=overrides
            rules['bf_adjust_document']=lambda v:type(v) is int and v in document_ids
            for identifier in document_ids:
                rules['bf_adjust_target_'+str(identifier)]=lambda v:v is None or type(v) is str and v in keys
        return basis,rules

    def load(self,gid,phase,categories):
        basis,rules=self._scope(gid,phase,categories)
        raw=self.db.get_setting(self.PREFIX+phase+'.'+gid,None)
        if not isinstance(raw,str) or len(raw.encode('utf-8'))>131072:return basis,{}
        try:
            value=json.loads(raw);check_seal(value)
            if value.get('version')!=1 or value.get('basis')!=basis or type(value.get('controls')) is not dict:return basis,{}
            controls=value['controls']
            if any(k not in rules or not rules[k](v) for k,v in controls.items()):return basis,{}
            return basis,controls
        except (ValueError,TypeError,KeyError):return basis,{}

    def save(self,gid,phase,categories,state):
        basis,rules=self._scope(gid,phase,categories)
        controls={k:v for k,v in state.items() if k in rules and rules[k](v)}
        value=seal(dict(version=1,basis=basis,controls=controls));raw=canonical(value)
        if len(raw.encode('utf-8'))>131072:raise ValueError('草稿过大，请减少选择。')
        key=self.PREFIX+phase+'.'+gid
        if self.db.get_setting(key,None)!=raw:self.db.set_setting(key,raw)
        return basis
