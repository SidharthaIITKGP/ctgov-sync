"""Orchestrates one sync run: API pages -> TrialRecords -> database, one transaction per page."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import Engine

from ctgov.client import Page
from ctgov.normalize import NormalizationError, TrialRecord, normalize_study
from ctgov.repo import SyncStats, finish_sync_run, start_sync_run, upsert_trials

log = logging.getLogger(__name__)


class PageSource(Protocol):
    def iter_pages(self, condition: str, phase: str) -> Iterator[Page]: ...


@dataclass(frozen=True)
class SyncResult:
    run_id: int
    stats: SyncStats
    api_total_count: int | None


def utcnow() -> datetime:
    return datetime.now(UTC)


def run_sync(
    engine: Engine,
    source: PageSource,
    *,
    condition: str,
    phase: str,
    now: Callable[[], datetime] = utcnow,
) -> SyncResult:
    """Sync every study matching (condition, phase). Safe to re-run at any point: pages
    already committed by a failed run are simply found unchanged next time."""
    with engine.begin() as conn:
        run_id = start_sync_run(conn, condition=condition, phase=phase, now=now())
    log.info("sync run %d: condition=%r phase=%s", run_id, condition, phase)

    stats = SyncStats()
    total: int | None = None
    committed_pages = 0  # a failure is always on the page after the last committed one
    try:
        for page in source.iter_pages(condition, phase):
            if page.total_count is not None:
                total = page.total_count
            records, skipped = normalize_page(page.studies, phase)
            with engine.begin() as conn:
                page_stats = upsert_trials(conn, records, run_id=run_id, now=now())
            page_stats.fetched = len(page.studies)
            page_stats.skipped = skipped
            stats += page_stats
            committed_pages = page.number
            log.info(
                "page %d: %s (%d/%s studies)",
                page.number,
                page_stats.summary(),
                stats.fetched,
                total if total is not None else "?",
            )
    except BaseException as exc:  # includes Ctrl-C: the run row must not stay RUNNING
        error = f"{type(exc).__name__} on page {committed_pages + 1}: {exc}"
        with engine.begin() as conn:
            finish_sync_run(
                conn,
                run_id,
                stats=stats,
                status="FAILED",
                now=now(),
                api_total_count=total,
                error=error,
            )
        log.error("sync run %d FAILED: %s", run_id, error)
        raise

    with engine.begin() as conn:
        finish_sync_run(
            conn, run_id, stats=stats, status="SUCCESS", now=now(), api_total_count=total
        )
    if total is not None and stats.fetched != total:
        log.warning("API reported %d studies but %d were fetched", total, stats.fetched)
    log.info("sync run %d done: %s", run_id, stats.summary())
    return SyncResult(run_id=run_id, stats=stats, api_total_count=total)


def normalize_page(studies: Iterable[dict[str, Any]], phase: str) -> tuple[list[TrialRecord], int]:
    """Normalise a page, dropping studies that cannot be stored or that fail the phase guard.

    The guard re-checks the phase client-side, so the dataset is correct even if the
    server-side filter ever matches more loosely than expected.
    """
    records: list[TrialRecord] = []
    skipped = 0
    for raw in studies:
        try:
            record = normalize_study(raw)
        except NormalizationError as exc:
            log.warning("skipping study: %s", exc)
            skipped += 1
            continue
        if phase not in record.phases:
            log.warning(
                "skipping %s: phases %s do not include %s",
                record.nct_id,
                list(record.phases),
                phase,
            )
            skipped += 1
            continue
        records.append(record)
    return records, skipped
