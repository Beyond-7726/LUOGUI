"""pytest 共享夹具。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from luojia.db import Database  # noqa: E402
from luojia.repositories import CourseRepository, DocumentRepository  # noqa: E402


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    """每个用例独立的临时数据库。"""
    database = Database(tmp_path / "test.db")
    database.init_schema()
    return database


@pytest.fixture()
def course_repo(db: Database) -> CourseRepository:
    return CourseRepository(db)


@pytest.fixture()
def doc_repo(db: Database) -> DocumentRepository:
    return DocumentRepository(db)
