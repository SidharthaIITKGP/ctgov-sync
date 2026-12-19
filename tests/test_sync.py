"""The sync orchestration: page loop, phase guard, run bookkeeping, failure handling."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from sqlalchemy import Engine, select

from ctgov import repo
from ctgov.models import sync_runs, trial_phases, trials
from ctgov.sync import run_sync
from tests.helpers import FakeSource, row_counts


def _run(engine: Engine, source: FakeSource) -> Any:
    return run_sync(engine, source, condition="multiple sclerosis", phase="PHASE2")


def _runs(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [
            dict(r) for r in conn.execute(select(sync_runs).order_by(sync_runs.c.id)).mappings()
        ]


def test_two_runs_record_inserted_then_unchanged(engine: Engine, raw_studies: list) -> None:
    source = FakeSource(raw_studies[:30], raw_studies[30:])

    first = _run(engine, source)
    second = _run(engine, source)

    assert (first.stats.fetched, first.stats.inserted, first.stats.unchanged) == (50, 50, 0)
    assert (
        second.stats.fetched,
        second.stats.inserted,
        second.stats.updated,
        second.stats.unchanged,
    ) == (50, 0, 0, 50)
    runs = _runs(engine)
    assert [r["status"] for r in runs] == ["SUCCESS", "SUCCESS"]
    assert [(r["inserted"], r["unchanged"], r["api_total_count"]) for r in runs] == [
        (50, 0, 50),
        (0, 50, 50),
    ]


def test_phase_guard_skips_studies_without_the_requested_phase(
    engine: Engine, raw_studies: list
) -> None:
    off_phase = copy.deepcopy(raw_studies[0])
    off_phase["protocolSection"]["designModule"]["phases"] = ["PHASE3"]
    no_id = copy.deepcopy(raw_studies[1])
    del no_id["protocolSection"]["identificationModule"]["nctId"]

    result = _run(engine, FakeSource([off_phase, no_id, *raw_studies[2:]]))

    assert (result.stats.fetched, result.stats.inserted, result.stats.skipped) == (50, 48, 2)
    with engine.connect() as conn:
        phase2 = set(
            conn.execute(
                select(trial_phases.c.nct_id).where(trial_phases.c.phase == "PHASE2")
            ).scalars()
        )
        stored = set(conn.execute(select(trials.c.nct_id)).scalars())
    assert stored == phase2  # every stored trial carries the requested phase


def test_failed_page_rolls_back(
    engine: Engine, raw_studies: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    page_one, page_two = raw_studies[:25], raw_studies[25:]
    real_write_children = repo._write_children
    calls = {"n": 0}

    def fail_on_second_page(conn: Any, records: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # after page two's trials rows are written, before its children
            raise RuntimeError("simulated failure mid-page")
        real_write_children(conn, records)

    monkeypatch.setattr(repo, "_write_children", fail_on_second_page)
    with pytest.raises(RuntimeError, match="simulated"):
        _run(engine, FakeSource(page_one, page_two))

    counts = row_counts(engine)
    assert counts["trials"] == 25  # page one committed, page two rolled back entirely
    assert counts["trial_phases"] == sum(
        len(s["protocolSection"]["designModule"]["phases"]) for s in page_one
    )
    [run] = _runs(engine)
    assert run["status"] == "FAILED"
    assert "page 2" in run["error"]
    assert (run["fetched"], run["inserted"]) == (25, 25)

    # Idempotency makes recovery trivial: just run it again.
    monkeypatch.setattr(repo, "_write_children", real_write_children)
    retry = _run(engine, FakeSource(page_one, page_two))
    assert (retry.stats.inserted, retry.stats.unchanged) == (25, 25)
    assert row_counts(engine)["trials"] == 50
