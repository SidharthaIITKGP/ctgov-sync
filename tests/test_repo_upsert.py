from __future__ import annotations

import dataclasses
import json

import pytest
from sqlalchemy import Engine, insert, select
from sqlalchemy.exc import IntegrityError

from ctgov.models import (
    conditions,
    sponsors,
    trial_changes,
    trial_conditions,
    trial_sponsors,
    trials,
)
from ctgov.normalize import TrialRecord
from tests.helpers import SyncFn, row_counts


def test_first_sync_inserts_all(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    stats = sync_records(records)

    assert (stats.inserted, stats.updated, stats.unchanged) == (50, 0, 0)
    counts = row_counts(engine)
    assert counts["trials"] == 50
    assert counts["trial_phases"] == sum(len(r.phases) for r in records)
    assert counts["trial_sponsors"] == sum(len(r.sponsors) for r in records)
    assert counts["trial_conditions"] == sum(len(r.conditions) for r in records)
    assert counts["interventions"] == sum(len(r.interventions) for r in records)


def test_second_sync_is_idempotent(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    sync_records(records)
    before = row_counts(engine)
    with engine.connect() as conn:
        first_changed = dict(conn.execute(select(trials.c.nct_id, trials.c.last_changed_at)).all())

    stats = sync_records(records)

    assert (stats.inserted, stats.updated, stats.unchanged) == (0, 0, 50)
    assert row_counts(engine) == before  # every table, join tables included
    with engine.connect() as conn:
        rows = conn.execute(
            select(trials.c.nct_id, trials.c.last_changed_at, trials.c.last_synced_at)
        ).all()
    # Unchanged trials are touched (seen this run) but not marked as changed.
    assert all(changed == first_changed[nct] for nct, changed, _ in rows)
    assert all(synced > changed for _, changed, synced in rows)


def test_changed_record_is_updated_and_logged(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    sync_records(records)
    target = next(r for r in records if r.overall_status == "RECRUITING")
    edited = [
        dataclasses.replace(r, overall_status="COMPLETED") if r is target else r for r in records
    ]

    stats = sync_records(edited)

    assert (stats.inserted, stats.updated, stats.unchanged) == (0, 1, 49)
    with engine.connect() as conn:
        status = conn.execute(
            select(trials.c.overall_status).where(trials.c.nct_id == target.nct_id)
        ).scalar_one()
        changes = conn.execute(select(trial_changes)).mappings().all()
    assert status == "COMPLETED"
    assert [(c["nct_id"], c["field"]) for c in changes] == [(target.nct_id, "overall_status")]
    assert json.loads(changes[0]["old_value"]) == "RECRUITING"
    assert json.loads(changes[0]["new_value"]) == "COMPLETED"


def test_list_field_change_is_logged_with_both_sets(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    sync_records(records)
    target = records[0]
    sync_records([dataclasses.replace(target, phases=("PHASE2", "PHASE3"))])

    with engine.connect() as conn:
        change = conn.execute(select(trial_changes)).mappings().one()
    assert change["field"] == "phases"
    assert json.loads(change["old_value"]) == list(target.phases)
    assert json.loads(change["new_value"]) == ["PHASE2", "PHASE3"]


def test_child_rows_replaced_on_update(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    target = next(r for r in records if len(r.conditions) > 1)
    sync_records(records)
    before = row_counts(engine)

    sync_records([dataclasses.replace(target, conditions=target.conditions[:1])])

    removed = len(target.conditions) - 1
    assert row_counts(engine)["trial_conditions"] == before["trial_conditions"] - removed
    with engine.connect() as conn:
        names = (
            conn.execute(
                select(conditions.c.name)
                .join(trial_conditions, trial_conditions.c.condition_id == conditions.c.id)
                .where(trial_conditions.c.nct_id == target.nct_id)
            )
            .scalars()
            .all()
        )
    assert names == [target.conditions[0]]


def test_shared_sponsor_is_one_row(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    biogen_trials = [r for r in records if any(s.name == "Biogen" for s in r.sponsors)]
    assert len(biogen_trials) >= 2  # the fixture was chosen to include this

    sync_records(records)

    with engine.connect() as conn:
        rows = conn.execute(select(sponsors.c.id).where(sponsors.c.name == "Biogen")).all()
        linked = (
            conn.execute(
                select(trial_sponsors.c.nct_id).where(trial_sponsors.c.sponsor_id == rows[0].id)
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert sorted(linked) == sorted(r.nct_id for r in biogen_trials)


def test_condition_spelling_variants_share_one_row(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    spellings = {
        c
        for r in records
        for c in r.conditions
        if c.casefold() == "relapsing-remitting multiple sclerosis"
    }
    assert len(spellings) > 1  # e.g. "Relapsing-remitting ..." and "Relapsing-Remitting ..."

    sync_records(records)

    with engine.connect() as conn:
        count = len(
            conn.execute(
                select(conditions.c.id).where(
                    conditions.c.name_normalized == "relapsing-remitting multiple sclerosis"
                )
            ).all()
        )
    assert count == 1


def test_schema_allows_only_one_lead_sponsor(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    sync_records(records[:1])
    with engine.begin() as conn:
        other = conn.execute(insert(sponsors).values(name="Someone Else")).inserted_primary_key[0]
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            insert(trial_sponsors).values(nct_id=records[0].nct_id, sponsor_id=other, role="LEAD")
        )
