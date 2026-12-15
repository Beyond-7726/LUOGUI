"""全量备份与还原：元数据库 + 原始资料 + 向量索引，一次成组。

为什么需要这个模块
------------------
Phase 5.1 的 ``data_directory.backup_snapshot`` 只备份 ``luojia.db``：
``restore()`` 也只还原元数据库。一旦 ``uploads/`` 或 ``chroma/`` 损坏，
「数据库有记录、磁盘没文件」会被当成一次成功的恢复——这不是备份，是丢数据的确认书。

本模块把三件东西当成一个原子整体：

* ``luojia.db``      —— SQLite 元数据库
* ``uploads/``       —— 用户原始文件（``documents.stored_path`` 指向这里）
* ``chroma/``        —— 向量索引（``chroma.sqlite3`` + 每个 HNSW segment 一个 ``<uuid>/`` 目录）

三条硬规则
----------
1. **只读源、只写自己**：备份过程对源目录只做读操作（SQLite 用在线备份 API，
   不 checkpoint、不改源库），全部产物写在 ``backups/`` 新目录里。
2. **一致快照**：SQLite 走 ``Connection.backup()`` 而不是 ``copy``（WAL 下拷文件会拿到
   缺 ``-wal`` 的半截库）；目录类数据先复制 segment 目录、再备份 ``chroma.sqlite3``，
   并且复制期间源目录签名必须稳定，否则重试，重试耗尽就报错而不是产出不一致的快照。
3. **还原先校验、后动目标**：整份备份逐文件 SHA256 核对通过、暂存目录复验通过之后，
   才把目标目录改名让位。任何一步失败都改名回滚，不删除目标原有内容。

完整性校验不是「文件存在就算过」
--------------------------------
* 每个文件的 SHA256 与 ``manifest.json`` 逐条比对，多出/缺失都报出来。
* ``manifest`` 自身的条目被改动也能发现：``bundle_digest`` 是所有条目摘要的汇总摘要。
* SQLite 侧跑 ``PRAGMA integrity_check`` 并把表计数与 manifest 记录比对。
* Chroma 侧做**引用闭合校验**：``segments`` 表里每个 ``hnsw-local-persisted`` 的 id
  必须在磁盘上有对应目录且含 ``header.bin``／``data_level0.bin``。只看字节数会漏掉
  「sqlite 有记录、HNSW 目录丢了」这种最典型的坏法。

不改数据库结构
--------------
备份清单落盘为 ``manifest.json``，**不新建任何表**。这样 G1.1 不触发 schema 变更审批，
也不影响 Phase 5.1 已验证的库结构。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import uuid4

DB_NAME = "luojia.db"
UPLOAD_NAME = "uploads"
CHROMA_NAME = "chroma"
CHROMA_DB_NAME = "chroma.sqlite3"
BACKUP_DIR_NAME = "backups"
MANIFEST_NAME = "manifest.json"
BUNDLE_PREFIX = "full-"
FORMAT_VERSION = 1

#: Chroma 里 HNSW 索引落盘的那类 segment 的 type 标识
HNSW_SEGMENT_TYPE = "urn:chroma:segment/vector/hnsw-local-persisted"

_CHUNK = 1024 * 1024


# ---------------------------------------------------------------- 基础工具


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(_CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _walk_files(root: Path) -> list[str]:
    """返回 ``root`` 下所有普通文件的相对路径（posix 风格，已排序）。"""
    if not root.is_dir():
        return []
    found: list[str] = []
    for item in root.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                found.append(item.relative_to(root).as_posix())
        except OSError:
            continue
    return sorted(found)


def _tree_signature(root: Path) -> tuple[tuple[str, int, int], ...]:
    """目录的「内容指纹」：相对路径 + 字节数 + mtime(ns)。

    用于判断复制期间源目录有没有被写入。只比大小和 mtime 不做哈希——
    这里要的是「有没有人在动」，不是内容相等。
    """
    if not root.is_dir():
        return ()
    rows: list[tuple[str, int, int]] = []
    for rel in _walk_files(root):
        try:
            info = (root / rel).stat()
        except OSError:
            continue
        rows.append((rel, info.st_size, info.st_mtime_ns))
    return tuple(rows)


def _tree_bytes(root: Path) -> int:
    total = 0
    for rel in _walk_files(root):
        try:
            total += (root / rel).stat().st_size
        except OSError:
            continue
    return total


def _copy_tree_stable(src: Path, dst: Path, *, attempts: int = 3) -> int:
    """复制目录，要求复制期间源目录保持稳定；不稳定就重来。

    「备份到一半用户又上传了一份」产生的快照与 SQLite 不一致（库里有记录、文件缺），
    这正是要避免的坏备份。宁可直接失败，也不产出看起来正常的坏快照。
    """
    if not src.is_dir():
        return 0
    before = _tree_signature(src)
    for _ in range(max(1, attempts)):
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)
        after = _tree_signature(src)
        if after == before:
            return len(after)
        before = after
    raise RuntimeError(
        f"备份期间目录持续变化，无法得到一致快照：{src}。请等当前任务结束后重试。"
    )


def _sqlite_snapshot(src_db: Path, dst_db: Path, *, timeout: float = 30.0) -> None:
    """用在线备份 API 复制一个一致的 SQLite 快照。

    不用 ``shutil.copy2``：WAL 模式下主库文件可能落后于已提交事务，
    直接拷会得到一个「少了最后几条」的库。
    """
    from luojia.db import backup_connection

    dst_db.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(src_db, timeout=timeout)
    try:
        with backup_connection(dst_db) as target:
            source.backup(target, pages=2048)
    finally:
        source.close()


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读打开（不建 -shm/-wal），用于校验备份副本。"""
    uri = f"file:{Path(db_path).as_posix()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=10.0)


