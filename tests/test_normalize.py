from __future__ import annotations

import dataclasses
from datetime import date
from typing import Any

import pytest

from ctgov.normalize import (
    InterventionRef,
    NormalizationError,
    SponsorRef,
    TrialRecord,
    normalize_condition_name,
    normalize_study,
    parse_partial_date,
)


def _study(page: dict[str, Any], nct_id: str) -> dict[str, Any]:
    return next(
        s
        for s in page["studies"]
        if s["protocolSection"]["identificationModule"]["nctId"] == nct_id
    )


def test_parses_full_study(page_of_three: dict[str, Any]) -> None:
    # Values hand-checked against tests/fixtures/studies_page.json.
    record = normalize_study(_study(page_of_three, "NCT00623415"))

    assert record.nct_id == "NCT00623415"
    assert record.brief_title == "Flupirtine as Oral Treatment in Multiple Sclerosis"
    assert record.official_title is not None
    assert record.official_title.startswith("Multicentric, Prospective, Double Blind")
    assert record.overall_status == "TERMINATED"
    assert record.study_type == "INTERVENTIONAL"
    assert (record.enrollment_count, record.enrollment_type) == (30, "ACTUAL")
    assert record.start_date == date(2007, 12, 1)  # registry gives "2007-12"
    assert record.primary_completion_date == date(2012, 11, 1)
    assert record.completion_date == date(2012, 11, 1)
    assert record.first_posted_date == date(2008, 2, 26)
    assert record.last_update_posted == date(2018, 3, 20)
    assert record.phases == ("PHASE2",)
    assert record.conditions == ("Relapsing Remitting Multiple Sclerosis",)
    assert record.sponsors == (
        SponsorRef("Charite University, Berlin, Germany", "OTHER", "LEAD"),
        SponsorRef("Bayer", "INDUSTRY", "COLLABORATOR"),
    )
    assert record.interventions == (
        InterventionRef("DRUG", "Flupirtine"),
        InterventionRef("DRUG", "Placebo"),
    )


def test_every_fixture_study_normalises(records: list[TrialRecord]) -> None:
    assert len(records) == 50
    assert all(r.lead_sponsor is not None for r in records)
    assert {r.phases for r in records} >= {("PHASE2",), ("PHASE1", "PHASE2"), ("PHASE2", "PHASE3")}


def test_missing_modules_do_not_raise() -> None:
    minimal = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT00000001", "briefTitle": "Bare study"},
            "statusModule": {
                "overallStatus": "RECRUITING",
                "lastUpdatePostDateStruct": {"date": "2026-01-02"},
            },
        }
    }
    record = normalize_study(minimal)

    assert record.nct_id == "NCT00000001"
    assert record.enrollment_count is None
    assert record.start_date is None
    assert record.phases == record.conditions == record.sponsors == record.interventions == ()


@pytest.mark.parametrize(
    "missing",
    ["identificationModule", "statusModule"],
)
def test_study_without_required_fields_raises(missing: str) -> None:
    study = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT00000001", "briefTitle": "t"},
            "statusModule": {
                "overallStatus": "RECRUITING",
                "lastUpdatePostDateStruct": {"date": "2026-01-02"},
            },
        }
    }
    del study["protocolSection"][missing]
    with pytest.raises(NormalizationError):
        normalize_study(study)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2024-03-15", date(2024, 3, 15)),
        ("2024-03", date(2024, 3, 1)),
        (" 2024-03 ", date(2024, 3, 1)),
        ("2024-13", None),
        ("2024-02-30", None),
        ("March 2024", None),
        ("", None),
        (None, None),
        (20240315, None),
    ],
)
def test_partial_date_parsing(raw: object, expected: date | None) -> None:
    assert parse_partial_date(raw) == expected


def test_hash_is_stable_and_ignores_raw(records: list[TrialRecord]) -> None:
    record = records[0]
    assert record.content_hash == normalize_study(record.raw_json).content_hash
    # raw_json is not a stored field: changing it alone must not look like a change.
    assert dataclasses.replace(record, raw_json={}).content_hash == record.content_hash
    # Any stored field does change it.
    assert dataclasses.replace(record, overall_status="X").content_hash != record.content_hash
    assert dataclasses.replace(record, phases=("PHASE3",)).content_hash != record.content_hash


def test_reordering_lists_in_the_registry_is_not_a_change(raw_studies: list[dict]) -> None:
    raw = next(
        s
        for s in raw_studies
        if len(s["protocolSection"].get("conditionsModule", {}).get("conditions", [])) > 1
    )
    reordered = {
        **raw,
        "protocolSection": {
            **raw["protocolSection"],
            "conditionsModule": {
                "conditions": list(
                    reversed(raw["protocolSection"]["conditionsModule"]["conditions"])
                )
            },
        },
    }
    assert normalize_study(reordered).content_hash == normalize_study(raw).content_hash


def test_condition_spelling_variants_share_a_key() -> None:
    assert normalize_condition_name(
        "Relapsing-Remitting  Multiple Sclerosis"
    ) == normalize_condition_name("relapsing-remitting multiple sclerosis")


def test_duplicate_interventions_are_collapsed() -> None:
    study = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT00000002", "briefTitle": "t"},
            "statusModule": {
                "overallStatus": "COMPLETED",
                "lastUpdatePostDateStruct": {"date": "2026-01-02"},
            },
            "armsInterventionsModule": {
                "interventions": [
                    {"type": "DRUG", "name": "Placebo", "description": "arm A"},
                    {"type": "DRUG", "name": "Placebo", "description": "arm B"},
                ]
            },
        }
    }
    assert normalize_study(study).interventions == (InterventionRef("DRUG", "Placebo"),)
