"""Explicit temporary-copy rehearsal. Never adopts a production directory."""
from pathlib import Path
import sqlite3
from luojia.native_chroma_factory import IsolatedNativeScope
from luojia.db import Database

def prepare_copy(scope,source,target):
    if not isinstance(scope,IsolatedNativeScope):raise ValueError('explicit_isolated_scope_required')
    scope.verify();source=Path(source).resolve();target=Path(target).resolve()
    if not source.is_relative_to(scope.root) or not target.is_relative_to(scope.root) or source==target or target.exists():
        raise ValueError('fresh_owned_copy_required')
    target.parent.mkdir(parents=True,exist_ok=True)
    original=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)
    try:
        # Exclusive reservation prevents two concurrent rehearsals overwriting
        # a copy created between the preflight and sqlite3.connect.
        with target.open('xb'):pass
        copy=sqlite3.connect(target)
        try:original.backup(copy)
        finally:copy.close()
    finally:original.close()
    db=Database(target)
    try:
        from luojia.ai_task_store import AITaskStore
        from luojia.ai_suggestions import SuggestionService
        from luojia.saved_searches import SavedSearches
        from luojia.version_schema import ensure_version_schema
        AITaskStore(db).install();SuggestionService(db).install();SavedSearches(db).install();ensure_version_schema(db)
    except BaseException:
        db.conn.close();raise
    return db