def _count_if_table(conn: sqlite3.Connection, table: str) -> int | None:
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return None


def _integrity(db_path: Path) -> tuple[bool, str]:
    try:
        conn = _open_ro(db_path)
    except sqlite3.Error as exc:
        return False, f"无法打开：{exc}"
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        ok = bool(row and str(row[0]).lower() == "ok")
        return ok, "" if ok else str(row[0] if row else "integrity_check 无结果")
    except sqlite3.Error as exc:
        return False, f"校验失败：{exc}"
    finally:
        conn.close()


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class BackupSummary:
    """一份全量备份的摘要（``list_full_backups`` 读 manifest 得到，不做深校验）。"""

    path: Path
    stamp: str = ""
    created_at: str = ""
    app_version: str = ""
    schema_version: str = ""
    note: str = ""
    files: int = 0
    bytes: int = 0
    counts: dict = field(default_factory=dict)
    missing_uploads: int = 0
    manifest_ok: bool = False
    error: str = ""

    @property
    def created_text(self) -> str:
        if not self.created_at:
            return "—"
        return self.created_at.replace("T", " ")[:19]

    @property
    def size_text(self) -> str:
        size = float(self.bytes or 0)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{size:.1f} GB"

    def summary(self) -> str:
        if not self.manifest_ok:
            return f"清单损坏{('（' + self.error + '）') if self.error else ''}"
        docs = (self.counts or {}).get("documents")
        uploads = (self.counts or {}).get("uploads_files")
        parts = []
        if docs is not None:
            parts.append(f"{docs} 份资料")
        if uploads is not None:
            parts.append(f"{uploads} 个原文件")
        if self.missing_uploads:
            parts.append(f"缺 {self.missing_uploads} 个原文件")
        parts.append(self.size_text)
        return " · ".join(parts)


@dataclass(frozen=True)
class VerifyReport:
    """一份全量备份的校验结果。"""

    path: Path
    ok: bool
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    files_checked: int = 0
    bytes_checked: int = 0
    manifest: dict = field(default_factory=dict)

    def text(self) -> str:
        if self.ok:
            tail = f"（{len(self.warnings)} 条提醒）" if self.warnings else ""
            return f"校验通过：{self.files_checked} 个文件{tail}"
        return "校验失败：" + "；".join(self.problems[:5])


# ---------------------------------------------------------------- 清单


