"""Database schema, as SQLAlchemy Core tables. See docs/schema.md for the reasoning.

One table per entity, a join table wherever the registry's relationship is
many-to-many, and a composite primary key on every join table so a duplicate
row is a database error rather than a silent bug.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import (
    JSON,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB


class Phase(StrEnum):
    EARLY_PHASE1 = "EARLY_PHASE1"
    PHASE1 = "PHASE1"
    PHASE2 = "PHASE2"
    PHASE3 = "PHASE3"
    PHASE4 = "PHASE4"
    NA = "NA"


class Status(StrEnum):
    ACTIVE_NOT_RECRUITING = "ACTIVE_NOT_RECRUITING"
    COMPLETED = "COMPLETED"
    ENROLLING_BY_INVITATION = "ENROLLING_BY_INVITATION"
    NOT_YET_RECRUITING = "NOT_YET_RECRUITING"
    RECRUITING = "RECRUITING"
    SUSPENDED = "SUSPENDED"
    TERMINATED = "TERMINATED"
    WITHDRAWN = "WITHDRAWN"
    UNKNOWN = "UNKNOWN"
    AVAILABLE = "AVAILABLE"
    NO_LONGER_AVAILABLE = "NO_LONGER_AVAILABLE"
    TEMPORARILY_NOT_AVAILABLE = "TEMPORARILY_NOT_AVAILABLE"
    APPROVED_FOR_MARKETING = "APPROVED_FOR_MARKETING"
    WITHHELD = "WITHHELD"


class SponsorRole(StrEnum):
    LEAD = "LEAD"
    COLLABORATOR = "COLLABORATOR"


metadata = MetaData()

# JSONB on PostgreSQL (indexable, compact), JSON-as-TEXT on SQLite.
RawJSON = JSON().with_variant(JSONB(), "postgresql")
Timestamp = DateTime(timezone=True)


def _trial_fk() -> ForeignKey:
    return ForeignKey("trials.nct_id", ondelete="CASCADE")


trials = Table(
    "trials",
    metadata,
    # The registry's own identifier is stable and globally unique, so it is the key.
    Column("nct_id", String(16), primary_key=True),
    Column("brief_title", Text, nullable=False),
    Column("official_title", Text),
    Column("overall_status", String(32), nullable=False),
    Column("study_type", String(32)),
    Column("enrollment_count", Integer),
    Column("enrollment_type", String(16)),
    # Month-only registry dates ("2024-03") are stored as the 1st of the month.
    Column("start_date", Date),
    Column("primary_completion_date", Date),
    Column("completion_date", Date),
    Column("first_posted_date", Date),
    Column("last_update_posted", Date, nullable=False),
    # sha256 over the normalised record; decides whether a sync rewrites the row.
    Column("content_hash", String(64), nullable=False),
    # The full study document as fetched, so new columns can be backfilled without the API.
    Column("raw_json", RawJSON, nullable=False),
    Column("first_seen_at", Timestamp, nullable=False),
    Column("last_synced_at", Timestamp, nullable=False),
    Column("last_changed_at", Timestamp, nullable=False),
    Index("ix_trials_overall_status", "overall_status"),
    Index("ix_trials_last_update_posted", "last_update_posted"),
)

trial_phases = Table(
    "trial_phases",
    metadata,
    Column("nct_id", String(16), _trial_fk(), primary_key=True),
    Column("phase", String(16), primary_key=True),
    Index("ix_trial_phases_phase", "phase"),
)

sponsors = Table(
    "sponsors",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False, unique=True),
    Column("agency_class", String(16)),
)

trial_sponsors = Table(
    "trial_sponsors",
    metadata,
    Column("nct_id", String(16), _trial_fk(), primary_key=True),
    Column("sponsor_id", Integer, ForeignKey("sponsors.id"), primary_key=True),
    Column("role", String(16), primary_key=True),
    Index("ix_trial_sponsors_sponsor_id", "sponsor_id"),
    # A trial has exactly one lead sponsor; the database enforces "at most one".
    Index(
        "uq_trial_sponsors_one_lead",
        "nct_id",
        unique=True,
        sqlite_where=text("role = 'LEAD'"),
        postgresql_where=text("role = 'LEAD'"),
    ),
)

conditions = Table(
    "conditions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),  # display form, first spelling seen
    Column("name_normalized", Text, nullable=False, unique=True),  # what queries match on
)

trial_conditions = Table(
    "trial_conditions",
    metadata,
    Column("nct_id", String(16), _trial_fk(), primary_key=True),
    Column("condition_id", Integer, ForeignKey("conditions.id"), primary_key=True),
    Index("ix_trial_conditions_condition_id", "condition_id"),
)

# No lookup table: intervention names are free text and rarely shared cleanly across trials.
interventions = Table(
    "interventions",
    metadata,
    Column("nct_id", String(16), _trial_fk(), primary_key=True),
    Column("intervention_type", String(32), primary_key=True),
    Column("name", Text, primary_key=True),
)

sync_runs = Table(
    "sync_runs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", Timestamp, nullable=False),
    Column("finished_at", Timestamp),
    Column("condition_query", Text, nullable=False),
    Column("phase_query", String(16), nullable=False),
    Column("status", String(16), nullable=False),  # RUNNING / SUCCESS / FAILED
    Column("api_total_count", Integer),  # what the API said it would return
    Column("fetched", Integer, nullable=False, server_default="0"),
    Column("inserted", Integer, nullable=False, server_default="0"),
    Column("updated", Integer, nullable=False, server_default="0"),
    Column("unchanged", Integer, nullable=False, server_default="0"),
    Column("skipped", Integer, nullable=False, server_default="0"),
    Column("error", Text),
)

trial_changes = Table(
    "trial_changes",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("nct_id", String(16), _trial_fk(), nullable=False),
    Column("sync_run_id", Integer, ForeignKey("sync_runs.id"), nullable=False),
    Column("field", String(64), nullable=False),
    Column("old_value", Text),  # JSON-encoded
    Column("new_value", Text),  # JSON-encoded
    Column("changed_at", Timestamp, nullable=False),
    Index("ix_trial_changes_nct_id", "nct_id"),
    Index("ix_trial_changes_field_changed_at", "field", "changed_at"),
)
