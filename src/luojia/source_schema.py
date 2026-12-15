"""Additive source-asset schema, installed by Database._migrate.

No module-level connection; individual DDL statements keep creation transactional
(sqlite3.executescript would implicitly commit an existing transaction).
"""

SOURCE_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS index_builds (
        build_id TEXT PRIMARY KEY,
        document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
        document_hash TEXT NOT NULL CHECK(length(document_hash)=64 AND document_hash NOT GLOB '*[^0-9a-f]*'),
        build_status TEXT NOT NULL CHECK(build_status IN ('created','building','validating','ready','failed')),
        index_mode TEXT NOT NULL CHECK(index_mode IN ('standard','ai_assisted')),
        parser_version TEXT NOT NULL CHECK(length(parser_version)>0),
        chunker_version TEXT NOT NULL CHECK(length(chunker_version)>0),
        embedding_model TEXT NOT NULL DEFAULT '',
        embedding_dimension INTEGER CHECK(embedding_dimension IS NULL OR embedding_dimension>0),
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        error_code TEXT NOT NULL DEFAULT '',
        error_message TEXT NOT NULL DEFAULT '',
        assets_hash TEXT,
        validated_assets_hash TEXT,
        validated_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_builds_document ON index_builds(document_id,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_builds_status ON index_builds(build_status)",
    """CREATE TABLE IF NOT EXISTS source_blocks (
        source_block_id TEXT PRIMARY KEY,
        document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE RESTRICT,
        document_hash TEXT NOT NULL,
        parser_version TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        text_snapshot TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        page_no INTEGER CHECK(page_no IS NULL OR page_no>0),
        section TEXT NOT NULL,
        locator TEXT NOT NULL,
        snapshot_type TEXT NOT NULL CHECK(snapshot_type IN ('raw_extracted','normalized')),
        normalization_version TEXT,
        transformations_json TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_source_blocks_document ON source_blocks(document_id,document_hash)",
    """CREATE TABLE IF NOT EXISTS build_source_blocks (
        build_id TEXT NOT NULL REFERENCES index_builds(build_id) ON DELETE RESTRICT,
        source_block_id TEXT NOT NULL REFERENCES source_blocks(source_block_id) ON DELETE RESTRICT,
        ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        PRIMARY KEY(build_id,source_block_id),
        UNIQUE(build_id,ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS source_segments (
        build_id TEXT NOT NULL REFERENCES index_builds(build_id) ON DELETE RESTRICT,
        segment_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        PRIMARY KEY(build_id,segment_id),
        UNIQUE(build_id,ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS source_spans (
        build_id TEXT NOT NULL,
        segment_id TEXT NOT NULL,
        span_index INTEGER NOT NULL CHECK(span_index>=0),
        source_block_id TEXT NOT NULL,
        snapshot_hash TEXT NOT NULL,
        start_offset INTEGER NOT NULL CHECK(start_offset>=0),
        end_offset INTEGER NOT NULL CHECK(end_offset>start_offset),
        quote_hash TEXT NOT NULL,
        offset_unit TEXT NOT NULL CHECK(offset_unit='unicode_codepoint'),
        PRIMARY KEY(build_id,segment_id,span_index),
        FOREIGN KEY(build_id,segment_id) REFERENCES source_segments(build_id,segment_id) ON DELETE RESTRICT,
        FOREIGN KEY(build_id,source_block_id) REFERENCES build_source_blocks(build_id,source_block_id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_source_spans_block ON source_spans(source_block_id)",
    """CREATE TRIGGER IF NOT EXISTS build_initial_state
    BEFORE INSERT ON index_builds
    WHEN NEW.build_status!='created' OR NEW.started_at IS NOT NULL
      OR NEW.finished_at IS NOT NULL OR NEW.assets_hash IS NOT NULL
      OR NEW.validated_assets_hash IS NOT NULL OR NEW.validated_at IS NOT NULL
      OR NEW.error_code!='' OR NEW.error_message!=''
    BEGIN SELECT RAISE(ABORT,'build must start in created state'); END""",
    """CREATE TRIGGER IF NOT EXISTS build_identity_immutable
    BEFORE UPDATE OF build_id,document_id,document_hash,index_mode,parser_version,
                     chunker_version,embedding_model,embedding_dimension,created_at ON index_builds
    BEGIN SELECT RAISE(ABORT,'build identity is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS build_terminal_immutable
    BEFORE UPDATE ON index_builds WHEN OLD.build_status IN ('ready','failed')
    BEGIN SELECT RAISE(ABORT,'terminal build is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS build_status_transition
    BEFORE UPDATE OF build_status ON index_builds
    WHEN NOT ((OLD.build_status='created' AND NEW.build_status IN ('building','failed'))
           OR (OLD.build_status='building' AND NEW.build_status IN ('validating','failed'))
           OR (OLD.build_status='validating' AND NEW.build_status IN ('ready','failed')))
    BEGIN SELECT RAISE(ABORT,'illegal build status transition'); END""",
    """CREATE TRIGGER IF NOT EXISTS build_ready_proof
    BEFORE UPDATE OF build_status ON index_builds WHEN NEW.build_status='ready'
      AND (NEW.assets_hash IS NULL OR NEW.validated_assets_hash IS NULL
           OR NEW.assets_hash!=NEW.validated_assets_hash OR NEW.validated_at IS NULL)
    BEGIN SELECT RAISE(ABORT,'ready requires validated assets'); END""",
    """CREATE TRIGGER IF NOT EXISTS build_source_identity
    BEFORE INSERT ON build_source_blocks
    WHEN NOT EXISTS (
      SELECT 1 FROM index_builds b JOIN source_blocks s ON s.source_block_id=NEW.source_block_id
      WHERE b.build_id=NEW.build_id AND b.document_id=s.document_id
        AND b.document_hash=s.document_hash AND b.parser_version=s.parser_version
        AND s.ordinal=NEW.ordinal)
    BEGIN SELECT RAISE(ABORT,'source does not match build'); END""",
)


def ensure_source_schema(db) -> None:
    """Idempotent, fail-loud additive migration; never mark a partial install done."""
    with db.transaction() as conn:
        # DDL alone does not start a transaction in Python's sqlite3 legacy mode.
        if not conn.in_transaction:
            conn.execute("BEGIN")
        for statement in SOURCE_SCHEMA_STATEMENTS:
            conn.execute(statement)
