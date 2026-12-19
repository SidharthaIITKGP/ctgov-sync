"""Shared fixtures. Every test runs on an in-memory SQLite database built from real API
responses saved under tests/fixtures; nothing here touches the network."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine

from ctgov.db import init_db, make_engine
from ctgov.models import metadata
from ctgov.normalize import TrialRecord, normalize_study
from ctgov.repo import SyncStats, start_sync_run, upsert_trials
from tests.helpers import SyncFn, load_fixture


@pytest.fixture(scope="session")
def page_of_three() -> dict[str, Any]:
    """A raw /studies response: 3 studies plus a nextPageToken."""
    return load_fixture("studies_page.json")


@pytest.fixture(scope="session")
def raw_studies() -> list[dict[str, Any]]:
    """50 real Phase 2 MS studies, chosen to cover multi-phase trials, missing dates and
    enrollment, shared sponsors, collaborators and condition spelling variants."""
    return load_fixture("studies_50.json")["studies"]


@pytest.fixture(scope="session")
def records(raw_studies: list[dict[str, Any]]) -> list[TrialRecord]:
    return [normalize_study(s) for s in raw_studies]


@pytest.fixture
def engine() -> Iterator[Engine]:
    """In-memory SQLite by default. Set CTGOV_TEST_DATABASE_URL to a scratch PostgreSQL
    database to run the same tests there; its tables are dropped after every test."""
    engine = make_engine(os.environ.get("CTGOV_TEST_DATABASE_URL", "sqlite://"))
    metadata.drop_all(engine)
    init_db(engine)
    yield engine
    metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def sync_records(engine: Engine) -> SyncFn:
    """Upsert records as one page of a fresh sync run, the way sync.py does."""
    clock = iter(datetime(2026, 12, 1, hour, tzinfo=UTC) for hour in range(24))

    def sync(recs: Sequence[TrialRecord]) -> SyncStats:
        now = next(clock)
        with engine.begin() as conn:
            run_id = start_sync_run(conn, condition="test", phase="PHASE2", now=now)
            return upsert_trials(conn, recs, run_id=run_id, now=now)

    return sync
