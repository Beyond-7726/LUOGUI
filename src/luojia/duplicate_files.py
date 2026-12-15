"""Read-only raw-byte duplicate audit. No parsing, vector, model or mutation APIs."""
from collections import defaultdict
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import time
import unicodedata

from luojia.document_open import resolve_document, managed_root
from luojia.organization import OrganizationRepository


def _stamp(s):
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def stream_hash(path, *, root, chunk_size=1024*1024, cancelled=lambda:False):
    """Hash every byte on every invocation; metadata is a race check, never a cache key."""
    if type(chunk_size) is not int or not 1<=chunk_size<=8*1024*1024:
        raise ValueError('invalid_chunk_size')
    path,root=Path(path),Path(root).resolve()
    real=path.resolve(strict=True)
    if not real.is_relative_to(root): raise ValueError('unsafe_path')
    initial=real.stat()
    if not stat.S_ISREG(initial.st_mode): raise ValueError('not_regular_file')
    digest,count=sha256(),0
    with real.open('rb') as handle:
        before=os.fstat(handle.fileno())
        # Windows stat(path) and fstat(handle) can expose different ctime semantics.
        # Compare identity/size/mtime across APIs, and full stamps within EACH API.
        if _stamp(initial)[:4]!=_stamp(before)[:4]: raise ValueError('changed_during_read')
        while True:
            if cancelled(): raise InterruptedError('cancelled')
            block=handle.read(chunk_size)
            if not block: break
            count+=len(block); digest.update(block)
        after=os.fstat(handle.fileno())
    # Check both handle and pathname: a replaced file must not inherit a stale result.
    if path.resolve(strict=True)!=real or _stamp(before)!=_stamp(after) or _stamp(initial)!=_stamp(real.stat()) or count!=after.st_size:
        raise ValueError('changed_during_read')
    return digest.hexdigest(),count


_MARKER=re.compile(r'(?i)(?:[\s_.\-（(\[]*(?:v(?:ersion)?\s*\d+(?:\.\d+)*|第?\d+版|修订版|修订|更新版|最新版|20\d{2}(?:[-_.年]?\d{1,2}(?:[-_.月]?\d{1,2}日?)?)?)[\s_.\-）)\]]*)$')


def version_key(filename):
    normalized=unicodedata.normalize('NFC',Path(filename).stem).casefold()
    markers=[];base=normalized
    while match:=_MARKER.search(base):
        markers.append(match.group().strip(' _.-()（）[]')); base=base[:match.start()].strip(' _.-()（）[]')
    return base,tuple(reversed(markers)),Path(filename).suffix.casefold()


class DuplicateAudit:
    def __init__(self, db): self.db=db

    def documents(self, ids=None):
        params=[];where=''
        if ids is not None:
            if not ids:return []
            where=' WHERE d.id IN ('+','.join('?' for _ in ids)+')';params=list(ids)
        paths={f['id']:f['path'] for f in OrganizationRepository(self.db).folder_tree()}
        return [{**dict(r),'folder_path':paths.get(r['folder_id'],'未归档')} for r in self.db.query('''SELECT d.id,d.filename,d.file_type,d.file_size,d.file_hash,d.created_at,
            d.course_id,c.name course_name,o.folder_id FROM documents d JOIN courses c ON c.id=d.course_id
            LEFT JOIN pkm_document_organization o ON o.document_id=d.id'''+where+' ORDER BY d.id',params)]

    def verify(self, row, *, cancelled=lambda:False):
        result={**row,'actual_hash':None,'actual_size':None,'state':'unverified','changed_since_import':False}
        target=resolve_document(row['id'],db=self.db)
        if not target.ok:
            result.update(state=target.state,reason=target.message);return result
        try:
            digest,size=stream_hash(target.path,root=managed_root(self.db),cancelled=cancelled)
            result.update(state='verified',actual_hash=digest,actual_size=size,
                changed_since_import=bool(row['file_hash'] and row['file_hash']!=digest),
                reason='已重新读取原始文件字节。')
        except InterruptedError: raise
        except PermissionError: result.update(state='unreadable',reason='原文件无法读取，可能权限不足或被独占。')
        except FileNotFoundError: result.update(state='missing_file',reason='读取时原文件已不存在。')
        except (OSError,ValueError) as exc:
            result.update(state='unstable' if str(exc)=='changed_during_read' else 'unreadable',reason='路径、文件状态或读取过程发生变化，本次无法核实。')
        return result

    @staticmethod
    def classify(records):
        hashes,names,versions=defaultdict(list),defaultdict(list),defaultdict(list)
        for row in records:
            if row['state']!='verified': continue
            hashes[row['actual_hash']].append(row)
            names[unicodedata.normalize('NFC',row['filename']).casefold()].append(row)
            base,markers,ext=version_key(row['filename'])
            if base: versions[(base,ext)].append((row,markers))
        exact=[{'key':h,'documents':rs,'reason':'原始文件完整字节的SHA-256相同；不是文本Hash、名称或大小推断。'} for h,rs in hashes.items() if len(rs)>1]
        same=[{'key':name,'documents':rs,'reason':'同名，但本次原文件SHA-256至少有两种；不自动认定为版本。'} for name,rs in names.items() if len({r['actual_hash'] for r in rs})>1]
        candidates=[]
        for (base,ext),items in versions.items():
            if len({r['actual_hash'] for r,m in items})>1 and len({r['filename'] for r,m in items})>1 and any(m for r,m in items):
                candidates.append({'key':base+ext,'documents':[r for r,m in items],
                    'reason':'疑似版本：同扩展名，移除明确版本/日期/修订标记后主体名相同。仅为候选；导入时间不证明版本先后。',
                    'markers':{str(r['id']):list(m) for r,m in items}})
        return {'exact':exact,'versions':candidates,'same_name':same,
                'unverified':[r for r in records if r['state']!='verified']}

    def scan(self, *, progress=None, cancelled=lambda:False):
        start=time.perf_counter();documents=self.documents();records=[]
        for i,row in enumerate(documents):
            if cancelled():raise InterruptedError('cancelled')
            records.append(self.verify(row,cancelled=cancelled))
            if progress:progress(i+1,len(documents))
        return {'records':records,'groups':self.classify(records),'elapsed_seconds':time.perf_counter()-start,
            'bytes_read':sum(r['actual_size'] or 0 for r in records),'completed_at':time.time()}

    def reverify_group(self, group):
        """Return current rows and all-files-readable, NOT an equality verdict."""
        ids=[r['id'] for r in group['documents']]
        rows=[self.verify(r) for r in self.documents(ids)]
        return rows, len(rows)==len(ids) and all(r['state']=='verified' for r in rows)
