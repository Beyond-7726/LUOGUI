"""User-owned logical folders/tags. No file, vector, model or course mutations.

Every mutation and its before/after journal share one IMMEDIATE transaction.
Undo checks affected state (including inbound memberships) before restoring it.
"""
from __future__ import annotations

import json
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4


class OrganizationError(ValueError):
    """A rejected operation; the transaction has no partial effects."""


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pkm_folders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_id INTEGER REFERENCES pkm_folders(id) ON DELETE RESTRICT,
        name TEXT NOT NULL CHECK(length(name)>0), name_key TEXT NOT NULL)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS pkm_folder_name ON pkm_folders(COALESCE(parent_id,0),name_key)",
    "CREATE INDEX IF NOT EXISTS pkm_folder_parent ON pkm_folders(parent_id)",
    """CREATE TABLE IF NOT EXISTS pkm_tags(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL CHECK(length(name)>0), name_key TEXT NOT NULL UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS pkm_document_organization(
        document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
        folder_id INTEGER REFERENCES pkm_folders(id) ON DELETE RESTRICT)""",
    "CREATE INDEX IF NOT EXISTS pkm_document_folder ON pkm_document_organization(folder_id)",
    """CREATE TABLE IF NOT EXISTS pkm_document_tags(
        document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL REFERENCES pkm_tags(id) ON DELETE CASCADE,
        PRIMARY KEY(document_id,tag_id))""",
    "CREATE INDEX IF NOT EXISTS pkm_tag_documents ON pkm_document_tags(tag_id,document_id)",
    """CREATE TABLE IF NOT EXISTS pkm_operations(
        operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL,
        before_json TEXT NOT NULL, after_json TEXT NOT NULL,
        created_at TEXT NOT NULL, undone_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS pkm_operation_time ON pkm_operations(created_at DESC)",
)


def _now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _transaction(db):
    if db.conn.in_transaction:
        raise OrganizationError("组织操作需要独立事务，请稍后重试。")
    try:
        with db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    except sqlite3.IntegrityError as exc:
        raise OrganizationError("名称重复、归属已变化或关联对象不存在；操作已回滚。") from exc
    except sqlite3.OperationalError as exc:
        raise OrganizationError("组织数据暂时无法写入，操作已回滚；请稍后重试。") from exc


def ensure_organization_schema(db):
    """Additive and idempotent; existing tables and document rows are untouched."""
    with _transaction(db) as conn:
        version = db.get_setting('organization_schema_version')
        if version not in ('', '1'):
            raise OrganizationError('组织数据版本不受支持，不能自动覆盖。')
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO app_settings(key,value,updated_at) VALUES('organization_schema_version','1',?)", (_now(),))


def _name(value):
    if not isinstance(value, str):
        raise OrganizationError("名称必须是文本。")
    value = unicodedata.normalize("NFC", value.strip())
    if not value or len(value) > 100 or any(unicodedata.category(c).startswith("C") for c in value):
        raise OrganizationError("名称需为1—100个字符，不能包含控制字符。")
    return value, value.casefold()


def _ids(values):
    values = list(values)
    if any(type(v) is not int or v <= 0 for v in values) or len(values) > 500:
        raise OrganizationError("请选择有效对象，单次最多500项。")
    return sorted(set(values))


class OrganizationRepository:
    """Metadata service on the application's existing Database connection."""

    def __init__(self, db):
        self.db = db

    def folders(self):
        return [dict(r) for r in self.db.query("SELECT * FROM pkm_folders ORDER BY name_key,id")]

    def tags(self):
        return [dict(r) for r in self.db.query("""SELECT t.*,COUNT(dt.document_id) document_count
            FROM pkm_tags t LEFT JOIN pkm_document_tags dt ON dt.tag_id=t.id
            GROUP BY t.id ORDER BY t.name_key,t.id""")]

    def folder_tree(self):
        children = {}
        rows = self.folders()
        for row in rows:
            children.setdefault(row['parent_id'], []).append(row)
        result, seen = [], set()
        stack = [(r, 0, "") for r in reversed(children.get(None, []))]
        while stack:
            row, depth, prefix = stack.pop()
            if row['id'] in seen:
                raise OrganizationError("文件夹层级损坏，无法展示。")
            seen.add(row['id'])
            path = f"{prefix} / {row['name']}" if prefix else row['name']
            result.append({**row, 'depth': depth, 'path': path})
            stack.extend((c, depth+1, path) for c in reversed(children.get(row['id'], [])))
        if len(seen) != len(rows):
            raise OrganizationError("文件夹存在循环或缺失父级，请检查数据。")
        return result

    def _require(self, table, identifier):
        if type(identifier) is not int or identifier <= 0:
            raise OrganizationError("对象编号无效。")
        row = self.db.query_one(f"SELECT * FROM {table} WHERE id=?", (identifier,))
        if row is None:
            raise OrganizationError("对象已不存在，请刷新后重试。")
        return dict(row)

    def document_state(self, document_id):
        row = self._require('documents', document_id)
        return {'file_hash': row['file_hash'], 'course_id': row['course_id'],
                'folder_id': self.db.scalar("SELECT folder_id FROM pkm_document_organization WHERE document_id=?", (document_id,), None),
                'tag_ids': [r[0] for r in self.db.query("SELECT tag_id FROM pkm_document_tags WHERE document_id=? ORDER BY tag_id", (document_id,))]}

    def _notes_enabled(self):
        return bool(self.db.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='research_note_catalog'"))

    def _note_members(self,column,identifier):
        if not self._notes_enabled():return []
        if column=='folder_id':return [r[0] for r in self.db.query('SELECT note_id FROM research_note_catalog WHERE folder_id=? ORDER BY note_id',(identifier,))]
        return [r[0] for r in self.db.query('SELECT note_id FROM research_note_tags WHERE tag_id=? ORDER BY note_id',(identifier,))]

    def _snapshot(self, *, folders=(), tags=(), documents=(), notes=()):
        result = {'folders': {}, 'tags': {}, 'documents': {}}
        for identifier in folders:
            row = self.db.query_one("SELECT * FROM pkm_folders WHERE id=?", (identifier,))
            value = dict(row) if row else None
            if value is not None:
                value['children'] = [r[0] for r in self.db.query("SELECT id FROM pkm_folders WHERE parent_id=? ORDER BY id", (identifier,))]
                if value.get('course_id',1) is None:value.pop('course_id')
                value['documents'] = [r[0] for r in self.db.query("SELECT document_id FROM pkm_document_organization WHERE folder_id=? ORDER BY document_id", (identifier,))]
                if self._notes_enabled():value['notes']=self._note_members('folder_id',identifier)
            result['folders'][str(identifier)] = value
        for identifier in tags:
            row = self.db.query_one("SELECT * FROM pkm_tags WHERE id=?", (identifier,))
            value = dict(row) if row else None
            if value is not None:
                value['documents'] = [r[0] for r in self.db.query("SELECT document_id FROM pkm_document_tags WHERE tag_id=? ORDER BY document_id", (identifier,))]
                if self._notes_enabled():value['notes']=self._note_members('tag_id',identifier)
            result['tags'][str(identifier)] = value
        for identifier in documents:
            result['documents'][str(identifier)] = self.document_state(identifier)
        if notes:
            result['notes']={}
            for nid in notes:
                row=self.db.query_one('SELECT * FROM research_note_catalog WHERE note_id=?',(nid,))
                if row is None:raise OrganizationError('关联笔记已不存在，不能覆盖。')
                result['notes'][nid]={**dict(row),'tag_ids':[r[0] for r in self.db.query('SELECT tag_id FROM research_note_tags WHERE note_id=? ORDER BY tag_id',(nid,))]}
        return result

    def _record(self, kind, before, after):
        if before == after:
            return None
        identifier = uuid4().hex
        self.db.conn.execute("INSERT INTO pkm_operations VALUES(?,?,?,?,?,NULL)",
            (identifier, kind, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), _now()))
        return identifier

    def _entity(self, kind, name, *, identifier=None, parent_id=None):
        name, key = _name(name)
        table = 'pkm_folders' if kind == 'folder' else 'pkm_tags'
        with _transaction(self.db) as conn:
            if identifier is not None:
                self._require(table, identifier)
                scope = {('folders' if kind == 'folder' else 'tags'): [identifier]}
                before = self._snapshot(**scope)
                conn.execute(f"UPDATE {table} SET name=?,name_key=? WHERE id=?", (name, key, identifier))
            else:
                if kind == 'folder':
                    if parent_id is not None:
                        self._require(table, parent_id)
                    parent=self._require(table,parent_id) if parent_id is not None else None
                    if parent is not None and 'course_id' in parent.keys() and parent['course_id'] is not None:
                        identifier=conn.execute('INSERT INTO pkm_folders(parent_id,name,name_key,course_id) VALUES(?,?,?,?)',(parent_id,name,key,parent['course_id'])).lastrowid
                    else:
                        identifier=conn.execute('INSERT INTO pkm_folders(parent_id,name,name_key) VALUES(?,?,?)',(parent_id,name,key)).lastrowid
                else:
                    identifier = conn.execute("INSERT INTO pkm_tags(name,name_key) VALUES(?,?)", (name, key)).lastrowid
                scope = {('folders' if kind == 'folder' else 'tags'): [identifier]}
                before = {'folders': {}, 'tags': {}, 'documents': {}}
                before[next(iter(scope))][str(identifier)] = None
            self._record(f"{'rename' if before[next(iter(scope))][str(identifier)] else 'create'}_{kind}", before, self._snapshot(**scope))
        return identifier

    def create_folder(self, name, parent_id=None):
        return self._entity('folder', name, parent_id=parent_id)

    def rename_folder(self, folder_id, name):
        return self._entity('folder', name, identifier=folder_id)

    def create_tag(self, name):
        return self._entity('tag', name)

    def rename_tag(self, tag_id, name):
        return self._entity('tag', name, identifier=tag_id)

    def delete_folder(self, folder_id):
        """Promote immediate children/documents to parent; never delete documents."""
        with _transaction(self.db) as conn:
            folder = self._require('pkm_folders', folder_id)
            child_ids = [r[0] for r in conn.execute("SELECT id FROM pkm_folders WHERE parent_id=?", (folder_id,))]
            doc_ids = [r[0] for r in conn.execute("SELECT document_id FROM pkm_document_organization WHERE folder_id=?", (folder_id,))]
            scope = {'folders': [folder_id, *child_ids], 'documents': doc_ids}
            notes=self._note_members('folder_id',folder_id)
            if notes:scope['notes']=notes
            before = self._snapshot(**scope)
            if notes:conn.execute('UPDATE research_note_catalog SET folder_id=?,organization_revision=organization_revision+1,updated_at=? WHERE folder_id=?',(folder['parent_id'],_now(),folder_id))
            conn.execute("UPDATE pkm_folders SET parent_id=? WHERE parent_id=?", (folder['parent_id'], folder_id))
            conn.execute("UPDATE pkm_document_organization SET folder_id=? WHERE folder_id=?", (folder['parent_id'], folder_id))
            conn.execute("DELETE FROM pkm_folders WHERE id=?", (folder_id,))
            return self._record('delete_folder', before, self._snapshot(**scope))

    def delete_tag(self, tag_id):
        with _transaction(self.db) as conn:
            self._require('pkm_tags', tag_id)
            doc_ids = [r[0] for r in conn.execute("SELECT document_id FROM pkm_document_tags WHERE tag_id=?", (tag_id,))]
            scope = {'tags': [tag_id], 'documents': doc_ids}
            notes=self._note_members('tag_id',tag_id)
            if notes:scope['notes']=notes
            before = self._snapshot(**scope)
            if notes:
                conn.executemany('UPDATE research_note_catalog SET organization_revision=organization_revision+1,updated_at=? WHERE note_id=?',[(_now(),n) for n in notes])
                conn.execute('DELETE FROM research_note_tags WHERE tag_id=?',(tag_id,))
            conn.execute("DELETE FROM pkm_tags WHERE id=?", (tag_id,))
            return self._record('delete_tag', before, self._snapshot(**scope))

    def edit_documents(self, document_ids, *, folder_id=None, move=False, add_tags=(), remove_tags=()):
        ids, add, remove = _ids(document_ids), _ids(add_tags), _ids(remove_tags)
        if not ids or set(add) & set(remove):
            raise OrganizationError("请选择资料；同一标签不能同时添加和移除。")
        with _transaction(self.db) as conn:
            return self.edit_documents_on_connection(conn, ids, folder_id=folder_id, move=move, add_tags=add, remove_tags=remove)

    def edit_documents_on_connection(self, conn, document_ids, *, folder_id=None, move=False, add_tags=(), remove_tags=()):
        """Compose in a caller-owned transaction; never commit or open a nested one."""
        self._check_connection(conn)
        ids, add, remove = _ids(document_ids), _ids(add_tags), _ids(remove_tags)
        if not ids or set(add) & set(remove):
            raise OrganizationError("请选择资料；同一标签不能同时添加和移除。")
        if move and folder_id is not None:
            target=self._require('pkm_folders', folder_id)
            if 'course_id' in target.keys() and target['course_id'] is not None:
                for identifier in ids:
                    if self.db.scalar('SELECT course_id FROM documents WHERE id=?',(identifier,),None)!=target['course_id']:
                        raise OrganizationError('不能把其他空间的资料移入当前空间文件夹。')
        for tag_id in add + remove:
            self._require('pkm_tags', tag_id)
        before = self._snapshot(documents=ids)
        for identifier in ids:
            if move:
                conn.execute("""INSERT INTO pkm_document_organization VALUES(?,?)
                    ON CONFLICT(document_id) DO UPDATE SET folder_id=excluded.folder_id""", (identifier, folder_id))
            for tag_id in add:
                conn.execute("INSERT OR IGNORE INTO pkm_document_tags VALUES(?,?)", (identifier, tag_id))
            for tag_id in remove:
                conn.execute("DELETE FROM pkm_document_tags WHERE document_id=? AND tag_id=?", (identifier, tag_id))
        return self._record('edit_documents', before, self._snapshot(documents=ids))

    def _check_connection(self, conn):
        if conn is not self.db.conn or not conn.in_transaction:
            raise OrganizationError('需要本仓储连接内的活动事务。')

    @contextmanager
    def _active_connection(self, conn):
        self._check_connection(conn)
        yield conn

    def create_folder_on_connection(self, conn, name, parent_id=None, *, course_id=None):
        self._check_connection(conn)
        name,key=_name(name)
        from luojia.space_folders import SpaceFolders
        sf=SpaceFolders(self.db)
        if sf.available() and course_id is not None:
            sf.require_space(course_id)
            if parent_id is not None:sf.require_folder(course_id,parent_id)
            identifier=conn.execute('INSERT INTO pkm_folders(parent_id,name,name_key,course_id) VALUES(?,?,?,?)',(parent_id,name,key,course_id)).lastrowid
        else:
            if parent_id is not None:self._require('pkm_folders',parent_id)
            identifier=conn.execute('INSERT INTO pkm_folders(parent_id,name,name_key) VALUES(?,?,?)',(parent_id,name,key)).lastrowid
        before={'folders':{str(identifier):None},'tags':{},'documents':{}}
        return identifier,self._record('create_folder',before,self._snapshot(folders=[identifier]))

    def create_tag_on_connection(self, conn, name):
        """Explicit user acceptance only; log tag creation in the same transaction."""
        self._check_connection(conn)
        name, key = _name(name)
        identifier = conn.execute('INSERT INTO pkm_tags(name,name_key) VALUES(?,?)', (name, key)).lastrowid
        before = {'folders': {}, 'tags': {str(identifier): None}, 'documents': {}}
        operation = self._record('create_tag', before, self._snapshot(tags=[identifier]))
        return identifier, operation

    def operations(self, limit=20, *, course_id=None):
        """最近的组织操作。

        ``course_id`` 给了就只返回**影响这个空间**的操作：撤销是按操作快照
        整批还原的，把别的空间的移动列在同一个列表里，用户很容易点错一条，
        结果改掉的是另一门课的资料归属。判定看 ``after_json`` 里涉及的对象
        属于哪个空间——资料、文件夹、笔记三者任一命中即可。
        """
        sql = "SELECT * FROM pkm_operations"
        params: list = []
        if course_id is not None:
            sql += """
            WHERE EXISTS (SELECT 1 FROM json_each(pkm_operations.after_json,'$.documents') d
                            JOIN documents doc ON doc.id=CAST(d.key AS INTEGER)
                           WHERE doc.course_id=?)
               OR EXISTS (SELECT 1 FROM json_each(pkm_operations.after_json,'$.folders') f
                           WHERE CAST(json_extract(f.value,'$.course_id') AS INTEGER)=?)
               OR EXISTS (SELECT 1 FROM json_each(pkm_operations.after_json,'$.notes') n
                           WHERE CAST(json_extract(n.value,'$.course_id') AS INTEGER)=?)
            """
            params = [int(course_id)] * 3
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in self.db.query(sql, tuple(params))]

    def undo(self, operation_id, *, _conn=None):
        """Compare-and-restore affected metadata only, or fail atomically."""
        with (_transaction(self.db) if _conn is None else self._active_connection(_conn)) as conn:
            row = self.db.query_one("SELECT * FROM pkm_operations WHERE operation_id=?", (operation_id,))
            if row is None or row['undone_at']:
                raise OrganizationError("该操作不存在或已撤销。")
            before, after = json.loads(row['before_json']), json.loads(row['after_json'])
            scope = {key: [int(i) for i in after[key]] for key in ('folders', 'tags', 'documents')}
            if after.get('notes'):scope['notes']=list(after['notes'])
            if self._snapshot(**scope) != after:
                raise OrganizationError("相关资料或归属已有后续修改，不能覆盖；请先撤销后续操作。")
            pending = {int(k): v for k, v in before['folders'].items() if v is not None}
            while pending:
                available = [k for k, v in pending.items() if v['parent_id'] is None or v['parent_id'] not in pending]
                if not available:
                    raise OrganizationError("无法恢复文件夹层级。")
                for identifier in available:
                    value = pending.pop(identifier)
                    if any(r[1]=='course_id' for r in self.db.query('PRAGMA table_info(pkm_folders)')):
                        conn.execute("INSERT INTO pkm_folders(id,parent_id,name,name_key,course_id) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET parent_id=excluded.parent_id,name=excluded.name,name_key=excluded.name_key,course_id=excluded.course_id",(identifier,value['parent_id'],value['name'],value['name_key'],value.get('course_id')))
                    else:
                        conn.execute("INSERT INTO pkm_folders(id,parent_id,name,name_key) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET parent_id=excluded.parent_id,name=excluded.name,name_key=excluded.name_key",(identifier,value['parent_id'],value['name'],value['name_key']))
            for key, value in before['tags'].items():
                if value is not None:
                    conn.execute("""INSERT INTO pkm_tags VALUES(?,?,?) ON CONFLICT(id) DO UPDATE
                        SET name=excluded.name,name_key=excluded.name_key""", (int(key), value['name'], value['name_key']))
            for key, value in before['documents'].items():
                identifier = int(key)
                conn.execute("""INSERT INTO pkm_document_organization VALUES(?,?) ON CONFLICT(document_id)
                    DO UPDATE SET folder_id=excluded.folder_id""", (identifier, value['folder_id']))
                conn.execute("DELETE FROM pkm_document_tags WHERE document_id=?", (identifier,))
                conn.executemany("INSERT INTO pkm_document_tags VALUES(?,?)", [(identifier, t) for t in value['tag_ids']])
            for nid,value in before.get('notes',{}).items():
                # Preserve content identity and timestamps; undo is itself a new organization change.
                conn.execute('UPDATE research_note_catalog SET course_id=?,folder_id=?,organization_revision=organization_revision+1,updated_at=? WHERE note_id=?',(value['course_id'],value['folder_id'],_now(),nid))
                conn.execute('DELETE FROM research_note_tags WHERE note_id=?',(nid,))
                conn.executemany('INSERT INTO research_note_tags VALUES(?,?)',[(nid,t) for t in value['tag_ids']])
            # Delete created entities last, after restoring their dependent metadata.
            for key, value in before['folders'].items():
                if value is None:
                    conn.execute("DELETE FROM pkm_folders WHERE id=?", (int(key),))
            for key, value in before['tags'].items():
                if value is None:
                    conn.execute("DELETE FROM pkm_tags WHERE id=?", (int(key),))
            conn.execute("UPDATE pkm_operations SET undone_at=? WHERE operation_id=?", (_now(), operation_id))

    def list_documents(self, *, query='', folder_id=None, unfiled=False, tag_ids=(), file_type='',
                       course_id=None, include_descendants=False, limit=100, offset=0,document_ids=None):
        """SQL metadata filters; selected tags mean ALL. Returns (page,total)."""
        if type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or offset < 0:
            raise OrganizationError("分页参数无效。")
        tags = _ids(tag_ids)
        if folder_id is not None and unfiled:
            raise OrganizationError("不能同时选择文件夹和未归档。")
        where, params = [], []
        if document_ids is not None:
            if not isinstance(document_ids,(list,tuple)) or len(document_ids)>2000 or any(type(i) is not int or i<=0 for i in document_ids):raise OrganizationError('文档范围无效。')
            selected=list(dict.fromkeys(document_ids))
            if selected:
                where.append('d.id IN ('+','.join('?' for _ in selected)+')');params.extend(selected)
            else:where.append('0')
        if query:
            literal = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            where.append("d.filename LIKE ? ESCAPE '\\'")
            params.append('%' + literal + '%')
        if unfiled:
            where.append('o.folder_id IS NULL')
        elif folder_id is not None:
            self._require('pkm_folders', folder_id)
            folders = [folder_id]
            if include_descendants:
                children = {}
                for f in self.folder_tree():
                    children.setdefault(f['parent_id'], []).append(f['id'])
                for identifier in folders:
                    folders.extend(children.get(identifier, []))
            where.append('o.folder_id IN (' + ','.join('?' for _ in folders) + ')')
            params.extend(folders)
        for tag in tags:
            where.append('EXISTS(SELECT 1 FROM pkm_document_tags dt WHERE dt.document_id=d.id AND dt.tag_id=?)')
            params.append(tag)
        if file_type:
            where.append('lower(d.file_type)=?')
            params.append(file_type.lower())
        if course_id is not None:
            where.append('d.course_id=?')
            params.append(course_id)
        sql = """FROM documents d JOIN courses c ON c.id=d.course_id
            LEFT JOIN pkm_document_organization o ON o.document_id=d.id
            LEFT JOIN pkm_folders f ON f.id=o.folder_id"""
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        total = self.db.scalar('SELECT COUNT(*) ' + sql, params)
        rows = [dict(r) for r in self.db.query('SELECT d.*,c.name course_name,o.folder_id,f.name folder_name ' + sql +
            ' ORDER BY d.created_at DESC,d.id DESC LIMIT ? OFFSET ?', [*params, limit, offset])]
        for row in rows:
            row['tags'] = [dict(r) for r in self.db.query("""SELECT t.id,t.name FROM pkm_tags t
                JOIN pkm_document_tags dt ON dt.tag_id=t.id WHERE dt.document_id=? ORDER BY t.name_key,t.id""", (row['id'],))]
        return rows, int(total)