def _build_items(staged: Path) -> list[dict]:
    """对暂存目录里的三部件逐文件计算摘要（不含 manifest 自身）。"""
    items: list[dict] = []
    roots = [(DB_NAME, staged / DB_NAME), (UPLOAD_NAME, staged / UPLOAD_NAME),
             (CHROMA_NAME, staged / CHROMA_NAME)]
    for _prefix, root in roots:
        if root.is_file():
            items.append({
                "path": root.name,
                "bytes": root.stat().st_size,
                "sha256": _sha256_file(root),
            })
            continue
        for rel in _walk_files(root):
            path = root / rel
            items.append({
                "path": f"{root.name}/{rel}",
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            })
    items.sort(key=lambda item: item["path"])
    return items


def _bundle_digest(items: list[dict]) -> str:
    """所有条目摘要的汇总摘要——用来发现 manifest 被局部改动。"""
    payload = "\n".join(f"{item['path']}:{item['sha256']}" for item in items)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_missing_uploads(db_path: Path, source_root: Path) -> tuple[int, list[str]]:
    """源库里「有记录、盘上没文件」的条目数。

    这不是拒绝备份的理由（能备一份带洞的快照，总比没有备份好），但必须让用户知道：
    这份备份恢复出来就是缺文件的。比事后才发现强。
    """
    missing: list[str] = []
    try:
        conn = _open_ro(db_path)
    except sqlite3.Error:
        return 0, []
    try:
        try:
            rows = conn.execute("SELECT filename, stored_path FROM documents").fetchall()
        except sqlite3.Error:
            return 0, []
        for filename, stored in rows:
            text = str(stored or "")
            if not text:
                missing.append(str(filename))
                continue
            candidate = Path(text)
            if not candidate.is_absolute():
                candidate = source_root / candidate
            try:
                exists = candidate.is_file()
            except OSError:
                exists = False
            if not exists:
                missing.append(str(filename))
    finally:
        conn.close()
    return len(missing), missing[:20]


def _chroma_facts(chroma_dir: Path) -> dict:
    """从备份里的 ``chroma.sqlite3`` 读出「应该有磁盘目录」的 segment id。

    只读打开，不建边车文件。库不存在时返回空事实（空索引是合法状态）。
    """
    db_path = chroma_dir / CHROMA_DB_NAME
    facts = {"collections": None, "hnsw_segments": [], "db_present": db_path.is_file()}
    if not facts["db_present"]:
        return facts
    try:
        conn = _open_ro(db_path)
    except sqlite3.Error:
        return facts
    try:
        facts["collections"] = _count_if_table(conn, "collections")
        rows = conn.execute("SELECT id FROM segments WHERE type=?", (HNSW_SEGMENT_TYPE,)).fetchall()
        facts["hnsw_segments"] = sorted(str(row[0]) for row in rows)
    except sqlite3.Error:
        facts["hnsw_segments"] = []
    finally:
        conn.close()
    return facts


def _disk_segment_dirs(chroma_dir: Path) -> list[str]:
    if not chroma_dir.is_dir():
        return []
    found = []
    for item in chroma_dir.iterdir():
        if item.is_dir():
            found.append(item.name)
    return sorted(found)


# ---------------------------------------------------------------- 创建备份


