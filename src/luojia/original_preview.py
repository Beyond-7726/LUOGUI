"""Read-only original preview, using the existing managed-path resolver/parser."""
from dataclasses import dataclass
from hashlib import sha256

from luojia.config import is_image
from luojia.document_open import resolve_document
from luojia.parsing import ParseError, ParsedDocument, parse_document


class PreviewError(ValueError):
    pass


@dataclass(frozen=True)
class OriginalPreview:
    filename: str
    data: bytes
    parsed: ParsedDocument | None
    warning: str = ''


def read_original(db, document_id, *, max_bytes=50 * 1024 * 1024):
    target = resolve_document(document_id, db=db)
    if not target.ok:
        raise PreviewError(target.message)
    try:
        if target.path.stat().st_size > max_bytes:
            raise PreviewError("资料过大，暂不在页内预览，请使用原文打开入口。")
        data = target.path.read_bytes()
        if len(data) > max_bytes:
            raise PreviewError("资料过大，暂不在页内预览。")
        expected = db.scalar("SELECT file_hash FROM documents WHERE id=?", (document_id,), '')
        if expected and sha256(data).hexdigest() != expected:
            raise PreviewError("原始文件内容已变化，与入库版本不一致；不能作为旧来源的原文展示。")
        try:
            if is_image(target.filename):
                # 图片没有「文字原文」可预览。索引时识别出的文字在检索里用，
                # 但把识别结果当成原文展示会让人以为文件里就写着这些字。
                parsed, warning = None, "图片资料没有可复制的文本预览，请用「打开原文」查看图片。"
            else:
                parsed, warning = parse_document(target.path), ''
        except ParseError as exc:
            parsed, warning = None, str(exc)
        # Do not silently preview a different revision changed during parsing.
        if target.path.read_bytes() != data:
            raise PreviewError("读取期间原始文件发生变化，请刷新后重试。")
        return OriginalPreview(target.filename, data, parsed, warning)
    except OSError as exc:
        raise PreviewError("无法读取原始文件，请确认文件仍存在且有读取权限。") from exc
