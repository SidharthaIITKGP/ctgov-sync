"""Helpers shared by several test modules (fixtures themselves live in conftest.py)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select

from ctgov.client import Page
from ctgov.models import metadata
from ctgov.normalize import TrialRecord
from ctgov.repo import SyncStats

FIXTURES = Path(__file__).parent / "fixtures"

SyncFn = Callable[[Sequence[TrialRecord]], SyncStats]


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def row_counts(engine: Engine) -> dict[str, int]:
    """Rows per table, bookkeeping table sync_runs excluded."""
    with engine.connect() as conn:
        return {
            name: conn.execute(select(func.count()).select_from(table)).scalar_one()
            for name, table in metadata.tables.items()
            if name != "sync_runs"
        }


class FakeSource:
    """Stands in for CtGovClient: yields the given lists of raw studies as pages."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = pages

    def iter_pages(self, condition: str, phase: str) -> Iterator[Page]:
        total = sum(len(p) for p in self.pages)
        for i, studies in enumerate(self.pages, start=1):
            last = i == len(self.pages)
            yield Page(i, studies, total if i == 1 else None, None if last else f"token-{i}")
