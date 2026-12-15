"""旧版本数据目录承接：只读识别 + 显式确认后的迁移与恢复。

背景
----
试运行批次各用独立数据目录（``LuojiaStudy-P500`` 等），换批次就等于换一个空库。
用户升级后看到空白知识库，旧资料安静地躺在别的目录里，界面上没有任何提示——
Phase 5.0 在本机真实发生过：``P500`` 是空库，18 份资料在 ``P429-RC7`` 里。

这里只补「发现 + 告知 + 让用户选」，**不做任何静默搬迁、静默覆盖或自动合并**。

三条铁律
--------
1. 识别阶段**只读**：``mode=ro&immutable=1`` 打开，不建目录、不 checkpoint、
   **不写任何边车文件**（只用 ``mode=ro`` 会写 -shm，见 ``_open_ro`` 的注释）。
2. 迁移必须 ``confirmed=True``，且目标目录已有资料时**直接拒绝**（不提供「强制合并」）。
3. 迁移前一定在源目录 ``backups/`` 留一份快照，文件名带时间戳，不覆盖旧快照。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from luojia.config import DATA_DIR

# 历史批次用过的目录名，按「最老 → 最新」排列，只用于候选排序
KNOWN_NAMES = (
    "LuojiaStudy",
    "LuojiaStudy-R03C-RC",
    "LuojiaStudy-P429-RC7",
    "LuojiaStudy-P500",
)

DB_NAME = "luojia.db"
UPLOAD_NAME = "uploads"
CHROMA_NAME = "chroma"
BACKUP_NAME = "backups"

#: 判定结果，UI 直接按这个分支
EMPTY = "empty"              # 没有任何目录有数据
CURRENT = "current"          # 只有当前目录有数据（正常）
LEGACY_ONLY = "legacy_only"  # 当前目录空，另一个目录有数据 → 停下来问
MULTIPLE = "multiple"        # 多个目录都有数据 → 停下来让用户选


def _root(current: Path | None = None) -> Path:
    """候选目录的扫描根。

    默认安装时就是平台数据根（Windows 的 ``LOCALAPPDATA``），与
    ``config._default_data_dir`` 同源。

    但如果 ``LUOJIA_DATA_DIR`` 被显式指定（便携安装、测试沙箱、临时验收目录），
    扫描范围就收窄到**该目录的同级**：用户既然明确指定了数据位置，就不该再去打开
    全局数据根下那些与他无关的库文件。2026-12-09 守卫运行器实测抓到了这一条
    （测试沙箱里渲染资料库页会去打开 ``.../AppData/Local/LuojiaStudy/luojia.db``）。
    """
    if os.getenv("LUOJIA_DATA_DIR"):
        return Path(current or DATA_DIR).resolve().parent
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
        return Path(base) if base else Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def candidate_paths(current: Path | None = None) -> list[Path]:
    """返回候选目录（去重保序）。

    固定名在前，再用 ``LuojiaStudy*`` 兜住未登记过的批次目录——
    否则换个批次名就又「看不见」了，这正是要修的毛病。
    """
    here = Path(current or DATA_DIR)
    root = _root(here)
    ordered: list[Path] = []
    for name in KNOWN_NAMES:
        ordered.append((root / name).resolve())
    try:
        for path in sorted(root.glob("LuojiaStudy*")):
            if path.is_dir():
                ordered.append(path.resolve())
    except OSError:
        pass
    ordered.append(here)
    seen: set[str] = set()
    result: list[Path] = []
    for path in ordered:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读打开，**保证对被扫描目录零写入**。

    不能只用 ``mode=ro``：WAL 库的只读连接仍然会在库文件旁边建 ``-shm``（必要时还有
    ``-wal``），那是对**生产数据目录**的写操作。2026-12-09 守卫运行器实测抓到了这一条
    （``outside_file_write -> ...\\LuojiaStudy\\luojia.db``），与「识别阶段只读」的铁律冲突。

    因此一律用 ``immutable=1``：不建任何边车文件、不加锁、不 checkpoint。
    代价是读不到尚未 checkpoint 进主库的 WAL 内容，所以扫描结果里单独记 ``has_wal``，
    由调用方决定要不要提示「计数可能滞后」。
    """
    uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def _count(conn: sqlite3.Connection, table: str) -> int | None:
    """表不存在返回 None——旧库没有新表是正常的，不能当成 0。"""
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return None


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def _dir_files(path: Path) -> int:
    if not path.is_dir():
        return 0
    count = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                count += 1
        except OSError:
            continue
    return count


