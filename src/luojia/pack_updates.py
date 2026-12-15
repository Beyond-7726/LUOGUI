"""Review newer saved assets; reuse explicit, immutable pack preview/save."""
from copy import deepcopy
import sqlite3

from luojia.knowledge_relations import KINDS, BASES
from luojia.research_packs import ResearchPacks
from luojia.saved_searches import canonical


class PackUpdates:
    def __init__(self, db):
        self.db = db
        self.packs = ResearchPacks(db)

    @staticmethod
    def _readable(asset):
        p = asset['record']['payload']
        fields = {'标题': p['title']}
        if asset['ref']['kind'] == 'note':
            s = p['snapshot'] or dict(question='',answer='',citations=[])
            fields.update({'笔记正文':p.get('body',s['answer']),'保存状态':'回收站' if p.get('deleted') else '使用中'})
            fields.update({'个人备注': p['note'], '原始问题': s['question'],
                           'AI回答': s['answer'], '引用依据': '\n\n'.join(
                               str(c.get('filename', '资料')) + ' · ' + str(c.get('locator') or '')
                               + '\n' + c['excerpt'] for c in s['citations'])})
        else:
            fields.update({'联系说明': p['description'], '联系类型': KINDS.get(p['relation_type'], p['relation_type']),
                           '判断依据': BASES.get(p['basis'], p['basis']),
                           '原文依据': '\n\n'.join(s['document']['filename'] + '\n' + s['quote'] for s in p['sides']),
                           '涉及内容': '、'.join(f['text'] for f in p.get('focus', [])),
                           '保存状态': '已归档' if p['status'] == 'archived' else '使用中'})
        return fields

    def review(self, identifier, *, expected_revision_id):
        record = self.packs.get(identifier)
        if record['revision_id'] != expected_revision_id:
            raise ValueError('资料包已有新版本，请重新打开后检查。')
        items = []
        for index, old in enumerate(record['payload']['assets']):
            ref = old['ref']
            item = dict(index=index, title=old['record']['payload']['title'],
                        old_revision=old['record']['revision'], status='unavailable',
                        new_ref=None, changes=[])
            try:
                table, column = ('research_note_versions', 'note_id') if ref['kind'] == 'note' else ('knowledge_relation_versions', 'relation_id')
                row = self.db.query_one(f'SELECT revision_id FROM {table} WHERE {column}=? ORDER BY revision DESC LIMIT 1', (ref['id'],))
                if row is None:
                    items.append(item)
                    continue
                new_ref = {**ref, 'revision_id': row[0]}
                new = self.packs._asset(new_ref, self.packs._source(new_ref))
                self.packs._validate_asset(new)
                if new_ref == ref:
                    if new['record_hash'] != old['record_hash']:
                        raise ValueError('同一版本的内容已变化。')
                    item['status'] = 'unchanged'
                elif new['record']['revision'] > old['record']['revision']:
                    before, after = self._readable(old), self._readable(new)
                    changes = [dict(field=k, before=before[k], after=after[k]) for k in before if before[k] != after[k]]
                    if not changes:
                        changes = [dict(field='附带信息', before='资料包中保存的版本', after='原成果的新版记录，请核对完整成果。')]
                    item.update(status='update', new_ref=new_ref, new_revision=new['record']['revision'],
                                new_title=new['record']['payload']['title'], changes=changes)
            except (ValueError, sqlite3.Error, KeyError, TypeError):
                # Unreadable is not "up to date". The independent saved snapshot remains usable.
                pass
            items.append(item)
        return dict(pack_id=identifier, revision_id=record['revision_id'], items=items)

    def preview(self, identifier, *, expected_revision_id, selected):
        if type(selected) is not dict or not 1 <= len(selected) <= 25 or any(type(i) is not int or i < 0 for i in selected):
            raise ValueError('请选择需要更新的内容。')
        review = self.review(identifier, expected_revision_id=expected_revision_id)
        old = self.packs.get(identifier)
        if old['payload']['status'] != 'active':
            raise ValueError('请先恢复资料包，再更新其中的内容。')
        options = {i['index']: i for i in review['items']}
        refs = [deepcopy(a['ref']) for a in old['payload']['assets']]
        for index, revision_id in selected.items():
            item = options.get(index)
            if item is None or item['status'] != 'update' or item['new_ref']['revision_id'] != revision_id:
                raise ValueError('所选内容已有变化，请重新检查并核对新版。')
            refs[index] = item['new_ref']
        if len({canonical(ref) for ref in refs}) != len(refs):
            raise ValueError('资料包中已包含这个新版，请在“修改资料包”中合并重复的内容。')
        p = old['payload']
        return self.packs.preview(refs, title=p['title'], question=p['question'], conclusion=p['conclusion'],
                                  pack_id=identifier, expected_revision_id=expected_revision_id)
