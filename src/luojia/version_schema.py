"""Explicitly installed prototype schema; never installed by application startup."""

STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS vector_builds (
      build_id TEXT PRIMARY KEY REFERENCES index_builds(build_id) ON DELETE RESTRICT,
      vector_status TEXT NOT NULL CHECK(vector_status IN ('not_started','building','validating','verified','failed')),
      space_json TEXT NOT NULL, space_hash TEXT NOT NULL,
      store_identity TEXT NOT NULL, vector_collection TEXT NOT NULL UNIQUE,
      expected_count INTEGER NOT NULL DEFAULT 0 CHECK(expected_count>=0),
      manifest_hash TEXT, verified_hash TEXT,
      created_at TEXT NOT NULL, finished_at TEXT,
      error_code TEXT NOT NULL DEFAULT '', error_message TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS idx_vector_status ON vector_builds(vector_status)",
    """CREATE TABLE IF NOT EXISTS vector_records (
      build_id TEXT NOT NULL REFERENCES vector_builds(build_id) ON DELETE RESTRICT,
      vector_id TEXT NOT NULL, segment_id TEXT NOT NULL, content_hash TEXT NOT NULL,
      spans_hash TEXT NOT NULL, embedding_hash TEXT NOT NULL, embedding_json TEXT NOT NULL,
      PRIMARY KEY(build_id,vector_id), UNIQUE(build_id,segment_id),
      FOREIGN KEY(build_id,segment_id) REFERENCES source_segments(build_id,segment_id) ON DELETE RESTRICT)""",
    """CREATE TABLE IF NOT EXISTS active_index_versions (
      document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE RESTRICT,
      build_id TEXT NOT NULL UNIQUE REFERENCES vector_builds(build_id) ON DELETE RESTRICT,
      revision INTEGER NOT NULL CHECK(revision>0), updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS index_publications (
      event_id INTEGER PRIMARY KEY AUTOINCREMENT,
      document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
      previous_build_id TEXT REFERENCES vector_builds(build_id) ON DELETE RESTRICT,
      build_id TEXT NOT NULL REFERENCES vector_builds(build_id) ON DELETE RESTRICT,
      operation TEXT NOT NULL CHECK(operation IN ('publish','rollback')),
      actor TEXT NOT NULL, reason TEXT NOT NULL, verified_hash TEXT NOT NULL, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_publications_document ON index_publications(document_id,event_id)",
    """CREATE TABLE IF NOT EXISTS document_lifecycle (
      document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE RESTRICT,
      archived_at TEXT NOT NULL, reason TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS vector_identity_immutable
      BEFORE UPDATE OF build_id,space_json,space_hash,store_identity,vector_collection,created_at ON vector_builds
      BEGIN SELECT RAISE(ABORT,'immutable vector identity'); END""",
    """CREATE TRIGGER IF NOT EXISTS vector_terminal_immutable
      BEFORE UPDATE ON vector_builds WHEN OLD.vector_status IN ('verified','failed')
      BEGIN SELECT RAISE(ABORT,'immutable terminal vector build'); END""",
    """CREATE TRIGGER IF NOT EXISTS vector_state_transition BEFORE UPDATE OF vector_status ON vector_builds
      WHEN NOT ((OLD.vector_status='not_started' AND NEW.vector_status IN ('building','failed'))
        OR (OLD.vector_status='building' AND NEW.vector_status IN ('validating','failed'))
        OR (OLD.vector_status='validating' AND NEW.vector_status IN ('verified','failed')))
      BEGIN SELECT RAISE(ABORT,'illegal vector transition'); END""",
    """CREATE TRIGGER IF NOT EXISTS vector_verified_proof BEFORE UPDATE OF vector_status ON vector_builds
      WHEN NEW.vector_status='verified' AND (NEW.manifest_hash IS NULL OR NEW.verified_hash IS NULL
        OR NEW.manifest_hash!=NEW.verified_hash OR NEW.finished_at IS NULL)
      BEGIN SELECT RAISE(ABORT,'vector verification proof required'); END""",
    """CREATE TRIGGER IF NOT EXISTS active_version_insert_check BEFORE INSERT ON active_index_versions
      WHEN NOT EXISTS (SELECT 1 FROM vector_builds v JOIN index_builds b ON b.build_id=v.build_id
        WHERE v.build_id=NEW.build_id AND b.document_id=NEW.document_id
          AND b.build_status='ready' AND v.vector_status='verified')
      BEGIN SELECT RAISE(ABORT,'active version document or verification mismatch'); END""",
    """CREATE TRIGGER IF NOT EXISTS active_version_update_check BEFORE UPDATE ON active_index_versions
      WHEN NOT EXISTS (SELECT 1 FROM vector_builds v JOIN index_builds b ON b.build_id=v.build_id
        WHERE v.build_id=NEW.build_id AND b.document_id=NEW.document_id
          AND b.build_status='ready' AND v.vector_status='verified')
      BEGIN SELECT RAISE(ABORT,'active version document or verification mismatch'); END""",
    """CREATE TRIGGER IF NOT EXISTS publication_update_forbidden BEFORE UPDATE ON index_publications
      BEGIN SELECT RAISE(ABORT,'publication audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS publication_delete_forbidden BEFORE DELETE ON index_publications
      BEGIN SELECT RAISE(ABORT,'publication audit is append-only'); END""",
)


def ensure_version_schema(db) -> None:
    """Explicit, additive, transactional install, preserving source schema version 8."""
    if db.conn.in_transaction:
        raise ValueError("version schema installation requires its own transaction")
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for sql in STATEMENTS:
            conn.execute(sql)
        conn.execute("""INSERT INTO app_settings(key,value,updated_at) VALUES('vector_schema_version','1',datetime('now'))
          ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""")
