"""Metadata-only selection across pages; filters define a new selection scope."""
def matching_ids(repo, filters):
    result=[];offset=0
    while True:
        rows,total=repo.list_documents(**filters,limit=500,offset=offset)
        result.extend(r['id'] for r in rows)
        offset+=len(rows)
        if not rows or offset>=total:return list(dict.fromkeys(result))


def set_page(state, ids, selected):
    values=set(state.get('pkm_select_saved_ids',[]))
    values.update(ids) if selected else values.difference_update(ids)
    state['pkm_select_saved_ids']=sorted(values)
    for identifier in ids:state['pkm_choose_'+str(identifier)]=selected


def sync_page(state, ids):
    values=set(state.get('pkm_select_saved_ids',[]))
    for identifier in ids:
        if state.get('pkm_choose_'+str(identifier),False):values.add(identifier)
        else:values.discard(identifier)
    state['pkm_select_saved_ids']=sorted(values)