def create_full_backup(
    source_dir: Path | str,
    *,
    dest: Path | str | None = None,
    note: str = "",
    app_version: str = "",
) -> BackupSummary:
    """对 ``source_dir`` 做一份全量备份，返回摘要。

    产物：``<dest>/full-<时间戳>-<随机>/``，默认 ``<source_dir>/backups/``。
    失败时删掉半成品目录，不留下「看起来像备份」的残片。
    """
    src = Path(source_dir)
    dst_root = Path(dest) if dest else src / BACKUP_DIR_NAME
    db_path = src / DB_NAME
    if not db_path.is_file():
        raise ValueError(f"源目录没有 {DB_NAME}，无法备份：{src}")

    ok, detail = _integrity(db_path)
    if not ok:
        raise ValueError(f"源数据库不完整，拒绝备份（先修复或换一个快照）：{detail}")

    dst_root.mkdir(parents=True, exist_ok=True)
    stamp = _now_stamp()
    final = dst_root / f"{BUNDLE_PREFIX}{stamp}-{uuid4().hex[:6]}"
    staged = dst_root / f".partial-{uuid4().hex}"
    missing_count = 0
    missing_samples: list[str] = []

    try:
        _sqlite_snapshot(db_path, staged / DB_NAME)

        # 顺序有讲究：先复制 HNSW segment 目录，再备份 chroma.sqlite3。
        # 反过来的话，sqlite 可能已经记录了某个新 segment，而它的目录还没被复制。
        chroma_src = src / CHROMA_NAME
        if chroma_src.is_dir():
            segment_dirs = [p for p in chroma_src.iterdir() if p.is_dir()]
            (staged / CHROMA_NAME).mkdir(parents=True, exist_ok=True)
            for folder in segment_dirs:
                _copy_tree_stable(folder, staged / CHROMA_NAME / folder.name)
            chroma_db = chroma_src / CHROMA_DB_NAME
            if chroma_db.is_file():
                _sqlite_snapshot(chroma_db, staged / CHROMA_NAME / CHROMA_DB_NAME)

        uploads_src = src / UPLOAD_NAME
        if uploads_src.is_dir():
            _copy_tree_stable(uploads_src, staged / UPLOAD_NAME)

        items = _build_items(staged)
        counts: dict = {}
        schema_version = ""
        db_copy = staged / DB_NAME
        conn = _open_ro(db_copy)
        try:
            for table in ("documents", "courses", "research_notes"):
                counts[table] = _count_if_table(conn, table)
            try:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key='schema_version'"
                ).fetchone()
                schema_version = str(row[0]) if row else ""
            except sqlite3.Error:
                schema_version = ""
        finally:
            conn.close()
        counts["uploads_files"] = len(_walk_files(staged / UPLOAD_NAME))
        missing_count, missing_samples = _check_missing_uploads(db_path, src)
        counts["missing_uploads"] = missing_count
        chroma_facts = _chroma_facts(staged / CHROMA_NAME)
        counts["chroma_collections"] = chroma_facts["collections"]
        counts["chroma_segments"] = len(chroma_facts["hnsw_segments"])

        manifest = {
            "format_version": FORMAT_VERSION,
            "stamp": stamp,
            "created_at": _now_iso(),
            "app_version": app_version,
            "source_dir": str(src.resolve()),
            "note": note,
            "schema_version": schema_version,
            "counts": counts,
            "missing_samples": missing_samples,
            "files": len(items),
            "bytes": sum(item["bytes"] for item in items),
            "bundle_digest": _bundle_digest(items),
            "items": items,
        }
        (staged / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        report = verify_full_backup(staged)
        if not report.ok:
            raise RuntimeError("备份自检未通过：" + "；".join(report.problems[:5]))

        staged.rename(final)
    except Exception:
        shutil.rmtree(staged, ignore_errors=True)
        raise

    return BackupSummary(
        path=final,
        stamp=stamp,
        created_at=manifest["created_at"],
        app_version=app_version,
        schema_version=schema_version,
        note=note,
        files=manifest["files"],
        bytes=manifest["bytes"],
        counts=counts,
        missing_uploads=missing_count,
        manifest_ok=True,
    )


# ---------------------------------------------------------------- 校验


def read_manifest(bundle: Path | str) -> dict:
    """读 manifest；格式不对就抛错，调用方自行兜住。"""
    path = Path(bundle) / MANIFEST_NAME
    if not path.is_file():
        raise ValueError("备份目录缺少 manifest.json，无法确认内容。")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"manifest.json 无法解析：{exc}") from exc
    if not isinstance(data, dict) or "items" not in data:
        raise ValueError("manifest.json 结构不对（缺少 items）。")
    return data


