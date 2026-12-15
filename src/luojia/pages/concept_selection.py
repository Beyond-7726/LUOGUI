"""Optional selectable plain-text excerpt. Never interprets source HTML."""
import streamlit as st
from streamlit.components.v2 import component
_select=component('luogui_concept_selection',html='<div><div class="source" style="white-space:pre-wrap;max-height:220px;overflow:auto;border:1px solid #999;padding:12px"></div><button type="button">使用选中的文字</button><p class="notice"></p></div>',js='''export default function({data,parentElement,setTriggerValue}){
 const source=parentElement.querySelector('.source'),button=parentElement.querySelector('button'),notice=parentElement.querySelector('.notice');source.textContent=data.text;let chosen='';
 source.onmouseup=()=>{const s=window.getSelection();chosen=s&&source.contains(s.anchorNode)&&source.contains(s.focusNode)?s.toString():'';notice.textContent=chosen?'已选 '+chosen.length+' 字':''};
 button.onclick=()=>{if(chosen.trim()&&chosen.length<=200&&data.text.includes(chosen)){setTriggerValue('selected',chosen)}else{notice.textContent='请在以上原文中选中1至200字。'}};
}''')


def render(db,document_id,text,*,key):
    with st.expander('从这段原文发现知识联系'):
        st.caption('在下面的文字中拖动选择一个概念或短句，再点击“使用选中的文字”。本次预览显示前8000字。')
        selected=_select(data=dict(text=text[:8000]),key=key+'_select',on_selected_change=lambda:None).selected
        value=st.text_input('选取的概念（也可从原文复制）',value=selected or '',max_chars=200,key=key+'_text_'+str(hash(selected)))
        if st.button('在所属知识库发现相关知识',key=key+'_go',disabled=not value.strip()):
            if value not in text:st.warning('请选择这段原文中存在的文字。');return
            course=db.scalar('SELECT course_id FROM documents WHERE id=?',(document_id,))
            from luojia.pages.knowledge_discovery import open_discovery
            open_discovery(st.session_state,course,value);st.rerun()
