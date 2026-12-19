"""Turn one raw ClinicalTrials.gov v2 study document into a `TrialRecord`.

This is the only module that knows the registry's JSON layout. Every path is
optional in practice, so lookups go through `_dig` and never index directly.

Lists (phases, conditions, sponsors, interventions) are de-duplicated and
sorted here. The database stores them as sets, so the record does too; that
also means a registry edit that only reorders a list does not count as a change.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date
from typing import Any

LEAD = "LEAD"
COLLABORATOR = "COLLABORATOR"

_PARTIAL_DATE = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$")


class NormalizationError(ValueError):
    """The study lacks a field the schema cannot do without."""


@dataclass(frozen=True, slots=True)
class SponsorRef:
    name: str
    agency_class: str | None
    role: str  # LEAD or COLLABORATOR


@dataclass(frozen=True, slots=True)
class InterventionRef:
    intervention_type: str  # "UNKNOWN" when the registry omits it; part of the primary key
    name: str


@dataclass(frozen=True, slots=True)
class TrialRecord:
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
    phases: tuple[str, ...]
    conditions: tuple[str, ...]
    sponsors: tuple[SponsorRef, ...]
    interventions: tuple[InterventionRef, ...]
    raw_json: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def stored_fields(self) -> dict[str, Any]:
        """Every field the database stores, as JSON-safe values. Both the hash and the
        field-level diff are computed from this, so they can never disagree."""
        return {
            f.name: _jsonable(getattr(self, f.name)) for f in fields(self) if f.name != "raw_json"
        }

    @property
    def content_hash(self) -> str:
        payload = json.dumps(self.stored_fields(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    @property
    def lead_sponsor(self) -> SponsorRef | None:
        return next((s for s in self.sponsors if s.role == LEAD), None)


def normalize_study(raw: dict[str, Any]) -> TrialRecord:
    """Map one study document to a TrialRecord. Raises NormalizationError only when a
    field the `trials` table declares NOT NULL is missing."""
    proto = _dig(raw, "protocolSection") or {}
    ident = _dig(proto, "identificationModule") or {}
    status = _dig(proto, "statusModule") or {}
    design = _dig(proto, "designModule") or {}

    nct_id = _text(ident.get("nctId"))
    if not nct_id:
        raise NormalizationError("study has no identificationModule.nctId")
    brief_title = _text(ident.get("briefTitle"))
    if brief_title is None:
        raise NormalizationError(f"{nct_id}: missing briefTitle")
    overall_status = _text(status.get("overallStatus"))
    if overall_status is None:
        raise NormalizationError(f"{nct_id}: missing overallStatus")
    last_update_posted = parse_partial_date(_dig(status, "lastUpdatePostDateStruct", "date"))
    if last_update_posted is None:
        raise NormalizationError(f"{nct_id}: missing lastUpdatePostDateStruct.date")

    return TrialRecord(
        nct_id=nct_id,
        brief_title=brief_title,
        official_title=_text(ident.get("officialTitle")),
        overall_status=overall_status,
        study_type=_text(design.get("studyType")),
        enrollment_count=_int(_dig(design, "enrollmentInfo", "count")),
        enrollment_type=_text(_dig(design, "enrollmentInfo", "type")),
        start_date=parse_partial_date(_dig(status, "startDateStruct", "date")),
        primary_completion_date=parse_partial_date(
            _dig(status, "primaryCompletionDateStruct", "date")
        ),
        completion_date=parse_partial_date(_dig(status, "completionDateStruct", "date")),
        first_posted_date=parse_partial_date(_dig(status, "studyFirstPostDateStruct", "date")),
        last_update_posted=last_update_posted,
        phases=tuple(sorted({p for p in map(_text, _list(design.get("phases"))) if p})),
        conditions=_conditions(_list(_dig(proto, "conditionsModule", "conditions"))),
        sponsors=_sponsors(_dig(proto, "sponsorCollaboratorsModule") or {}),
        interventions=_interventions(
            _list(_dig(proto, "armsInterventionsModule", "interventions"))
        ),
        raw_json=raw,
    )


def parse_partial_date(value: Any) -> date | None:
    """`2024-03-15` -> that day; `2024-03` -> 2024-03-01 (month precision stored as day 1);
    anything else -> None."""
    if not isinstance(value, str):
        return None
    match = _PARTIAL_DATE.match(value.strip())
    if not match:
        return None
    year, month, day = match.groups()
    try:
        return date(int(year), int(month), int(day or 1))
    except ValueError:
        return None


def normalize_condition_name(name: str) -> str:
    """The matching key for a condition: whitespace collapsed, case folded."""
    return " ".join(name.split()).casefold()


def _conditions(values: list[Any]) -> tuple[str, ...]:
    by_key: dict[str, str] = {}
    for value in values:
        name = _text(value)
        if name:
            by_key.setdefault(normalize_condition_name(name), name)
    return tuple(by_key[k] for k in sorted(by_key))


def _sponsors(module: dict[str, Any]) -> tuple[SponsorRef, ...]:
    found: dict[tuple[str, str], SponsorRef] = {}
    entries = [(module.get("leadSponsor"), LEAD)]
    entries += [(c, COLLABORATOR) for c in _list(module.get("collaborators"))]
    for entry, role in entries:
        if not isinstance(entry, dict):
            continue
        name = _text(entry.get("name"))
        if name:
            found.setdefault((name, role), SponsorRef(name, _text(entry.get("class")), role))
    return tuple(sorted(found.values(), key=lambda s: (s.role != LEAD, s.name.casefold(), s.name)))


def _interventions(values: list[Any]) -> tuple[InterventionRef, ...]:
    found = {
        InterventionRef(_text(v.get("type")) or "UNKNOWN", name)
        for v in values
        if isinstance(v, dict) and (name := _text(v.get("name")))
    }
    return tuple(sorted(found, key=lambda i: (i.intervention_type, i.name.casefold(), i.name)))


def _dig(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _jsonable(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [_jsonable(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    return value
