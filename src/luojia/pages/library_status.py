"""Explicit read-only diagnostic UI; never initializes optional schemas."""
import sqlite3
import streamlit as st
from luojia.db import get_db
from luojia.library_health import LibraryHealth
from luojia.repositories import DOCUMENT_STATUS_LABELS
from luojia.ui.components import back_button, breadcrumb, page_header
from luojia.workspace_navigation import show_original, show_suggestions


def render(db=None, *, chrome=True):
    db = db if db is not None else get_db()
    if chrome:
        # 独立页面形态：面包屑 + 返回。嵌在设置页 tab 里时由外层提供导航。
        breadcrumb('设置','资料诊断')
        # 本页只读，没有未保存修改，返回不需要二次确认。
        if back_button('← 返回设置','settings',key='status_back'):return
        page_header('资料状态与检查', '区分处理记录与当前可用性；检查不会重建索引或修改资料。')
    else:
        st.caption('区分处理记录与当前可用性；检查不会重建索引或修改资料。')
    try:
        health = LibraryHealth(db)
        summary = health.summary()
        st.markdown('#### 普通索引处理记录')
        for key, count in summary['ordinary'].items():
            st.caption(DOCUMENT_STATUS_LABELS.get(key, key) + '：' + str(count))
        if not summary['ordinary']:
            st.info('还没有资料，请在「资料库」点击导入资料。')
            return
        if summary['extension'] == 'absent':
            st.info('当前数据库没有新版索引扩展。不会自动升级数据库。')
        elif summary['extension'] == 'incomplete' or summary['error']:
            st.warning('新版索引记录结构不完整或无法读取；请保留现场检查。')
        else:
            st.caption(f"新版活动索引记录：{summary['registered_versions']} 份（尚未实时核验）")
        docs = {r['id']: r['filename'] for r in db.query('SELECT id,filename FROM documents ORDER BY filename,id')}
        if st.session_state.get('health_doc') not in docs:
            st.session_state.health_doc = next(iter(docs))
        identifier = st.selectbox('检查资料', list(docs), format_func=docs.get, key='health_doc')
        record = health.document(identifier)
        st.caption('普通索引：' + DOCUMENT_STATUS_LABELS.get(record['status'], record['status']))
        labels = {'recorded':'数据库记录一致，尚未实时核验', 'inconsistent':'记录与当前文档不一致，需要检查',
            'absent':'未启用扩展', 'incomplete':'扩展结构不完整', 'unreadable':'记录读取失败', 'not_registered':'没有活动版本记录'}
        st.write('新版索引：' + labels[record['version_state']])
        if record['version']:
            st.caption('Build：' + str(record['version']['build_id']))
        st.caption('默认只读取状态记录。点击完整检查才读取显式连接的索引；已有记录不证明原文件、向量模型或来源当前仍然有效。')
        if st.button('完整只读检查',key='health_inspect'):
            with st.spinner('检查原文件、来源及已连接的索引…'):diagnosis=health.inspect(identifier)
            st.write('原文件：'+diagnosis['original']['state']+' · 普通片段 '+str(diagnosis['chunks'])+' 条')
            st.write('来源快照：'+diagnosis['sources']+' · 向量：'+diagnosis['vectors'])
            st.write('向量模型记录：'+diagnosis['embedding'])
            st.write('AI任务记录：'+str(diagnosis['tasks'])+' · 建议有效性：'+str(diagnosis['suggestions']))
            st.caption('只读检查结果仅代表本次检查，没有修改状态或修复数据。未连接的索引不会自动打开。')
        if st.button('核对原始文件 Hash', key='health_verify'):
            from luojia.duplicate_files import DuplicateAudit
            audit = DuplicateAudit(db)
            rows = audit.documents([identifier])
            if not rows:
                st.warning('文档已不存在，请刷新。')
            else:
                with st.spinner('重新读取原始文件字节…'):
                    checked = audit.verify(rows[0])
                if checked['state'] != 'verified': st.warning(checked['reason'])
                elif checked['changed_since_import']: st.warning('原文件已变化，旧索引和建议需要重新验证。')
                else: st.success('本次原文件 Hash 与导入记录一致；这不代表向量索引已验证。')
        left, right = st.columns(2)
        if left.button('查看这份资料原文'):
            show_original(st.session_state, identifier); st.rerun()
        if right.button('查看这份资料建议'):
            show_suggestions(st.session_state, identifier); st.rerun()
    except (sqlite3.Error, ValueError, OSError):
        st.error('状态暂时无法读取，请保留现场后重试。未执行修复或重建。')