@dataclass(frozen=True)
class DataDirectory:
    """一个候选数据目录的只读画像。"""

    path: Path
    is_current: bool = False
    has_db: bool = False
    db_size: int = 0
    docs: int | None = None
    courses: int | None = None
    notes: int | None = None
    artifacts: int | None = None
    upload_files: int = 0
    chroma_bytes: int = 0
    modified_at: float | None = None
    schema_marker: str = ""
    integrity_ok: bool = False
    has_wal: bool = False
    missing_uploads: tuple[str, ...] = field(default_factory=tuple)
    error: str = ""

    @property
    def has_records(self) -> bool:
        """库里有没有「用户数据」，不看 app_settings。"""
        return (self.docs or 0) > 0 or (self.notes or 0) > 0

    @property
    def has_data(self) -> bool:
        """可以拿来迁移的目录：有记录 + 原文件齐全 + 库完好。"""
        return self.has_records and self.integrity_ok and not self.missing_uploads

    @property
    def modified_text(self) -> str:
        if not self.modified_at:
            return "—"
        return datetime.fromtimestamp(self.modified_at).strftime("%Y-%m-%d %H:%M")

    def summary(self) -> str:
        """一行人类可读摘要，给设置页和警告条复用。"""
        if not self.has_db:
            return "没有数据库"
        if not self.integrity_ok:
            return "数据库无法校验"
        parts = [f"{self.docs or 0} 份资料", f"{self.courses or 0} 个空间"]
        if self.notes:
            parts.append(f"{self.notes} 篇笔记")
        return " · ".join(parts)


def scan(path: Path | str, *, current: Path | None = None) -> DataDirectory:
    """只读扫描一个目录。任何异常都收进 ``error``，不向外抛。"""
    target = Path(path)
    here = Path(current or DATA_DIR).resolve()
    is_current = target.resolve() == here if target.exists() else str(target) == str(here)
    db_path = target / DB_NAME
    if not db_path.is_file():
        return DataDirectory(path=target, is_current=is_current, has_db=False)

    base = dict(
        path=target,
        is_current=is_current,
        has_db=True,
        db_size=db_path.stat().st_size,
        modified_at=db_path.stat().st_mtime,
        has_wal=(target / f"{DB_NAME}-wal").exists(),
        upload_files=_dir_files(target / UPLOAD_NAME),
        chroma_bytes=_dir_bytes(target / CHROMA_NAME),
    )
    try:
        conn = _open_ro(db_path)
    except sqlite3.Error as exc:
        return DataDirectory(**base, integrity_ok=False, error=f"无法打开：{exc}")

    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(check and str(check[0]).lower() == "ok")
        docs = _count(conn, "documents")
        courses = _count(conn, "courses")
        notes = _count(conn, "research_notes")
        artifacts = _count(conn, "research_note_versions")
        marker = ""
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key='schema_version'"
            ).fetchone()
            marker = str(row[0]) if row else ""
        except sqlite3.Error:
            marker = ""
        missing: list[str] = []
        try:
            for filename, stored in conn.execute("SELECT filename, stored_path FROM documents"):
                if not stored:
                    missing.append(str(filename))
                    continue
                candidate = Path(str(stored))
                if not candidate.is_absolute():
                    candidate = target / candidate
                try:
                    exists = candidate.is_file()
                except OSError:
                    exists = False
                if not exists:
                    missing.append(str(filename))
        except sqlite3.Error:
            missing = []
    except sqlite3.Error as exc:
        return DataDirectory(**base, integrity_ok=False, error=f"读取失败：{exc}")
    finally:
        conn.close()

    return DataDirectory(
        **base,
        docs=docs,
        courses=courses,
        notes=notes,
        artifacts=artifacts,
        integrity_ok=integrity_ok,
        schema_marker=marker,
        missing_uploads=tuple(missing),
    )


def scan_candidates(current: Path | None = None) -> list[DataDirectory]:
    """扫描全部候选目录，当前目录永远排第一。"""
    here = Path(current or DATA_DIR)
    result = [scan(here, current=here)]
    for path in candidate_paths(here):
        if path.resolve() == here.resolve():
            continue
        result.append(scan(path, current=here))
    return result


