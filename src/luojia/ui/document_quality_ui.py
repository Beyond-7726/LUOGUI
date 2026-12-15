"""Read-only presentation of the existing KM quality report."""
from __future__ import annotations

import streamlit as st

from luojia.domains.km.service import KMError, KMService
from luojia.quality import ISSUE_LABELS


_FLAGS = {
    'fragment': '文字过于零碎', 'garbled': '可能存在乱码',
    'short': '文字较少', 'extract_failed': '文字提取失败',
    'no_text_layer': '未提取到文字（可能是扫描页或空白页）',
    'ocr_failed': '图片识别失败', 'ocr_dropped': '识别出的文字过短',
}

#: 这几条建议由下方的「索引时的图片识别」用真实页数重说一遍，重复渲染只会
#: 让同一件事在屏幕上出现两次（截图里就是 5 行 caption 说 2 件事）。
_OCR_ISSUES = ('ocr_pages', 'ocr_failed', 'ocr_unavailable')
_OCR_ADVICE = {ISSUE_LABELS[code][2] for code in _OCR_ISSUES if code in ISSUE_LABELS}


def render(db, document_id: int, *, course_ids: list[int]) -> None:
    """Only read metadata/chunks; never parse, OCR, index or contact a model."""
    try:
        report = KMService(db).document_quality(
            course_ids=course_ids, document_id=document_id,
        )
    except KMError as exc:
        st.warning(str(exc))
        return

    st.markdown('#### 资料质量体检')
    st.caption('根据已保存的解析和索引记录检查，不会重新解析、重新识别或发送资料到云端。')
    document = report['document']
    if not report['quality_checked']:
        st.info('这份资料尚未完成质量检查。已保存不代表已建立问答索引，暂不显示质量分数或空页结论。')
        st.caption('需要用于问答时，请到当前空间的「问答索引」入口查看或建立索引。')
        return

    if document['status'] != 'indexed':
        st.warning('当前索引尚未完成，以下是已有记录的检查结果，不能代表本次处理已经成功。')
    quality = report['quality']
    if quality:
        st.write(f"整体质量：{quality['level_label']} · {quality['score']}/100")
        for advice in dict.fromkeys([*quality['notes'], *quality['advice']]):
            if advice in _OCR_ADVICE:
                continue
            st.caption(advice)
    else:
        st.info('没有可读取的整体质量报告；下方仅反映当前已保存的文本片段。')

    pages = report['pages']
    summary = report.get('page_summary') or {}
    _render_ocr(report, summary)

    if not pages:
        st.info('这份资料没有可用的逐页记录。TXT、Markdown、Word 等未分页资料只展示整体结论。')
        return

    columns = st.columns(4)
    for column, level, label in zip(columns, ('good', 'fair', 'poor', 'empty'),
                                    ('正常页面', '有瑕疵', '质量较差', '无文本')):
        column.metric(label, sum(p['level'] == level for p in pages))
    st.caption(f"共检查 {len(pages)} 页。质量分反映文本提取情况，不代表内容准确性或知识掌握程度。")

    empty = [p for p in pages if p['level'] == 'empty']
    if empty:
        extract_failed = sum('extract_failed' in p['flags'] for p in empty)
        ocr_failed = sum('ocr_failed' in p['flags'] for p in empty)
        rest = len(empty) - extract_failed - ocr_failed
        parts = []
        if extract_failed:
            parts.append(f'{extract_failed} 页文字提取失败')
        if ocr_failed:
            parts.append(f'{ocr_failed} 页图片识别失败')
        if rest:
            parts.append(f'{rest} 页未提取到文字，可能是扫描页或空白页')
        st.warning('；'.join(parts) + '。请对照原文件核对。')

    prefix = f'quality_{document_id}_'
    problems_only = st.checkbox('只看有问题的页面', key=prefix + 'problems')
    shown = [p for p in pages if p['level'] != 'good'] if problems_only else pages
    if not shown:
        st.success('当前没有发现有问题的页面。')
        return
    count = (len(shown) + 49) // 50
    key = prefix + 'page'
    if st.session_state.get(key, 1) > count:
        st.session_state[key] = 1
    page = st.selectbox('检查结果页码', list(range(1, count + 1)), key=key) if count > 1 else 1
    rows = [{
        '位置': p['locator'],
        '正文来源': p.get('source_label') or '—',
        '检查结果': p['label'], '质量分': p['score'],
        '文字数': p['chars'], '问题': '、'.join(_FLAGS.get(f, '其他文本问题') for f in p['flags']) or '未发现明显问题',
        '建议': p['note'] or ('请对照原文核对。' if p['flags'] else '无需特别处理。'),
    } for p in shown[(page - 1) * 50:page * 50]]
    st.dataframe(rows, hide_index=True, use_container_width=True)


def _render_ocr(report: dict, summary: dict) -> None:
    """OCR 三件事分开说：引擎有没有、这份资料识别过什么、失败了几页。

    把三者混成一句「已启用 OCR」会让用户以为扫描页已经识别完了。
    """
    status = report['ocr']
    run = report.get('ocr_run')
    recognized = int(summary.get('ocr_pages') or 0)
    failed = int(summary.get('ocr_failed_pages') or 0)
    needs = int(summary.get('needs_ocr') or 0)

    if run:
        cached = len(run.get('cached_pages') or [])
        line = f"索引时的图片识别：成功 {recognized} 页，失败 {failed} 页"
        if cached:
            line += f"，其中 {cached} 页复用了上次的识别结果"
        engine = run.get('engine') or '未启用'
        st.caption(f"{line}（引擎：{engine}）。识别文本可能有错字或漏行，引用时请对照原文件。")
    else:
        st.caption('这份资料的索引记录里没有图片识别过程（G2.2 之前索引的资料，或全部页面都有原生文本）。')

    if failed:
        st.error(
            f'{failed} 页做了图片识别但没有得到可用文字，这些页的内容当前搜不到。'
            '可以换更清晰的扫描件重新索引，或先把这几页单独转成可搜索 PDF。'
        )

    if run:
        # 索引记录已经写清了「当时识别了几页、用的什么引擎」。只有确实还要
        # 再识别（有失败页 / 仍有没文字层的页）时才提「现在这台机器有没有
        # 引擎」——否则上面写着「成功 3 页（引擎：tesseract）」、下面又写
        # 「本机没有检测到引擎」，用户会把后者当成这次索引失败的原因。
        if failed or needs:
            if status['available']:
                st.info('本机有可用的 OCR 引擎，可以重新索引补齐上面这几页。')
            else:
                st.warning(
                    f'要补齐上面这几页需要重新索引，而重新索引得有 OCR 引擎：本机现在没有检测到'
                    f'（这份资料当初用的是 {run.get("engine") or "未知"}）。装好引擎后再重新索引即可。'
                )
    elif status['available']:
        st.info('本机已检测到 OCR 引擎。引擎可用不等于这些页面已经识别过——是否识别以本页记录为准。')
    elif needs:
        st.warning(
            f'本机尚未检测到可用的 OCR 引擎，{needs} 页没有文字层的内容无法补全。'
            '装好 OCR 引擎后重新索引即可。'
        )
    else:
        st.caption('本机尚未检测到可用的 OCR 引擎；当前这份资料不依赖它。')
