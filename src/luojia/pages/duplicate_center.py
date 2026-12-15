"""Read-only duplicate/version views. Explicit scans, refreshed displayed groups."""
import time
import streamlit as st
from luojia.db import get_db
from luojia.duplicate_files import DuplicateAudit
from luojia.ui.components import back_button,breadcrumb,page_header,human_size

VIEWS={'exact':'完全重复资料','versions':'疑似版本候选','same_name':'同名不同内容'}


def render(db=None):
    db=db if db is not None else get_db();audit=DuplicateAudit(db)
    # 二级页：进入路径是「资料库 → 更多操作 → 检查重复文件」，必须能原路返回。
    breadcrumb('资料库','资料查重')
    if back_button('← 返回资料库','kb',key='dupe_back'):return
    page_header('资料查重','识别重复与不同版本的原文件；只读，不删除、不合并、不移动、不重新索引。')
    st.markdown('<style>[class*="st-key-dupe_group_"] summary,[class*="st-key-dupe_group_"] summary *{'
        'background:var(--lj-surface)!important;color:var(--lj-ink)!important}</style>',unsafe_allow_html=True)
    st.info('完全重复依据原始文件字节SHA-256；疑似版本仅是名称规则候选，不代表已建立版本关系。')
    if st.button('开始扫描 / 重新验证',type='primary'):
        progress=st.progress(0,text='准备读取原始文件…')
        try:
            st.session_state.dupe_scan=audit.scan(progress=lambda i,n:progress.progress(i/max(n,1),text=f'已验证 {i}/{n} 份资料'))
            st.session_state.dupe_page=1
        except InterruptedError:st.warning('扫描未完成，不使用部分结果认定重复。')
        except Exception as exc:
            # 不把真实原因藏起来：用户需要知道是权限、文件被占用还是磁盘问题。
            st.error('扫描失败，旧结果仍为历史快照，请稍后重新扫描。')
            st.caption('真实原因：'+type(exc).__name__+'：'+str(exc))
    scan=st.session_state.get('dupe_scan')
    if scan is None:
        st.caption('点击扫描后逐份重新读取文件。不会仅凭大小和修改时间复用Hash。');return
    st.caption(f"扫描 {len(scan['records'])} 份 · 读取 {human_size(scan['bytes_read'])} · 耗时 {scan['elapsed_seconds']:.3f} 秒 · 扫描快照时间 {time.strftime('%H:%M:%S',time.localtime(scan['completed_at']))}")
    with st.expander('无法核实的资料（不等于不重复）'):
        for row in scan['groups']['unverified']:st.warning(row['filename']+'：'+row['reason'])
        if not scan['groups']['unverified']:st.caption('本次扫描没有无法核实的文件。')
    view=st.radio('识别视图',list(VIEWS),format_func=VIEWS.get,horizontal=True,key='dupe_view')
    if st.session_state.get('dupe_last_view')!=view:st.session_state.dupe_page=1;st.session_state.dupe_last_view=view
    groups=scan['groups'][view]
    if not groups:st.success('本次已核实资料中没有该类分组；不包含无法读取的文件。');return
    pages=max(1,(len(groups)+9)//10)
    st.session_state.dupe_page=min(max(1,st.session_state.get('dupe_page',1)),pages)
    page=st.number_input('分组页码',min_value=1,max_value=pages,step=1,key='dupe_page')
    st.caption(f'{len(groups)} 组 · 每页最多10组；显示时再次读取本页文件。')
    for index,group in enumerate(groups[(page-1)*10:page*10]):
        heading=VIEWS[view]+' · '+(str(len(group['documents']))+'份原始文件' if view=='exact' else group['key'])
        with st.container(key=f'dupe_group_{view}_{page}_{index}'),st.expander(heading,expanded=True):
            rows,readable=audit.reverify_group(group)
            fresh=DuplicateAudit.classify(rows)[view]
            valid=readable and any(g['key']==group['key'] and {r['id'] for r in g['documents']}=={r['id'] for r in group['documents']} for g in fresh)
            if valid:st.success('已确认完全重复（本次显示复验）' if view=='exact' else '仅为版本候选' if view=='versions' else '仅同名不同内容')
            else:st.warning('文件或分组条件已变化/无法读取；旧分组不可作为当前结论，请重新扫描。')
            st.write(group['reason'])
            for row in rows:
                st.markdown('**'+row['filename']+'**')
                st.caption(f"文档 #{row['id']} · {row['file_type']} · {human_size(row['actual_size'] if row['actual_size'] is not None else row['file_size'])} · {row['course_name']} · {row['folder_path']} · 导入 {row['created_at']}")
                if row['state']=='verified':
                    st.code('当前原文件 SHA-256：'+row['actual_hash'],language=None)
                    if row['changed_since_import']:st.warning('当前文件与入库Hash不一致；未修改数据库或索引。入库Hash：'+row['file_hash'])
                    if view=='versions':st.caption('识别标记：'+('、'.join(group.get('markers',{}).get(str(row['id']),[])) or '基础文件名，无明确版本标记'))
                else:st.warning(row['reason'])
                if st.button('查看原始资料详情',key=f"dupe_open_{view}_{group['key']}_{row['id']}"):
                    st.session_state.page='organization';st.session_state.pkm_view=row['id'];st.session_state.pkm_preview=row['id'];st.rerun()
