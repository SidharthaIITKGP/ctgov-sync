"""Read side of the database. One filter builder serves the CLI and the API alike.

Many-to-many filters (condition, phase, sponsor) are EXISTS subqueries rather than
joins, so a trial with three matching conditions comes back once, with no DISTINCT.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Connection, Integer, Select, and_, exists, func, select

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
from ctgov.normalize import normalize_condition_name

DEFAULT_LIMIT = 50
MAX_LIMIT = 500


# --- read models (also the API's response schemas) -------------------------------------


class SponsorOut(BaseModel):
    name: str
    agency_class: str | None
    role: str


class InterventionOut(BaseModel):
    intervention_type: str
    name: str


class TrialOut(BaseModel):
    nct_id: str
    brief_title: str
    official_title: str | None
    overall_status: str
    study_type: str | None
    enrollment_count: int | None
    enrollment_type: str | None
    start_date: date | None
    primary_completion_date: date | None
    completion_date: date | None
    first_posted_date: date | None
    last_update_posted: date
    first_seen_at: datetime
    last_synced_at: datetime
    last_changed_at: datetime
    phases: list[str] = []
    conditions: list[str] = []
    sponsors: list[SponsorOut] = []
    interventions: list[InterventionOut] = []

    @property
    def lead_sponsor(self) -> SponsorOut | None:
        return next((s for s in self.sponsors if s.role == "LEAD"), None)


class ChangeOut(BaseModel):
    id: int
    nct_id: str
    sync_run_id: int
    field: str
    old_value: Any
    new_value: Any
    changed_at: datetime


class SyncRunOut(BaseModel):
    id: int
    started_at: datetime
    finished_at: datetime | None
    condition_query: str
    phase_query: str
    status: str
    api_total_count: int | None
    fetched: int
    inserted: int
    updated: int
    unchanged: int
    skipped: int
    error: str | None


# --- filtering ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrialFilters:
    """All optional; combined with AND. Repeated phases or statuses combine with OR."""

    condition: str | None = None  # case-insensitive substring of a condition name
    phases: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    sponsor: str | None = None  # case-insensitive substring of a sponsor name
    sponsor_role: str | None = None  # LEAD or COLLABORATOR; applies to the sponsor filter


def filter_clauses(f: TrialFilters) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = []
    if f.condition:
        pattern = _contains(normalize_condition_name(f.condition))
        clauses.append(
            exists()
            .where(trial_conditions.c.nct_id == trials.c.nct_id)
            .where(conditions.c.id == trial_conditions.c.condition_id)
            .where(conditions.c.name_normalized.like(pattern, escape="\\"))
        )
    if f.phases:
        clauses.append(
            exists()
            .where(trial_phases.c.nct_id == trials.c.nct_id)
            .where(trial_phases.c.phase.in_(f.phases))
        )
    if f.statuses:
        clauses.append(trials.c.overall_status.in_(f.statuses))
    if f.sponsor or f.sponsor_role:
        sponsor_match = (
            exists()
            .where(trial_sponsors.c.nct_id == trials.c.nct_id)
            .where(sponsors.c.id == trial_sponsors.c.sponsor_id)
        )
        if f.sponsor:
            pattern = _contains(" ".join(f.sponsor.split()).lower())
            sponsor_match = sponsor_match.where(
                func.lower(sponsors.c.name).like(pattern, escape="\\")
            )
        if f.sponsor_role:
            sponsor_match = sponsor_match.where(trial_sponsors.c.role == f.sponsor_role)
        clauses.append(sponsor_match)
    return clauses


def query_trials(
    conn: Connection, filters: TrialFilters, *, limit: int = DEFAULT_LIMIT, offset: int = 0
) -> list[TrialOut]:
    limit = max(1, min(limit, MAX_LIMIT))
    stmt = (
        _filtered(select(*_TRIAL_COLUMNS), filters)
        .order_by(trials.c.last_update_posted.desc(), trials.c.nct_id)
        .limit(limit)
        .offset(max(offset, 0))
    )
    return _with_children(conn, [dict(row) for row in conn.execute(stmt).mappings()])


def count_trials(conn: Connection, filters: TrialFilters) -> int:
    return conn.execute(_filtered(select(func.count()).select_from(trials), filters)).scalar_one()


def get_trial(conn: Connection, nct_id: str) -> TrialOut | None:
    row = conn.execute(select(*_TRIAL_COLUMNS).where(trials.c.nct_id == nct_id)).mappings().first()
    return _with_children(conn, [dict(row)])[0] if row else None


def get_raw_json(conn: Connection, nct_id: str) -> dict[str, Any] | None:
    return conn.execute(select(trials.c.raw_json).where(trials.c.nct_id == nct_id)).scalar()


# --- change log and sync history ---------------------------------------------------------


def list_changes(
    conn: Connection,
    *,
    nct_id: str | None = None,
    field: str | None = None,
    since: date | datetime | None = None,
    run_id: int | None = None,
    limit: int = 100,
) -> list[ChangeOut]:
    stmt = select(trial_changes).order_by(trial_changes.c.id.desc()).limit(limit)
    if nct_id:
        stmt = stmt.where(trial_changes.c.nct_id == nct_id)
    if field:
        stmt = stmt.where(trial_changes.c.field == field)
    if since:
        stmt = stmt.where(trial_changes.c.changed_at >= since)
    if run_id is not None:
        stmt = stmt.where(trial_changes.c.sync_run_id == run_id)
    return [
        ChangeOut(
            **(
                dict(row)
                | {
                    "old_value": json.loads(row["old_value"] or "null"),
                    "new_value": json.loads(row["new_value"] or "null"),
                }
            )
        )
        for row in conn.execute(stmt).mappings()
    ]


def list_sync_runs(conn: Connection, *, limit: int = 20) -> list[SyncRunOut]:
    stmt = select(sync_runs).order_by(sync_runs.c.id.desc()).limit(limit)
    return [SyncRunOut(**row) for row in conn.execute(stmt).mappings()]


# --- summary statistics ------------------------------------------------------------------


def status_counts(conn: Connection) -> list[tuple[str, int]]:
    stmt = (
        select(trials.c.overall_status, func.count())
        .group_by(trials.c.overall_status)
        .order_by(func.count().desc(), trials.c.overall_status)
    )
    return [(status, n) for status, n in conn.execute(stmt)]


def phase_combination_counts(conn: Connection) -> list[tuple[str, int]]:
    """How many trials carry each combination of phases, e.g. PHASE1+PHASE2."""
    phases_by_trial: dict[str, list[str]] = defaultdict(list)
    for nct_id, phase in conn.execute(
        select(trial_phases.c.nct_id, trial_phases.c.phase).order_by(trial_phases.c.phase)
    ):
        phases_by_trial[nct_id].append(phase)
    return Counter("+".join(p) for p in phases_by_trial.values()).most_common()


def top_sponsors(conn: Connection, *, limit: int = 10) -> list[tuple[str, str | None, int, int]]:
    """(name, agency_class, trials as lead, trials as collaborator), most trials first."""
    lead = func.sum((trial_sponsors.c.role == "LEAD").cast(Integer))
    collaborator = func.sum((trial_sponsors.c.role == "COLLABORATOR").cast(Integer))
    stmt = (
        select(sponsors.c.name, sponsors.c.agency_class, lead, collaborator)
        .join(trial_sponsors, trial_sponsors.c.sponsor_id == sponsors.c.id)
        .group_by(sponsors.c.id, sponsors.c.name, sponsors.c.agency_class)
        .order_by(func.count().desc(), sponsors.c.name)
        .limit(limit)
    )
    return [(n, c, int(lc), int(cc)) for n, c, lc, cc in conn.execute(stmt)]


def stale_trials(conn: Connection) -> list[tuple[str, str, datetime]]:
    """Trials the latest successful sync did not see: they dropped out of the query
    (phase or condition edited in the registry). They are kept, not deleted."""
    latest_start = conn.execute(
        select(func.max(sync_runs.c.started_at)).where(sync_runs.c.status == "SUCCESS")
    ).scalar()
    if latest_start is None:
        return []
    stmt = (
        select(trials.c.nct_id, trials.c.brief_title, trials.c.last_synced_at)
        .where(trials.c.last_synced_at < latest_start)
        .order_by(trials.c.last_synced_at, trials.c.nct_id)
    )
    return list(conn.execute(stmt))


# --- helpers -----------------------------------------------------------------------------

_TRIAL_COLUMNS = [c for c in trials.c if c.name not in ("raw_json", "content_hash")]


def _filtered(stmt: Select[Any], filters: TrialFilters) -> Select[Any]:
    clauses = filter_clauses(filters)
    return stmt.where(and_(*clauses)) if clauses else stmt


def _contains(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _with_children(conn: Connection, rows: Sequence[dict[str, Any]]) -> list[TrialOut]:
    """Attach phases, conditions, sponsors and interventions with one IN query per child
    table, grouped in Python: four queries per page of results, never one per trial."""
    if not rows:
        return []
    ids = [r["nct_id"] for r in rows]
    children: dict[str, dict[str, list[Any]]] = {
        i: {"phases": [], "conditions": [], "sponsors": [], "interventions": []} for i in ids
    }
    for nct_id, phase in conn.execute(
        select(trial_phases.c.nct_id, trial_phases.c.phase)
        .where(trial_phases.c.nct_id.in_(ids))
        .order_by(trial_phases.c.phase)
    ):
        children[nct_id]["phases"].append(phase)
    for nct_id, name in conn.execute(
        select(trial_conditions.c.nct_id, conditions.c.name)
        .join(conditions, conditions.c.id == trial_conditions.c.condition_id)
        .where(trial_conditions.c.nct_id.in_(ids))
        .order_by(conditions.c.name_normalized)
    ):
        children[nct_id]["conditions"].append(name)
    for row in conn.execute(
        select(
            trial_sponsors.c.nct_id, sponsors.c.name, sponsors.c.agency_class, trial_sponsors.c.role
        )
        .join(sponsors, sponsors.c.id == trial_sponsors.c.sponsor_id)
        .where(trial_sponsors.c.nct_id.in_(ids))
        .order_by(trial_sponsors.c.role.desc(), sponsors.c.name)  # LEAD before COLLABORATOR
    ).mappings():
        children[row["nct_id"]]["sponsors"].append(
            SponsorOut(name=row["name"], agency_class=row["agency_class"], role=row["role"])
        )
    for nct_id, itype, name in conn.execute(
        select(interventions.c.nct_id, interventions.c.intervention_type, interventions.c.name)
        .where(interventions.c.nct_id.in_(ids))
        .order_by(interventions.c.intervention_type, interventions.c.name)
    ):
        children[nct_id]["interventions"].append(
            InterventionOut(intervention_type=itype, name=name)
        )
    return [TrialOut(**row, **children[row["nct_id"]]) for row in rows]
