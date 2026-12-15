"""Save ordinary files locally, without parsing, embedding or model access."""
from datetime import datetime,timezone
import hashlib,json,unicodedata
from pathlib import Path
from luojia.config import UPLOAD_EXTENSIONS
from luojia.document_open import managed_root,resolve_document


class LocalImport:
    MAX_FILES=50
    MAX_BYTES=50*1024*1024
    MAX_BATCH_BYTES=200*1024*1024
    INBOX_KEY='local_import.inbox'
    RECEIPT_KEY='local_import.latest'

    def __init__(self,db):self.db=db

    def _validate(self,name,data,*,max_bytes=None):
        if not isinstance(name,str) or not name.strip() or len(name)>240 or any(c in name for c in '/\\') or any(unicodedata.category(c).startswith('C') for c in name):raise ValueError('文件名无效。')
        if Path(name).suffix.lower() not in UPLOAD_EXTENSIONS:raise ValueError('不支持这种文件类型。')
        if type(data) is not bytes or not data:raise ValueError('文件内容为空。')
        limit=self.MAX_BYTES if max_bytes is None else max_bytes
        if len(data)>limit:raise ValueError('这份文件超过'+str(limit//(1024*1024))+'MB，请先拆分。')

    def _inbox(self,conn,stamp):
        row=conn.execute('SELECT value FROM app_settings WHERE key=?',(self.INBOX_KEY,)).fetchone()
        if row and row[0].isascii() and row[0].isdigit():
            existing=conn.execute('SELECT id FROM courses WHERE id=?',(int(row[0]),)).fetchone()
            if existing:return existing[0]
        row=conn.execute("SELECT id FROM courses WHERE name='收件箱'").fetchone()
        identifier=row[0] if row else conn.execute('INSERT INTO courses(name,description,color,icon,created_at,updated_at) VALUES(?,?,?,?,?,?)',('收件箱','导入的资料可交给AI建议分类。','#10B981','📥',stamp,stamp)).lastrowid
        conn.execute('INSERT OR REPLACE INTO app_settings VALUES(?,?,?)',(self.INBOX_KEY,str(identifier),stamp))
        return identifier

    def save(self,name,data,*,course_id=None,max_bytes=None,folder_id=None,enforce_target=False):
        """Atomic original save; explicit library uploads reuse the same local path."""
        self._validate(name,data,max_bytes=max_bytes);digest=hashlib.sha256(data).hexdigest();root=managed_root(self.db).resolve();target=None;created=False
        if self.db.conn.in_transaction:raise ValueError('资料库正忙，请稍后导入。')
        try:
            with self.db.transaction() as conn:
                conn.execute('BEGIN IMMEDIATE');stamp=datetime.now(timezone.utc).isoformat()
                if course_id is not None:
                    if type(course_id) is not int or not conn.execute('SELECT 1 FROM courses WHERE id=?',(course_id,)).fetchone():raise ValueError('课程不存在，可能已被删除。')
                    from luojia.repositories import _now
                    stamp=_now()  # Preserve the original library upload timestamp/sort format.
                    course=course_id
                else:course=self._inbox(conn,stamp)
                if folder_id is not None:
                    from luojia.space_folders import SpaceFolders
                    SpaceFolders(self.db).require_folder(course,folder_id)
                old=conn.execute('SELECT id FROM documents WHERE course_id=? AND file_hash=? ORDER BY id LIMIT 1',(course,digest)).fetchone()
                if old:
                    original=resolve_document(old[0],db=self.db)
                    if not original.ok or original.path.stat().st_size!=len(data) or hashlib.sha256(original.path.read_bytes()).hexdigest()!=digest:raise ValueError('已有同内容资料，但原文件缺失或变化，请先在资料库核对。')
                    if enforce_target or folder_id is not None:
                        current=conn.execute('SELECT folder_id FROM pkm_document_organization WHERE document_id=?',(old[0],)).fetchone()
                        if (current[0] if current else None)!=folder_id:raise ValueError('同内容资料已在本空间的其他位置，已跳过；没有自动移动旧文件。')
                    return old[0],True
                stem=Path(name).stem[:60]
                for c in '<>:"|?*':stem=stem.replace(c,'_')
                target=root/str(course)/(digest+'_'+stem+Path(name).suffix.lower())
                target.parent.mkdir(parents=True,exist_ok=True)
                if not target.resolve().is_relative_to(root):raise ValueError('保存位置异常，未导入。')
                try:
                    with target.open('xb') as file:
                        created=True
                        if file.write(data)!=len(data):raise OSError('incomplete_original_write')
                except FileExistsError:
                    if target.stat().st_size!=len(data) or hashlib.sha256(target.read_bytes()).hexdigest()!=digest:raise ValueError('保存位置存在冲突，未覆盖文件。')
                identifier=conn.execute('INSERT INTO documents(course_id,filename,stored_path,file_type,file_size,file_hash,status,created_at) VALUES(?,?,?,?,?,?,?,?)',(course,name,str(target),Path(name).suffix.lower(),len(data),digest,'pending',stamp)).lastrowid
                if folder_id is not None:
                    conn.execute('INSERT INTO pkm_document_organization(document_id,folder_id) VALUES(?,?)',(identifier,folder_id))
                return identifier,False
        except BaseException:
            # Database.transaction handles ordinary exceptions; interruption
            # must also roll back before removing only our uncommitted file.
            self.db.conn.rollback()
            if created and target is not None and target.resolve().is_relative_to(root):target.unlink(missing_ok=True)
            raise

    def import_files(self,files):
        if type(files) not in (list,tuple) or not 1<=len(files)<=self.MAX_FILES:raise ValueError('每次请选择1至50份资料。')
        if sum(len(data) for _,data in files if isinstance(data,bytes))>self.MAX_BATCH_BYTES:raise ValueError('这批资料超过200MB，请分几次导入。')
        result=dict(document_ids=[],added=0,reused=0,errors=[])
        for name,data in files:
            try:
                identifier,reused=self.save(name,data)
                if identifier not in result['document_ids']:result['document_ids'].append(identifier)
                result['reused' if reused else 'added']+=1
            except (ValueError,OSError) as exc:
                result['errors'].append(dict(filename=name,reason=str(exc) if isinstance(exc,ValueError) else '文件未能保存，请稍后重试。'))
            except Exception:
                result['errors'].append(dict(filename=name,reason='保存失败，请稍后重试。'))
        self.db.set_setting(self.RECEIPT_KEY,json.dumps(result,ensure_ascii=False))
        return result

    def latest(self):
        raw=self.db.get_setting(self.RECEIPT_KEY,None)
        if not raw:return None
        try:
            result=json.loads(raw)
            if type(result) is not dict or set(result)!={'document_ids','added','reused','errors'}:return None
            if type(result['document_ids']) is not list or len(result['document_ids'])>self.MAX_FILES or any(type(i) is not int or i<=0 for i in result['document_ids']):return None
            if any(type(result[k]) is not int or result[k]<0 for k in ('added','reused')) or type(result['errors']) is not list:return None
            if any(type(e) is not dict or not isinstance(e.get('reason'),str) or 'filename' not in e for e in result['errors']):return None
            return result
        except (ValueError,TypeError):return None

    def available_ids(self,receipt):
        return [i for i in receipt.get('document_ids',[]) if type(i) is int and self.db.scalar('SELECT 1 FROM documents WHERE id=?',(i,),None)]
