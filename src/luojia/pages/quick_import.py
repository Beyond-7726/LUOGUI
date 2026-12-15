"""Local import first, then explicit navigation to consent-based organization."""
import streamlit as st
from luojia.local_import import LocalImport
from luojia.config import UPLOAD_EXTENSIONS
from luojia.workspace_navigation import show_ai_organization


def render(db):
    service=LocalImport(db)
    st.subheader('导入资料')
    st.caption('不用先建知识库。先保存在收件箱，再选择是否交给AI整理。')
    round_no=st.session_state.get('quick_import_round',0)
    files=st.file_uploader('选择文件（每次最多50份）',type=[s.lstrip('.') for s in UPLOAD_EXTENSIONS],accept_multiple_files=True,max_upload_size=50,key='quick_import_files_'+str(round_no),help='单份不超过50MB，每次合计不超过200MB。')
    if st.button('保存这些资料',disabled=not files,key='quick_import_save'):
        try:
            result=service.import_files([(f.name,f.getvalue()) for f in files])
            if result['document_ids']:
                from luojia.local_text import LocalText
                try:LocalText(db).start(result['document_ids'])
                except Exception:st.session_state.quick_import_reading_notice=True
            st.session_state.quick_import_round=round_no+1;st.rerun()
        except ValueError as exc:st.error(str(exc))
    receipt=service.latest()
    if receipt:
        st.info('上次导入：新保存 '+str(receipt['added'])+' 份，已有 '+str(receipt['reused'])+' 份。')
        if receipt['errors']:
            with st.expander('未能导入的文件（'+str(len(receipt['errors']))+'份）'):
                for error in receipt['errors']:st.text(str(error['filename'])+'：'+error['reason'])
        ids=service.available_ids(receipt)
        if ids:
            if st.button('整批规划文件夹',key='quick_import_batch_filing',disabled=len(ids)<2):
                st.session_state.batch_filing_handoff=list(ids);st.session_state.page='batch_filing';st.rerun()
            if st.session_state.pop('quick_import_reading_notice',False):st.info('文件已保存。正文暂未准备，可打开资料后继续。')
            if st.button('打开这批资料',key='quick_import_read'):
                from luojia.workspace_navigation import show_reading
                show_reading(st.session_state,document_ids=ids);st.rerun()
            st.caption('已保存不代表已完成整理；下一步会先确认发送范围和费用。')
            if st.button('用AI整理这批资料',key='quick_import_organize'):
                show_ai_organization(st.session_state,ids);st.rerun()
