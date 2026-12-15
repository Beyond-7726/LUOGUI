"""Explicit, additive knowledge-note schema upgrade. No source or vector changes."""
from luojia.saved_searches import SavedSearches

DDL = (
    '''CREATE TABLE research_note_catalog(
 note_id TEXT PRIMARY KEY NOT NULL,
 anchor_revision_id TEXT NOT NULL UNIQUE REFERENCES research_note_versions(revision_id) ON DELETE RESTRICT,
 canonical_answer_id INTEGER UNIQUE,
 canonical_answer_hash TEXT,
 course_id INTEGER REFERENCES courses(id) ON DELETE RESTRICT,
 folder_id INTEGER REFERENCES pkm_folders(id) ON DELETE RESTRICT,
 organization_revision INTEGER NOT NULL DEFAULT 0 CHECK(typeof(organization_revision)='integer' AND organization_revision>=0),
 created_at TEXT NOT NULL CHECK(length(created_at)>0),updated_at TEXT NOT NULL CHECK(length(updated_at)>0),
 CHECK((canonical_answer_id IS NULL AND canonical_answer_hash IS NULL) OR
 (typeof(canonical_answer_id)='integer' AND canonical_answer_id>0 AND canonical_answer_hash IS NOT NULL
 AND length(canonical_answer_hash)=64 AND canonical_answer_hash NOT GLOB '*[^0-9a-f]*'))
)''',
    '''CREATE TABLE research_note_tags(
 note_id TEXT NOT NULL REFERENCES research_note_catalog(note_id) ON DELETE RESTRICT,
 tag_id INTEGER NOT NULL REFERENCES pkm_tags(id) ON DELETE RESTRICT,
 PRIMARY KEY(note_id,tag_id))''',
    '''CREATE INDEX research_note_location ON research_note_catalog(course_id,folder_id,note_id)''',
    '''CREATE INDEX research_note_updated ON research_note_catalog(updated_at,note_id)''',
    '''CREATE INDEX research_note_tag_lookup ON research_note_tags(tag_id,note_id)''',
)

def install(db):
    with SavedSearches(db)._tx() as conn:
        marker=db.get_setting('knowledge_notes_schema_version')
        if marker not in ('', '2'):raise ValueError('笔记数据版本不受支持。')
        names=('research_note_catalog','research_note_tags','research_note_location','research_note_updated','research_note_tag_lookup')
        exists=[conn.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone() for name in names]
        if any(exists):
            if not all(exists) or any(' '.join(row[0].split())!=' '.join(sql.split()) for row,sql in zip(exists,DDL)):
                raise ValueError('笔记结构不完整或不兼容，请先恢复备份。')
        else:
            for sql in DDL:conn.execute(sql)
        from luojia.research_notes import ResearchNotes
        repo=ResearchNotes(db)
        # Preserve old immutable payloads; register identities without rewriting history.
        for row in conn.execute('SELECT * FROM research_note_versions WHERE revision=1 ORDER BY created_at,note_id').fetchall():
            nid=row['note_id']
            if conn.execute('SELECT 1 FROM research_note_catalog WHERE note_id=?',(nid,)).fetchone():continue
            first=repo._decode(row);latest=repo.get(nid);s=first['payload']['snapshot']
            aid=s['message_id'] if s else None
            if aid:
                primary=conn.execute('SELECT canonical_answer_hash FROM research_note_catalog WHERE canonical_answer_id=?',(aid,)).fetchone()
                if primary:
                    if primary[0]!=repo.fingerprint(s):raise ValueError('历史笔记存在同一回答的来源冲突，未升级；请先核查备份。')
                    aid=None
            conn.execute('INSERT INTO research_note_catalog VALUES(?,?,?,?,?,?,?,?,?)',
                (nid,row['revision_id'],aid,repo.fingerprint(s) if aid else None,None,None,0,row['created_at'],latest['payload']['created_at']))
        stamp=repo._now()
        conn.execute("INSERT INTO app_settings VALUES('knowledge_notes_schema_version','2',?) ON CONFLICT(key) DO UPDATE SET value='2',updated_at=excluded.updated_at",(stamp,))