def decision(candidates: list[DataDirectory]) -> str:
    """按「有几个目录真有数据」分支，不做任何自动选择。"""
    usable = [c for c in candidates if c.has_data]
    if not usable:
        return EMPTY
    if len(usable) == 1:
        return CURRENT if usable[0].is_current else LEGACY_ONLY
    return MULTIPLE


def pending(candidates: list[DataDirectory]) -> list[DataDirectory]:
    """需要让用户知道的候选（不含当前目录本身）。"""
    return [c for c in candidates if c.has_data and not c.is_current]


def backup_snapshot(source: Path | str, *, stamp: str | None = None) -> Path:
    """在源目录 ``backups/`` 下用在线备份 API 留一份快照。

    不用 ``shutil.copy``：WAL 模式下直接拷文件可能拿到缺 ``-wal`` 的半截库。
    每次迁移都留一条，文件名带时间戳，不覆盖旧快照。
    """
    src = Path(source)
    db_path = src / DB_NAME
    if not db_path.is_file():
        raise ValueError("源目录没有 luojia.db，无法备份。")
    folder = src / BACKUP_NAME
    folder.mkdir(parents=True, exist_ok=True)
    moment = stamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    target = folder / f"data-migration-{moment}-{uuid4().hex[:6]}.sqlite"
    from luojia.db import backup_connection

    source_conn = sqlite3.connect(db_path)
    try:
        with backup_connection(target) as copy:
            source_conn.backup(copy)
    finally:
        source_conn.close()
    return target


def _rewrite_path(value: str, source: Path, target: Path) -> str:
    """把 ``documents.stored_path`` 从源目录前缀改到目标目录前缀。

    ``stored_path`` 是绝对路径（历史设计），不改写的话迁移完成后每一份资料都「文件不存在」。
    """
    text = str(value or "")
    pairs = (
        (str(source), str(target)),
        (source.as_posix(), target.as_posix()),
        (str(source).replace("\\", "/"), str(target).replace("\\", "/")),
    )
    for old, new in pairs:
        if old and text.startswith(old):
            return new + text[len(old):]
    return text


def _verify(staged: Path, source: DataDirectory) -> dict[str, int]:
    """逐项核对暂存目录，任何一项不符都抛错，让调用方回滚。"""
    staged_db = staged / DB_NAME
    if not staged_db.is_file():
        raise ValueError("迁移校验失败：暂存目录缺少数据库。")
    conn = sqlite3.connect(staged_db)
    try:
        docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
    finally:
        conn.close()
    if docs != (source.docs or 0):
        raise ValueError(f"迁移校验失败：资料数不一致（源 {source.docs}，副本 {docs}）。")

    uploads = _dir_files(staged / UPLOAD_NAME)
    if uploads != source.upload_files:
        raise ValueError(f"迁移校验失败：原始文件数不一致（源 {source.upload_files}，副本 {uploads}）。")

    chroma = _dir_bytes(staged / CHROMA_NAME)
    if source.chroma_bytes > 0:
        diff = abs(chroma - source.chroma_bytes)
        if diff / source.chroma_bytes >= 0.01:
            raise ValueError(
                f"迁移校验失败：向量索引体积差异过大（源 {source.chroma_bytes}，副本 {chroma}）。"
            )
    return {"docs": docs, "uploads": uploads, "chroma_bytes": chroma}