def verify_full_backup(bundle: Path | str, *, deep: bool = True) -> VerifyReport:
    """逐文件核对一份全量备份。

    ``deep=True`` 时比对 SHA256；``deep=False`` 只核文件存在与字节数（快速巡检）。
    """
    root = Path(bundle)
    problems: list[str] = []
    warnings: list[str] = []
    try:
        manifest = read_manifest(root)
    except ValueError as exc:
        return VerifyReport(path=root, ok=False, problems=(str(exc),))

    version = manifest.get("format_version")
    if version != FORMAT_VERSION:
        warnings.append(f"清单格式版本为 {version}，当前支持 {FORMAT_VERSION}，按兼容方式校验。")

    items = manifest.get("items") or []
    declared = {str(item.get("path")): item for item in items}
    checked = 0
    total = 0
    for rel, item in declared.items():
        path = root / rel
        if not path.is_file():
            problems.append(f"缺少文件：{rel}")
            continue
        size = path.stat().st_size
        want_size = int(item.get("bytes") or 0)
        if size != want_size:
            problems.append(f"大小不符：{rel}（清单 {want_size}，实际 {size}）")
            continue
        if deep:
            actual = _sha256_file(path)
            if actual != item.get("sha256"):
                problems.append(f"内容被改动：{rel}")
                continue
        checked += 1
        total += size

    if deep and "bundle_digest" in manifest:
        recomputed = _bundle_digest([
            {"path": str(item.get("path")), "sha256": str(item.get("sha256"))}
            for item in items
        ])
        if recomputed != manifest.get("bundle_digest"):
            problems.append("清单摘要与条目不一致（manifest 被改动过）")

    for rel in _walk_files(root):
        if rel == MANIFEST_NAME or rel in declared:
            continue
        warnings.append(f"多出未登记文件：{rel}")

    # ---- SQLite 侧
    db_path = root / DB_NAME
    if not db_path.is_file():
        problems.append(f"缺少 {DB_NAME}")
    else:
        ok, detail = _integrity(db_path)
        if not ok:
            problems.append(f"元数据库校验失败：{detail}")
        else:
            counts = manifest.get("counts") or {}
            conn = _open_ro(db_path)
            try:
                for table in ("documents", "courses", "research_notes"):
                    want = counts.get(table)
                    if want is None:
                        continue
                    got = _count_if_table(conn, table)
                    if got != want:
                        problems.append(f"{table} 计数不符（清单 {want}，副本 {got}）")
            finally:
                conn.close()

    # ---- Chroma 侧：引用闭合
    chroma_dir = root / CHROMA_NAME
    chroma_db = chroma_dir / CHROMA_DB_NAME
    if chroma_db.is_file():
        ok, detail = _integrity(chroma_db)
        if not ok:
            problems.append(f"向量索引库校验失败：{detail}")
        facts = _chroma_facts(chroma_dir)
        on_disk = _disk_segment_dirs(chroma_dir)
        for segment_id in facts["hnsw_segments"]:
            folder = chroma_dir / segment_id
            if not folder.is_dir():
                problems.append(f"向量段目录缺失：{CHROMA_NAME}/{segment_id}")
                continue
            for name in ("header.bin", "data_level0.bin"):
                if not (folder / name).is_file():
                    problems.append(f"向量段不完整：{CHROMA_NAME}/{segment_id}/{name}")
        for folder in on_disk:
            if folder not in facts["hnsw_segments"]:
                warnings.append(f"未登记的向量段目录（可能是崩溃残留）：{CHROMA_NAME}/{folder}")
        want_segments = (manifest.get("counts") or {}).get("chroma_segments")
        if want_segments is not None and len(facts["hnsw_segments"]) != want_segments:
            problems.append(
                f"向量段数量不符（清单 {want_segments}，副本 {len(facts['hnsw_segments'])}）"
            )
    elif (manifest.get("counts") or {}).get("chroma_segments"):
        problems.append(f"缺少 {CHROMA_NAME}/{CHROMA_DB_NAME}")

    # ---- 原始文件与记录的对账
    uploads_dir = root / UPLOAD_NAME
    want_uploads = (manifest.get("counts") or {}).get("uploads_files")
    got_uploads = len(_walk_files(uploads_dir))
    if want_uploads is not None and got_uploads != want_uploads:
        problems.append(f"原始文件数量不符（清单 {want_uploads}，副本 {got_uploads}）")

    known_missing = (manifest.get("counts") or {}).get("missing_uploads")
    if known_missing:
        samples = manifest.get("missing_samples") or []
        hint = "、".join(str(name) for name in samples[:3])
        warnings.append(
            f"这份备份自身缺 {known_missing} 个原文件（源目录即缺），恢复后这些资料没有原文"
            + (f"：{hint}" if hint else "")
        )

    return VerifyReport(
        path=root,
        ok=not problems,
        problems=tuple(problems),
        warnings=tuple(warnings),
        files_checked=checked,
        bytes_checked=total,
        manifest=manifest,
    )


