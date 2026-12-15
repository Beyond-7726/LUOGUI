"""空间目录功能的共享审批卡片。

放在 ``ui/`` 而不是某个 page 里，是因为资料库和设置页都要给这个入口，
但**只应该有一份说明文案**：数据库结构变更的解释一旦写两遍，迟早会不一致。
"""
import streamlit as st


def approval_card(db, *, prefix='') -> bool:
    """渲染审批卡片；返回是否已启用（供调用方决定后续流程）。"""
    from luojia.space_folders import SpaceFolders
    service = SpaceFolders(db)
    if service.available():
        return True
    state = service.status()
    st.warning('空间目录功能尚未启用，新建文件夹目前不可用。')
    with st.container(border=True):
        st.markdown('**启用后能做什么**')
        st.caption('每个资料空间拥有自己的文件夹树。不同空间可以有同名文件夹（例如两个空间都有「第1章」），互不冲突；一份资料仍然只属于一个空间。')
        st.markdown('**会改动什么**')
        st.caption('给文件夹表增加一列「所属空间」，并重建一条唯一索引。不改动任何文件夹名称、资料归属和文件内容，不重建索引，不清空向量库。')
        st.markdown('**历史数据怎么处理**')
        st.caption(
            f"现有 {state['folders']} 个文件夹、{state['memberships']} 条资料归属保持原样。"
            f"原有 {state['shared_folders'] or 0} 个文件夹的「所属空间」留空，视为共享目录，需要时可单独确认归属。"
        )
        st.markdown('**备份**')
        st.caption('启用前先整库备份到数据目录的 backups 子目录；中途失败会回滚，原数据与备份都保留。')
        consent = st.checkbox('我已了解上述变更，确认启用空间目录功能', key=prefix + 'space_folder_consent')
        c1, c2 = st.columns(2)
        if c1.button('启用空间目录功能', key=prefix + 'space_folder_install',
                     type='primary', disabled=not consent, use_container_width=True):
            try:
                path = service.install(confirmed=True)
            except Exception as exc:  # noqa: BLE001 - 失败原因必须原样透出，不能只说"失败"
                st.error('启用未完成，原有数据没有改动。' + str(exc))
                st.caption('如果反复失败，可以先到「设置 · 资料诊断」查看数据库状态，或用 backups 里的备份恢复。')
            else:
                # 这里**不能**回写 checkbox 的 session_state：本轮该控件已经实例化过，
                # Streamlit 会直接抛 StreamlitAPIException（2026-12-09 桌面验收第 7 步实测到，
                # 表现是「点了启用什么都没发生，页面下面一屏红字」）。
                # 启用成功后 approval_card 在下一轮运行的第一行就返回 True，控件不会再被渲染，
                # 那份勾选状态留着也无害。
                st.session_state['pkm_flash'] = '空间目录功能已启用，现在可以创建文件夹。' + (f'备份：{path}' if path else '')
                st.rerun()
        if c2.button('暂不启用', key=prefix + 'space_folder_cancel', use_container_width=True):
            st.session_state['space_folder_approval_open'] = False
            # 取消提示走 pkm_notice 通道：直接 st.info 会被紧随其后的 rerun 冲掉。
            st.session_state['pkm_notice'] = '已取消，数据结构没有改变。'
            st.rerun()
    return service.available()
