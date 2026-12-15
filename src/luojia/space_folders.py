"""Explicitly installed folder ownership; never migrate historical memberships."""
import sqlite3
from uuid import uuid4
from luojia.organization import OrganizationRepository, OrganizationError, _name, _transaction, _now

BACKUP_KEY = 'space_folders_backup'


class SpaceFolders:
    def __init__(self, db): self.db=db

    def available(self):
        return any(r[1]=='course_id' for r in self.db.query('PRAGMA table_info(pkm_folders)'))

    def status(self):
        """给界面用的只读状态：是否已启用、历史文件夹/归属各多少、上次备份在哪。

        单独抽出来是为了让审批页在**不动数据**的前提下把影响范围说清楚。
        """
        rows=self.db.scalar('SELECT COUNT(*) FROM pkm_folders') if self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='pkm_folders'",(),None) else 0
        memberships=self.db.scalar('SELECT COUNT(*) FROM pkm_document_organization') if self.db.scalar("SELECT 1 FROM sqlite_master WHERE name='pkm_document_organization'",(),None) else 0
        shared=0
        if self.available():
            shared=self.db.scalar('SELECT COUNT(*) FROM pkm_folders WHERE course_id IS NULL')
        return dict(available=self.available(),folders=rows,memberships=memberships,
                    shared_folders=shared,backup=self.db.get_setting(BACKUP_KEY,'') or None)

    def backup(self):
        """迁移前整库备份。

        用 sqlite3 的在线备份 API 而不是复制文件：WAL 模式下直接 copy 可能拿到
        缺 -wal 的半截库，备份出来打不开。
        连接必须显式 close —— ``with sqlite3.connect()`` 只是事务上下文，
        不会关连接，Windows 上会一直占着备份文件导致后续删不掉。
        """
        directory=self.db.path.parent/'backups';directory.mkdir(exist_ok=True)
        path=directory/('before-space-folders-'+uuid4().hex+'.sqlite')
        target=sqlite3.connect(path)
        try:self.db.conn.backup(target)
        finally:target.close()
        return path

    def install(self, *, confirmed=False):
        # No startup hook. Real database activation requires separate approval.
        if confirmed is not True: raise OrganizationError('空间目录结构需要单独审批。')
        # 幂等：已启用时直接返回上次备份，不重复 ALTER（重复 ALTER 会因列已存在而失败）。
        if self.available(): return self.db.get_setting(BACKUP_KEY,'') or None
        before=(self.db.scalar('SELECT COUNT(*) FROM pkm_folders'),
                self.db.scalar('SELECT COUNT(*) FROM pkm_document_organization'))
        backup=self.backup()
        with _transaction(self.db) as conn:
            conn.execute('ALTER TABLE pkm_folders ADD COLUMN course_id INTEGER REFERENCES courses(id) ON DELETE RESTRICT')
            # 历史行 course_id 全为 NULL，COALESCE(NULL,0)=0；新索引的首段因此恒为 0，
            # 与原索引 (COALESCE(parent_id,0), name_key) 的唯一性判定完全一致，
            # 不会因为「同名文件夹分属不同空间」这个新能力而让历史数据冲突。
            conn.execute('DROP INDEX pkm_folder_name')
            conn.execute('CREATE UNIQUE INDEX pkm_folder_name ON pkm_folders(COALESCE(course_id,0),COALESCE(parent_id,0),name_key)')
            after=(conn.execute('SELECT COUNT(*) FROM pkm_folders').fetchone()[0],
                   conn.execute('SELECT COUNT(*) FROM pkm_document_organization').fetchone()[0])
            if after!=before: raise OrganizationError('启用后文件夹或归属数量发生变化，已回滚；原数据未改动。')
        self.db.set_setting(BACKUP_KEY,str(backup))
        return str(backup)

    def require_space(self, space_id):
        if type(space_id) is not int or not self.db.scalar('SELECT 1 FROM courses WHERE id=?',(space_id,),None):
            raise OrganizationError('请选择有效资料空间。')

    def require_folder(self, space_id, folder_id):
        self.require_space(space_id)
        if not self.available() or type(folder_id) is not int or not self.db.scalar('SELECT 1 FROM pkm_folders WHERE course_id=? AND id=?',(space_id,folder_id),None):
            raise OrganizationError('目标文件夹不属于当前空间；历史共享目录需另行确认归属。')

    def folders(self, space_id):
        self.require_space(space_id)
        if not self.available():return []
        ids={r[0] for r in self.db.query('SELECT id FROM pkm_folders WHERE course_id=?',(space_id,))}
        return [f for f in OrganizationRepository(self.db).folder_tree() if f['id'] in ids]

    def create(self, space_id, name, parent_id=None):
        self.require_space(space_id)
        if not self.available():raise OrganizationError('空间目录结构尚未审批启用。')
        if parent_id is not None:self.require_folder(space_id,parent_id)
        name,key=_name(name)
        with _transaction(self.db) as conn:
            # Existing global sibling names must never be silently claimed.
            fid=conn.execute('INSERT INTO pkm_folders(parent_id,name,name_key,course_id) VALUES(?,?,?,?)',(parent_id,name,key,space_id)).lastrowid
            org=OrganizationRepository(self.db)
            org._record('create_folder',{'folders':{str(fid):None},'tags':{},'documents':{}},org._snapshot(folders=[fid]))
        return fid

    def move_documents(self, space_id, ids, folder_id=None):
        self.require_space(space_id)
        if folder_id is not None:self.require_folder(space_id,folder_id)
        if not ids or len(ids)>500 or any(type(i) is not int for i in ids):raise OrganizationError('每次移动1至500份资料。')
        # Recheck in the same transaction as the write, not only in the UI.
        with _transaction(self.db) as conn:
            for i in ids:
                if not conn.execute('SELECT 1 FROM documents WHERE id=? AND course_id=?',(i,space_id)).fetchone():
                    raise OrganizationError('所选资料不全属于当前空间。')
            return OrganizationRepository(self.db).edit_documents_on_connection(conn,ids,move=True,folder_id=folder_id)
