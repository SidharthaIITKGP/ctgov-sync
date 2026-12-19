from __future__ import annotations

import dataclasses

import pytest
from sqlalchemy import Engine

from ctgov.normalize import TrialRecord, normalize_condition_name
from ctgov.queries import TrialFilters, count_trials, get_trial, query_trials
from tests.helpers import SyncFn


@pytest.fixture
def loaded(engine: Engine, sync_records: SyncFn, records: list[TrialRecord]) -> Engine:
    sync_records(records)
    return engine


def expected(records: list[TrialRecord], f: TrialFilters) -> set[str]:
    """The filters re-implemented in plain Python: the oracle the SQL must agree with."""

    def keep(r: TrialRecord) -> bool:
        if f.condition and not any(
            normalize_condition_name(f.condition) in normalize_condition_name(c)
            for c in r.conditions
        ):
            return False
        if f.phases and not set(f.phases) & set(r.phases):
            return False
        if f.statuses and r.overall_status not in f.statuses:
            return False
        return not (f.sponsor or f.sponsor_role) or any(
            (not f.sponsor or f.sponsor.lower() in s.name.lower())
            and (not f.sponsor_role or s.role == f.sponsor_role)
            for s in r.sponsors
        )

    return {r.nct_id for r in records if keep(r)}


def run(engine: Engine, f: TrialFilters) -> list[str]:
    with engine.connect() as conn:
        return [t.nct_id for t in query_trials(conn, f, limit=500)]


@pytest.mark.parametrize(
    "filters",
    [
        TrialFilters(condition="relapsing"),
        TrialFilters(condition="  PROGRESSIVE  "),
        TrialFilters(phases=("PHASE3",)),
        TrialFilters(phases=("PHASE1",)),
        TrialFilters(statuses=("RECRUITING",)),
        TrialFilters(statuses=("COMPLETED", "TERMINATED")),
        TrialFilters(sponsor="biogen"),
        TrialFilters(sponsor="novartis", sponsor_role="LEAD"),
        TrialFilters(sponsor_role="COLLABORATOR"),
    ],
    ids=repr,
)
def test_filter_by_each_dimension(
    loaded: Engine, records: list[TrialRecord], filters: TrialFilters
) -> None:
    got = run(loaded, filters)
    want = expected(records, filters)
    assert want, "fixture should produce matches for this filter"
    assert len(got) == len(set(got)), "a trial must never be returned twice"
    assert set(got) == want


@pytest.mark.parametrize(
    "filters",
    [
        TrialFilters(
            condition="multiple sclerosis",
            phases=("PHASE2",),
            statuses=("COMPLETED",),
            sponsor="biogen",
        ),
        TrialFilters(
            condition="relapsing", phases=("PHASE1",), statuses=("COMPLETED", "TERMINATED")
        ),
        TrialFilters(phases=("PHASE1", "PHASE3"), statuses=("RECRUITING", "COMPLETED")),
        TrialFilters(condition="sclerosis", sponsor="university", sponsor_role="LEAD"),
    ],
    ids=repr,
)
def test_filters_combine_with_and(
    loaded: Engine, records: list[TrialRecord], filters: TrialFilters
) -> None:
    got = run(loaded, filters)
    want = expected(records, filters)
    assert want
    assert sorted(got) == sorted(want)
    with loaded.connect() as conn:
        assert count_trials(conn, filters) == len(want)


def test_no_filters_returns_everything_once(loaded: Engine) -> None:
    got = run(loaded, TrialFilters())
    assert len(got) == len(set(got)) == 50


def test_multi_phase_trial_matches_either_phase(loaded: Engine, records: list[TrialRecord]) -> None:
    multi = next(r for r in records if r.phases == ("PHASE2", "PHASE3"))
    as_phase2 = run(loaded, TrialFilters(phases=("PHASE2",)))
    as_phase3 = run(loaded, TrialFilters(phases=("PHASE3",)))
    as_either = run(loaded, TrialFilters(phases=("PHASE2", "PHASE3")))
    assert as_phase2.count(multi.nct_id) == 1
    assert as_phase3.count(multi.nct_id) == 1
    assert as_either.count(multi.nct_id) == 1


def test_trial_with_several_matching_conditions_appears_once(
    engine: Engine, sync_records: SyncFn, records: list[TrialRecord]
) -> None:
    record = dataclasses.replace(
        records[0],
        conditions=(
            "Multiple Sclerosis",
            "Relapsing Multiple Sclerosis",
            "Secondary Progressive Multiple Sclerosis",
        ),
    )
    sync_records([record])
    assert run(engine, TrialFilters(condition="multiple sclerosis")) == [record.nct_id]


def test_like_wildcards_in_input_are_literal(loaded: Engine) -> None:
    assert run(loaded, TrialFilters(condition="%")) == []
    assert run(loaded, TrialFilters(sponsor="_")) == []


def test_results_are_ordered_and_paginated(loaded: Engine) -> None:
    with loaded.connect() as conn:
        everything = query_trials(conn, TrialFilters(), limit=500)
        page_two = query_trials(conn, TrialFilters(), limit=10, offset=10)
    keys = [(t.last_update_posted, t.nct_id) for t in everything]
    assert keys == sorted(keys, key=lambda k: (-k[0].toordinal(), k[1]))
    assert [t.nct_id for t in page_two] == [t.nct_id for t in everything[10:20]]


def test_get_trial_attaches_children(loaded: Engine, records: list[TrialRecord]) -> None:
    record = next(r for r in records if len(r.sponsors) > 1)
    with loaded.connect() as conn:
        trial = get_trial(conn, record.nct_id)
        missing = get_trial(conn, "NCT99999999")
    assert trial is not None
    assert missing is None
    assert trial.phases == list(record.phases)
    assert sorted(trial.conditions) == sorted(record.conditions)
    assert trial.sponsors[0].role == "LEAD"
    assert {(s.name, s.role) for s in trial.sponsors} == {(s.name, s.role) for s in record.sponsors}
    assert len(trial.interventions) == len(record.interventions)
