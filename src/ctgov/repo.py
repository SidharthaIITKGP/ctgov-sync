"""Write side of the database: idempotent upsert of trials, change log, sync-run bookkeeping.

`upsert_trials` runs inside the caller's transaction; `sync.py` calls it once per
API page, so a page is committed whole or not at all.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Insert, Table, delete, insert, select, update
from sqlalchemy.dialects import postgresql, sqlite

from ctgov.models import (
    conditions,
    interventions,
    sponsors,
    sync_runs,
    trial_changes,
    trial_conditions,
    trial_phases,
    trial_sponsors,
    trials,
)
from ctgov.normalize import (
    NormalizationError,
    TrialRecord,
    normalize_condition_name,
    normalize_study,
)

log = logging.getLogger(__name__)

CHILD_TABLES = (trial_phases, trial_conditions, trial_sponsors, interventions)


@dataclass
class SyncStats:
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0

    def __add__(self, other: SyncStats) -> SyncStats:
        return SyncStats(
            **{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)}
        )

    def summary(self) -> str:
        return (
            f"{self.fetched} fetched, {self.inserted} inserted, {self.updated} updated, "
            f"{self.unchanged} unchanged, {self.skipped} skipped"
        )


def upsert_trials(
    conn: Connection, records: Sequence[TrialRecord], *, run_id: int, now: datetime
) -> SyncStats:
    """Insert new trials, rewrite changed ones, touch unchanged ones. Idempotent: a second
    call with the same records writes nothing but `last_synced_at`.

    "Changed" means the content hash differs: the hash covers every stored field, so it is
    exact for this schema, unlike the registry's day-granular `last_update_posted`.
    """
    by_id = {r.nct_id: r for r in records}  # guard: a study repeated within a page
    if not by_id:
        return SyncStats()

    # Note: dict(result) would treat the Result as a mapping (it has .keys()), so build
    # the dict explicitly here and below.
    existing = {
        nct: content_hash
        for nct, content_hash in conn.execute(
            select(trials.c.nct_id, trials.c.content_hash).where(trials.c.nct_id.in_(by_id))
        )
    }
    new = [r for nct, r in by_id.items() if nct not in existing]
    changed = [r for nct, r in by_id.items() if nct in existing and existing[nct] != r.content_hash]
    same = [nct for nct, r in by_id.items() if existing.get(nct) == r.content_hash]

    if new:
        stamps = {"first_seen_at": now, "last_synced_at": now, "last_changed_at": now}
        conn.execute(insert(trials), [_trial_row(r) | stamps for r in new])

    if changed:
        _record_changes(conn, changed, run_id=run_id, now=now)  # before the old row is gone
        for r in changed:
            conn.execute(
                update(trials)
                .where(trials.c.nct_id == r.nct_id)
                .values(**_trial_row(r), last_synced_at=now, last_changed_at=now)
            )
        # The registry is the source of truth for a trial's children and each set is
        # small, so replacing them is simpler than diffing and just as correct.
        changed_ids = [r.nct_id for r in changed]
        for table in CHILD_TABLES:
            conn.execute(delete(table).where(table.c.nct_id.in_(changed_ids)))

    if new or changed:
        _write_children(conn, [*new, *changed])

    if same:
        conn.execute(update(trials).where(trials.c.nct_id.in_(same)).values(last_synced_at=now))

    return SyncStats(inserted=len(new), updated=len(changed), unchanged=len(same))


def start_sync_run(conn: Connection, *, condition: str, phase: str, now: datetime) -> int:
    result = conn.execute(
        insert(sync_runs).values(
            started_at=now, condition_query=condition, phase_query=phase, status="RUNNING"
        )
    )
    return int(result.inserted_primary_key[0])


def finish_sync_run(
    conn: Connection,
    run_id: int,
    *,
    stats: SyncStats,
    status: str,
    now: datetime,
    api_total_count: int | None = None,
    error: str | None = None,
) -> None:
    conn.execute(
        update(sync_runs)
        .where(sync_runs.c.id == run_id)
        .values(
            finished_at=now,
            status=status,
            error=error,
            api_total_count=api_total_count,
            fetched=stats.fetched,
            inserted=stats.inserted,
            updated=stats.updated,
            unchanged=stats.unchanged,
            skipped=stats.skipped,
        )
    )


def _trial_row(r: TrialRecord) -> dict[str, Any]:
    return {
        "nct_id": r.nct_id,
        "brief_title": r.brief_title,
        "official_title": r.official_title,
        "overall_status": r.overall_status,
        "study_type": r.study_type,
        "enrollment_count": r.enrollment_count,
        "enrollment_type": r.enrollment_type,
        "start_date": r.start_date,
        "primary_completion_date": r.primary_completion_date,
        "completion_date": r.completion_date,
        "first_posted_date": r.first_posted_date,
        "last_update_posted": r.last_update_posted,
        "content_hash": r.content_hash,
        "raw_json": r.raw_json,
    }


def _record_changes(
    conn: Connection, changed: Sequence[TrialRecord], *, run_id: int, now: datetime
) -> None:
    """One trial_changes row per stored field whose value differs.

    The old side comes from re-normalising the stored raw_json, so old and new are
    produced by the same code and the diff only shows what changed in the registry.
    """
    old_raw = {
        nct: raw
        for nct, raw in conn.execute(
            select(trials.c.nct_id, trials.c.raw_json).where(
                trials.c.nct_id.in_([r.nct_id for r in changed])
            )
        )
    }
    rows = []
    for record in changed:
        try:
            old = normalize_study(old_raw[record.nct_id]).stored_fields()
        except NormalizationError:
            old = {}
        for name, new_value in record.stored_fields().items():
            old_value = old.get(name)
            if old_value != new_value:
                rows.append(
                    {
                        "nct_id": record.nct_id,
                        "sync_run_id": run_id,
                        "field": name,
                        "old_value": json.dumps(old_value),
                        "new_value": json.dumps(new_value),
                        "changed_at": now,
                    }
                )
    if rows:
        conn.execute(insert(trial_changes), rows)


def _write_children(conn: Connection, records: Sequence[TrialRecord]) -> None:
    sponsor_ids = _resolve_ids(
        conn,
        sponsors,
        "name",
        {
            s.name: {"name": s.name, "agency_class": s.agency_class}
            for r in records
            for s in r.sponsors
        },
    )
    condition_ids = _resolve_ids(
        conn,
        conditions,
        "name_normalized",
        {
            normalize_condition_name(c): {"name": c, "name_normalized": normalize_condition_name(c)}
            for r in records
            for c in r.conditions
        },
    )
    rows: dict[Table, list[dict[str, Any]]] = {
        trial_phases: [{"nct_id": r.nct_id, "phase": p} for r in records for p in r.phases],
        trial_conditions: [
            {"nct_id": r.nct_id, "condition_id": condition_ids[normalize_condition_name(c)]}
            for r in records
            for c in r.conditions
        ],
        trial_sponsors: [
            {"nct_id": r.nct_id, "sponsor_id": sponsor_ids[s.name], "role": s.role}
            for r in records
            for s in r.sponsors
        ],
        interventions: [
            {"nct_id": r.nct_id, "intervention_type": i.intervention_type, "name": i.name}
            for r in records
            for i in r.interventions
        ],
    }
    for table, table_rows in rows.items():
        if table_rows:
            conn.execute(insert(table), table_rows)


def _resolve_ids(
    conn: Connection, table: Table, key: str, rows_by_key: dict[str, dict[str, Any]]
) -> dict[str, int]:
    """Get-or-create lookup rows in two statements: insert-if-absent, then read the ids.

    Ids are resolved per transaction, never cached across pages: a cached id could point
    at a row that a rolled-back page never committed.
    """
    if not rows_by_key:
        return {}
    conn.execute(_insert_ignoring_conflicts(conn, table), list(rows_by_key.values()))
    key_col = table.c[key]
    stmt = select(key_col, table.c.id).where(key_col.in_(rows_by_key))
    return {k: id_ for k, id_ in conn.execute(stmt)}


def _insert_ignoring_conflicts(conn: Connection, table: Table) -> Insert:
    match conn.dialect.name:
        case "sqlite":
            return sqlite.insert(table).on_conflict_do_nothing()
        case "postgresql":
            return postgresql.insert(table).on_conflict_do_nothing()
        case other:
            raise NotImplementedError(f"no insert-ignore for dialect {other!r}")
