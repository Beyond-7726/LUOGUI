"""Exports require an explicit generation step; changing selection hides stale downloads."""
import streamlit as st
from luojia.relation_exports import RelationExports,NOTICE
from luojia.saved_searches import canonical,digest


def batch(repo,rows):
    st.caption(NOTICE)
    labels={r['relation_id']:r['payload']['title']+' · v'+str(r['revision']) for r in rows}
    key=digest(canonical([(r['relation_id'],r['revision_id']) for r in rows]))[:16]
    selected=st.multiselect('本页要导出的联系（最多25条）',list(labels),format_func=labels.get,key='export_scope_'+key,placeholder='请选择，可多选')
    selection=[dict(relation_id=r['relation_id'],revision_id=r['revision_id']) for r in rows if r['relation_id'] in selected]
    _prepare(repo,selection,'batch',True)


def single(repo,record):
    with st.popover('导出此条',icon=':material/download:'):
        st.caption(NOTICE)
        latest=repo.get(record['relation_id'])
        version=st.number_input('导出版本号',min_value=1,max_value=latest['revision'],value=record['revision'],step=1,
                                key='export_version_'+record['relation_id']+'_'+record['revision_id'])
        row=repo.db.query_one('SELECT revision_id FROM knowledge_relation_versions WHERE relation_id=? AND revision=?',(record['relation_id'],version))
        if row is None:st.error('此版本不存在，请重新选择。');return
        target=repo.get(record['relation_id'],row[0])
        st.write('将导出 v'+str(target['revision'])+'：'+target['payload']['title'])
        _prepare(repo,[dict(relation_id=target['relation_id'],revision_id=target['revision_id'])],'single',False)


def _prepare(repo,selection,namespace,latest):
    identity=digest(canonical(selection));state_key='relation_export_'+namespace
    if st.button('生成本页联系导出包' if latest else '生成此版本导出包',key='export_prepare_'+namespace,disabled=not selection):
        st.session_state.pop(state_key,None)
        st.session_state[state_key]=dict(identity=identity,bundle=RelationExports(repo.db).bundle(selection,require_latest=latest))
    saved=st.session_state.get(state_key)
    if saved and saved['identity']==identity:
        data=saved['bundle']
        st.caption(f"已生成 {data['count']} 条 · 快照时间（UTC）：{data['exported_at']}。下载保留生成时版本；后续修改不改变此包。")
        st.download_button('下载本页联系ZIP' if latest else '下载此版本ZIP',data['data'],file_name='knowledge-links-'+namespace+'.zip',mime='application/zip',key='export_download_'+namespace)
