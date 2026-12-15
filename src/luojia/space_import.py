"""Local, explicit target import; preserve directory ancestry without embedding."""
from pathlib import PurePosixPath
import hashlib
from luojia.local_import import LocalImport
from luojia.space_folders import SpaceFolders
from luojia.organization import _name


def relative_parts(value):
    if not isinstance(value,str) or not value or '\\' in value or ':' in value or value.startswith('/'):
        raise ValueError('文件相对路径无效。')
    parts=value.split('/')
    if any(p in ('','.','..') for p in parts):raise ValueError('文件相对路径无效。')
    return parts


class SpaceImport:
    def __init__(self,db):self.db=db;self.local=LocalImport(db);self.folders=SpaceFolders(db)

    def preview(self,space_id,files,*,mode='root',folder_id=None):
        self.folders.require_space(space_id)
        if mode not in ('root','folder','hierarchy'):raise ValueError('导入方式无效。')
        if mode=='folder':self.folders.require_folder(space_id,folder_id)
        if mode=='hierarchy' and not self.folders.available():raise ValueError('空间目录结构尚未启用，当前只支持导入空间根目录。')
        if not files or len(files)>500:raise ValueError('每批请选择1至500个文件。')
        if sum(len(data) for _,data in files if isinstance(data,bytes))>self.local.MAX_BATCH_BYTES:raise ValueError('每批总大小不能超过200MB。')
        valid=[];errors=[]
        for name,data in files:
            try:
                parts=relative_parts(name);self.local._validate(parts[-1],data)
                for part in parts[:-1]:_name(part)
                valid.append(dict(path=name,size=len(data),hash=hashlib.sha256(data).hexdigest()))
            except ValueError as exc:errors.append(dict(path=name,reason=str(exc)))
        return dict(space_id=space_id,mode=mode,folder_id=folder_id,selected=len(files),expected=len(valid),bytes=sum(x['size'] for x in valid),files=valid,errors=errors)

    def execute(self,plan,files,*,confirmed=False):
        if confirmed is not True:raise ValueError('请先确认导入目标。')
        current=self.preview(plan['space_id'],files,mode=plan['mode'],folder_id=plan['folder_id'])
        if current!=plan:raise ValueError('文件或归属发生变化，请重新预览。')
        receipt=dict(space_id=plan['space_id'],added=0,skipped=0,failed=len(plan['errors']),errors=list(plan['errors']),items=[])
        allowed={v['path'] for v in plan['files']};cache={}
        for name,data in files:
            if name not in allowed:continue
            target=plan['folder_id'] if plan['mode']=='folder' else None
            try:
                parts=relative_parts(name)
                if plan['mode']=='hierarchy':
                    for depth,part in enumerate(parts[:-1]):
                        key=tuple(parts[:depth+1])
                        if key not in cache:
                            row=self.db.query_one('SELECT id FROM pkm_folders WHERE course_id=? AND parent_id IS ? AND name_key=?',(plan['space_id'],target,part.strip().casefold()))
                            cache[key]=row[0] if row else self.folders.create(plan['space_id'],part,target)
                        target=cache[key]
                identifier,reused=self.local.save(parts[-1],data,course_id=plan['space_id'],folder_id=target,enforce_target=True)
                receipt['skipped' if reused else 'added']+=1
                receipt['items'].append(dict(document_id=identifier,path=name,folder_id=target,reused=reused))
            except (ValueError,OSError) as exc:
                receipt['failed']+=1;receipt['errors'].append(dict(path=name,reason=str(exc)))
            except Exception:
                receipt['failed']+=1;receipt['errors'].append(dict(path=name,reason='保存失败；已完成资料保留，请核对目标空间后重试。'))
        return receipt
