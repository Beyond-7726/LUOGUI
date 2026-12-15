"""Simple local usage dashboard, no cost controls or outbound requests."""
from datetime import datetime,timedelta,timezone
import streamlit as st
from luojia.ai_usage import UsageLedger

LABELS={'question_answer':'资料问答','organization':'资料整理（含分类与标签）','classification':'整批分类',
        'knowledge_relation':'知识联系','knowledge_discovery':'知识发现','study_tutor':'AI 导师','study_outline':'知识点整理','exam_generation':'AI 出卷','exam_grading':'主观题批改','research':'综合研究 / Agent','embedding':'文本向量处理'}


def render(db):
    ledger=UsageLedger(db);ledger.refresh()
    st.subheader('AI 使用统计')
    st.caption('仅保存操作元数据，不额外保存提示词或资料正文。不提供用量的调用标为不可用；字符处理量不是Token。')
    local=datetime.now().astimezone();today=local.replace(hour=0,minute=0,second=0,microsecond=0)
    windows=[('今日',today),('本周',today-timedelta(days=today.weekday())),('本月',today.replace(day=1)),('累计',None)]
    for col,(label,start) in zip(st.columns(4),windows):
        query="SELECT SUM(total_tokens) FROM ai_usage_calls WHERE usage_source='actual'"
        args=()
        if start:query+=' AND created_at>=?';args=(start.astimezone(timezone.utc).isoformat(),)
        col.metric(label+'已报告Token',db.scalar(query,args,0))
    st.caption('以上仅合计实际报告的已知总Token，不把不可用当作零；估算值单独展示。时间按本机时区。')
    functions=[None,*LABELS]
    kind=st.selectbox('按功能查看',functions,format_func=lambda k:LABELS.get(k,'全部功能'),key='usage_function')
    dates=st.date_input('时间范围',value=(today.date()-timedelta(days=30),today.date()),key='usage_dates')
    if not isinstance(dates,(tuple,list)) or len(dates)!=2:return
    start=datetime.combine(dates[0],datetime.min.time(),tzinfo=local.tzinfo).astimezone(timezone.utc).isoformat()
    end=datetime.combine(dates[1]+timedelta(days=1),datetime.min.time(),tzinfo=local.tzinfo).astimezone(timezone.utc).isoformat()
    args=[start,end];where='created_at>=? AND created_at<?'
    if kind:where+=' AND operation_type=?';args.append(kind)
    summary=[dict(r) for r in db.query('''SELECT usage_source,COUNT(*) AS calls,SUM(input_tokens) AS input_tokens,
        SUM(output_tokens) AS output_tokens,SUM(total_tokens) AS total_tokens,
        SUM(CASE WHEN total_tokens IS NULL THEN 1 ELSE 0 END) AS unknown_total
        FROM ai_usage_calls WHERE '''+where+' GROUP BY usage_source',args)]
    st.write('用量口径');st.dataframe(display_rows(summary),hide_index=True,width='stretch')
    for title,field in [('按模型','model'),('按功能','operation_type')]:
        values=[dict(r) for r in db.query('SELECT '+field+''',usage_source,COUNT(*) AS calls,SUM(input_tokens) AS input_tokens,
            SUM(output_tokens) AS output_tokens,SUM(total_tokens) AS total_tokens
            FROM ai_usage_calls WHERE '''+where+' GROUP BY '+field+',usage_source',args)]
        if field=='operation_type':
            for r in values:r[field]=LABELS.get(r[field],r[field])
        with st.expander(title):st.dataframe(display_rows(values),hide_index=True,width='stretch')
    st.markdown('#### 历史操作（最近200笔）')
    rows=ledger.rows(start=start,end=end,operation_type=kind,limit=200)
    for r in rows:r['operation_type']=LABELS.get(r['operation_type'],r['operation_type'])
    st.dataframe(display_rows([{k:v for k,v in r.items() if k not in ('usage_id','operation_id','task_id','updated_at','processed_chars')} for r in rows]),hide_index=True,width='stretch')


def display_rows(rows):
    names={'operation_type':'功能','provider':'供应商','model':'模型','input_tokens':'输入Token','output_tokens':'输出Token','total_tokens':'总Token','usage_source':'统计口径','status':'状态','duration_ms':'耗时(毫秒)','created_at':'调用时间(UTC)','processed_items':'处理条数','processed_chars':'处理字符数','calls':'调用次数','unknown_total':'总Token未报告次数'}
    values={'actual':'实际报告','estimated':'估算','unavailable':'不可用','succeeded':'成功','failed':'失败','interrupted':'已中断/结果未知','partial':'部分完成','unknown':'未知','cancelled':'已取消','running':'执行中'}
    return [{names.get(k,k):values.get(v,v) if k in ('usage_source','status') else v for k,v in row.items()} for row in rows]