def migrate(
    source: Path | str,
    target: Path | str,
    *,
    confirmed: bool = False,
) -> dict:
    """把 ``source`` 的数据迁移到 ``target``。

    顺序：校验 → 备份源 → 暂存目录内完成复制与路径改写 → 逐项校验 → 原子替换。
    任何一步失败都删暂存目录并把目标恢复原样，报真实原因。
    """
    if confirmed is not True:
        raise ValueError("迁移需要明确确认。")

    src_path = Path(source)
    dst_path = Path(target)
    src = scan(src_path, current=dst_path)
    dst = scan(dst_path, current=dst_path)

    if not src.has_db:
        raise ValueError("源目录没有数据库，无法迁移。")
    if not src.integrity_ok:
        raise ValueError(f"源数据库损坏，建议先手动备份再处理。{('（' + src.error + '）') if src.error else ''}")
    if not src.has_records:
        raise ValueError("源目录没有可迁移的资料。")
    if src.missing_uploads:
        names = "、".join(src.missing_uploads[:10])
        more = f" 等 {len(src.missing_uploads)} 个" if len(src.missing_uploads) > 10 else ""
        raise ValueError(f"源目录缺少原始文件，迁移会丢资料：{names}{more}。")
    if dst.has_records:
        raise ValueError("目标目录已有资料，不能覆盖；请先自行备份并移走。")

    backup = backup_snapshot(src_path)
    staged = dst_path.parent / f".migrate-{uuid4().hex}"
    if staged.exists():
        shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir(parents=True)

    aside: Path | None = None
    try:
        # 1) 库：在线备份到暂存目录（单文件，无 -wal 尾巴）
        from luojia.db import backup_connection

        source_conn = sqlite3.connect(src_path / DB_NAME)
        try:
            with backup_connection(staged / DB_NAME) as copy:
                source_conn.backup(copy)
        finally:
            source_conn.close()

        # 2) 原始资料与向量索引：整目录复制
        for name in (UPLOAD_NAME, CHROMA_NAME):
            origin = src_path / name
            if origin.is_dir():
                shutil.copytree(origin, staged / name)

        # 3) 改写绝对路径，否则迁移后每份资料都指向旧目录
        rewritten = 0
        conn = sqlite3.connect(staged / DB_NAME)
        try:
            rows = conn.execute("SELECT id, stored_path FROM documents").fetchall()
            for doc_id, stored in rows:
                fresh = _rewrite_path(str(stored or ""), src_path, dst_path)
                if fresh != (stored or ""):
                    conn.execute("UPDATE documents SET stored_path=? WHERE id=?", (fresh, doc_id))
                    rewritten += 1
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value, updated_at) VALUES(?,?,?)",
                ("data_migration_source", str(src_path), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value, updated_at) VALUES(?,?,?)",
                ("data_migration_backup", str(backup), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.commit()
        finally:
            conn.close()

        # 4) 逐项校验
        stats = _verify(staged, src)

        # 5) 原子替换：目标先改名让位，再让暂存目录转正
        if dst_path.exists():
            aside = dst_path.with_name(f"{dst_path.name}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
            if aside.exists():
                shutil.rmtree(aside, ignore_errors=True)
            dst_path.rename(aside)
        staged.rename(dst_path)
    except Exception as exc:
        shutil.rmtree(staged, ignore_errors=True)
        if aside is not None and aside.exists() and not dst_path.exists():
            try:
                aside.rename(dst_path)
            except OSError:
                pass
        raise exc

    return {
        "ok": True,
        "source": str(src_path),
        "target": str(dst_path),
        "backup": str(backup),
        "aside": str(aside) if aside else "",
        "rewritten": rewritten,
        **stats,
    }


def restore(backup: Path | str, target: Path | str, *, confirmed: bool = False) -> dict:
    """从一份快照还原 ``target/luojia.db``。

    只还原元数据库；``uploads/`` 与 ``chroma/`` 不在这里动（快照里也没有它们）。
    还原前把现有库改名成 ``luojia.db.before-restore-<时间>``，不删除。
    """
    if confirmed is not True:
        raise ValueError("还原需要明确确认。")

    snapshot = Path(backup)
    dst_path = Path(target)
    if not snapshot.is_file():
        raise ValueError("找不到备份文件。")
    check_conn = _open_ro(snapshot)
    try:
        check = check_conn.execute("PRAGMA integrity_check").fetchone()
        if not (check and str(check[0]).lower() == "ok"):
            raise ValueError("备份文件未通过完整性校验，拒绝还原。")
    finally:
        check_conn.close()

    dst_path.mkdir(parents=True, exist_ok=True)
    current = dst_path / DB_NAME
    moved = ""
    if current.is_file():
        moved_path = current.with_name(f"{DB_NAME}.before-restore-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        current.rename(moved_path)
        moved = str(moved_path)
    from luojia.db import backup_connection

    source_conn = sqlite3.connect(snapshot)
    try:
        with backup_connection(current) as copy:
            source_conn.backup(copy)
    finally:
        source_conn.close()
    return {"ok": True, "restored": str(current), "previous": moved}