def list_full_backups(
    source_dir: Path | str | None = None,
    *,
    dest: Path | str | None = None,
) -> list[BackupSummary]:
    """列出备份（新的在前）。只读 manifest，不做逐文件校验。"""
    if dest:
        root = Path(dest)
    elif source_dir:
        root = Path(source_dir) / BACKUP_DIR_NAME
    else:
        from luojia.config import DATA_DIR

        root = DATA_DIR / BACKUP_DIR_NAME
    if not root.is_dir():
        return []

    result: list[BackupSummary] = []
    for folder in root.iterdir():
        if not folder.is_dir() or not folder.name.startswith(BUNDLE_PREFIX):
            continue
        try:
            manifest = read_manifest(folder)
        except ValueError as exc:
            result.append(BackupSummary(path=folder, manifest_ok=False, error=str(exc)))
            continue
        result.append(BackupSummary(
            path=folder,
            stamp=str(manifest.get("stamp") or ""),
            created_at=str(manifest.get("created_at") or ""),
            app_version=str(manifest.get("app_version") or ""),
            schema_version=str(manifest.get("schema_version") or ""),
            note=str(manifest.get("note") or ""),
            files=int(manifest.get("files") or 0),
            bytes=int(manifest.get("bytes") or 0),
            counts=manifest.get("counts") or {},
            missing_uploads=int((manifest.get("counts") or {}).get("missing_uploads") or 0),
            manifest_ok=True,
        ))
    result.sort(key=lambda item: (item.created_at, item.path.name), reverse=True)
    return result


def latest_full_backup(
    source_dir: Path | str | None = None,
    *,
    dest: Path | str | None = None,
) -> BackupSummary | None:
    items = list_full_backups(source_dir, dest=dest)
    return items[0] if items else None


# ---------------------------------------------------------------- 还原


def _rewrite_prefix(value: str, source: Path, target: Path) -> str | None:
    """把绝对路径从 ``source`` 前缀换到 ``target``；不匹配返回 ``None``。

    比 ``str.startswith`` 多两道：① Windows 下大小写不敏感；② 要求匹配落在**路径边界**上，
    否则 ``C:/A`` 会把 ``C:/ABC/x.md`` 错改。Phase 5.1 的迁移用的是裸前缀匹配，
    遇到大小写差异或兄弟目录会静默不改写，事后表现为「每份资料都文件不存在」。
    """
    text = str(value or "")
    if not text:
        return None
    candidates = ((str(source), str(target)), (source.as_posix(), target.as_posix()))
    for old, new in candidates:
        if not old:
            continue
        if os.name == "nt":
            hit = text.casefold().startswith(old.casefold())
        else:
            hit = text.startswith(old)
        if not hit:
            continue
        rest = text[len(old):]
        if rest == "":
            return new
        if rest[0] in ("/", "\\"):
            return new + rest
    return None


def _rewrite_stored_paths(db_path: Path, source_root: Path, target_root: Path) -> dict:
    """把副本里的 ``documents.stored_path`` 指向新根；返回改写统计。

    改写不了的条目**不静默吞掉**：计数 + 抽样写进返回值，由 UI 提示用户。
    """
    stats = {"rewritten": 0, "unmatched": 0, "blank": 0, "samples": []}
    conn = sqlite3.connect(db_path)
    try:
        try:
            rows = conn.execute("SELECT id, filename, stored_path FROM documents").fetchall()
        except sqlite3.Error:
            return stats
        for doc_id, filename, stored in rows:
            text = str(stored or "")
            if not text:
                stats["blank"] += 1
                continue
            fresh = _rewrite_prefix(text, source_root, target_root)
            if fresh is None:
                stats["unmatched"] += 1
                if len(stats["samples"]) < 5:
                    stats["samples"].append(str(filename))
                continue
            if fresh != text:
                conn.execute("UPDATE documents SET stored_path=? WHERE id=?", (fresh, doc_id))
                stats["rewritten"] += 1
        conn.commit()
    finally:
        conn.close()
    return stats


