"""Explicit pilot authorization and budget host. No page-open model requests."""
import json
import streamlit as st


def render(pilot):
    fixture=pilot.workflow.transport is not None
    with st.container(key='s6_pilot_host'):
        st.markdown('### S6 受控分析授权与预算')
        if fixture:st.warning('HTTP fixture 验收 · 非真实模型输出 · 不读取真实密钥。')
        else:st.warning('真实云端 Provider：仅处理本页列出的合成资料。不会改动你的原始知识库。')
        st.caption('Provider '+pilot.spec['provider']+' · Model '+pilot.spec['model']+' · '+pilot.spec['endpoint'])
        st.write('固定上限：4份合成资料，每份1次；每次输入≤12,000字符、输出≤4,096 Token；合计≤1元，无自动重试。')
        st.caption('费用按价格快照保守估算，不是账户账单。关闭页面或取消已派发请求，不保证免计费。')
        state=pilot.state()
        with st.expander('处理范围、外发预览与价格快照'):
            st.json(pilot.spec['price'])
            for doc in pilot.spec['documents']:
                st.caption(doc['filename']+' · SHA-256 '+doc['file_hash'])
            if not state:
                try:
                    preview=pilot.preview();st.write('最大费用预留：'+preview['total_reservation_cny']+'元；计划 '+preview['plan_set_hash'])
                    for doc,plan in zip(pilot.spec['documents'],preview['plans']):
                        with st.expander(doc['filename']+' 精确消息'):
                            st.json(plan['outbound_preview']);st.caption('完整输入字符 '+str(plan['manifest']['documents'][0].get('message_chars','未通过')))
                except ValueError as exc:st.error(str(exc))
            else:st.caption('已确认计划 '+state['plan_set_hash']+' · '+state['approved_by']+' · '+state['approved_at'])
        if state is None or state['state']=='preparing':
            actor=st.text_input('授权人',key='s6_pilot_actor')
            confirmed=st.checkbox('我确认以上资料、组织上下文、用途、模型和新预算，允许云端分析；不复用旧实验额度。',key='s6_pilot_consent')
            if st.button('确认范围并建立本次授权',disabled=not confirmed or not actor.strip()):
                try:pilot.authorize(actor,confirmed);st.rerun()
                except ValueError as exc:st.error(str(exc))
        state=pilot.state()
        if state:
            st.info('批次状态：'+state['state']+'。先完成整批分析，再审核组织变更，避免目录/标签改变使后续任务过期。')
            cols=st.columns(3)
            if cols[0].button('执行本次受控分析',disabled=state['state']!='authorized' or not pilot.execution_enabled):
                try:pilot.start();st.success('任务已启动，点击刷新查看进度。')
                except ValueError as exc:st.error(str(exc))
            if cols[1].button('刷新分析与预算状态'):st.rerun()
            if cols[2].button('撤销本批次授权'):
                pilot.revoke();st.success('已撤销；新请求不会派发，在途请求保留计费不确定性。')
            audit=pilot.audit()
            st.caption('正式派发记录 '+str(audit['dispatch_records'])+' / 4 · 已知用量费用估算 '+audit['estimated_known_cost_cny']+'元 · 未结预留 '+audit['unsettled_reservation_cny']+'元')
            st.dataframe(audit['calls'],use_container_width=True)
            if state.get('results'):
                complete=sum(r['state']=='completed' for r in state['results'])
                if state['state']=='finished' and complete<4:st.warning(f'本批次完成 {complete}/4 份；其余未通过验证或未执行，不作为有效AI建议，不自动重试。费用以台账为准。')
                st.json(state['results'])
            if pilot.last_error:st.error(pilot.last_error)
        if not pilot.execution_enabled:st.caption('当前宿主仅供审核，真实执行开关关闭。')
        st.caption('人工体验已由负责人安排稍后进行。当前不显示虚构接受率或节省时间。')
        if state and state['state']=='finished':
            with st.expander('稍后实际体验与反馈'):
                st.caption('仅记录生成后的审阅体验；不冒充人工/普通对话AI对照实验，也不计算虚构的节省时间。')
                data=pilot.db.get_setting('s6.experience.v1',None)
                if not data:
                    participant=st.text_input('体验者代号',key='s6_participant')
                    human=st.checkbox('我是实际体验者，愿意记录本次审阅过程。',key='s6_human')
                    if st.button('开始实际体验',disabled=not human or not participant.strip()):
                        try:
                            pilot.start_experience(participant,human);st.session_state.aic_actor=participant;st.rerun()
                        except ValueError as exc:st.error(str(exc))
                else:
                    data=json.loads(data)
                    if data['finished_at']:st.json(data)
                    else:
                        st.info('体验进行中；请使用相同体验者代号提交审核，再在这里记录反馈。')
                        rating=st.select_slider('便利性评分',[1,2,3,4,5],value=3)
                        note=st.text_area('体验意见')
                        if st.button('结束并保存实际反馈'):
                            pilot.finish_experience(rating,note);st.rerun()