def _verify_staged(staged: Path, manifest: dict) -> list[str]:
    """还原前对暂存目录复验（不信任复制过程）。"""
    problems: list[str] = []
    db_path = staged / DB_NAME
    if not db_path.is_file():
        return [f"暂存目录缺少 {DB_NAME}"]
    ok, detail = _integrity(db_path)
    if not ok:
        problems.append(f"暂存元数据库校验失败：{detail}")
    counts = manifest.get("counts") or {}
    conn = _open_ro(db_path)
    try:
        for table in ("documents", "courses", "research_notes"):
            want = counts.get(table)
            if want is None:
                continue
            got = _count_if_table(conn, table)
            if got != want:
                problems.append(f"{table} 计数不符（清单 {want}，暂存 {got}）")
    finally:
        conn.close()

    want_uploads = counts.get("uploads_files")
    got_uploads = len(_walk_files(staged / UPLOAD_NAME))
    if want_uploads is not None and got_uploads != want_uploads:
        problems.append(f"暂存原始文件数量不符（清单 {want_uploads}，暂存 {got_uploads}）")

    chroma_dir = staged / CHROMA_NAME
    facts = _chroma_facts(chroma_dir)
    for segment_id in facts["hnsw_segments"]:
        folder = chroma_dir / segment_id
        if not (folder / "header.bin").is_file():
            problems.append(f"暂存向量段不完整：{segment_id}")
    return problems


def restore_full_backup(
    bundle: Path | str,
    target: Path | str,
    *,
    confirmed: bool = False,
    rewrite_paths: bool | None = None,
) -> dict:
    """把一份全量备份还原到 ``target``。

    顺序：校验备份 → 复制到暂存目录 → 复验暂存 → 目标改名让位 → 暂存转正。
    目标原有内容**只改名不删除**（``<target>.before-restore-<时间戳>``），
    失败时改名回滚。

    ``rewrite_paths`` 默认在「备份源根 ≠ 目标根」时为真：把 ``stored_path``
    从原目录改写到新目录，否则还原到别处后每份资料都显示文件不存在。
    """
    if confirmed is not True:
        raise ValueError("还原需要明确确认（confirmed=True）。")

    src_bundle = Path(bundle)
    dst = Path(target)
    report = verify_full_backup(src_bundle)
    if not report.ok:
        raise ValueError("备份未通过完整性校验，拒绝还原：" + "；".join(report.problems[:5]))

    manifest = report.manifest
    source_root = Path(str(manifest.get("source_dir") or src_bundle))
    if rewrite_paths is None:
        rewrite_paths = _norm(source_root) != _norm(dst)

    dst.parent.mkdir(parents=True, exist_ok=True)
    staged = dst.parent / f".restore-{uuid4().hex}"
    if staged.exists():
        shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir(parents=True)

    aside: Path | None = None
    path_stats = {"rewritten": 0, "unmatched": 0, "blank": 0, "samples": []}
    try:
        shutil.copy2(src_bundle / DB_NAME, staged / DB_NAME)
        for name in (UPLOAD_NAME, CHROMA_NAME):
            origin = src_bundle / name
            if origin.is_dir():
                shutil.copytree(origin, staged / name)

        if rewrite_paths:
            path_stats = _rewrite_stored_paths(staged / DB_NAME, source_root, dst)

        problems = _verify_staged(staged, manifest)
        if problems:
            raise RuntimeError("还原前复验失败：" + "；".join(problems[:5]))

        if dst.exists():
            aside = dst.with_name(f"{dst.name}.before-restore-{_now_stamp()}")
            if aside.exists():
                shutil.rmtree(aside, ignore_errors=True)
            dst.rename(aside)
        staged.rename(dst)
    except Exception:
        shutil.rmtree(staged, ignore_errors=True)
        if aside is not None and aside.exists() and not dst.exists():
            try:
                aside.rename(dst)
            except OSError:
                pass
        raise

    return {
        "ok": True,
        "bundle": str(src_bundle),
        "target": str(dst),
        "previous": str(aside) if aside else "",
        "files": report.files_checked,
        "bytes": report.bytes_checked,
        "paths": path_stats,
        "warnings": list(report.warnings),
    }


def _norm(path: Path) -> str:
    try:
        text = str(Path(path).resolve())
    except OSError:
        text = str(path)
    return text.casefold() if os.name == "nt" else text
