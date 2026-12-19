# Schema

Nine tables in three groups: the trial and its many-to-many attributes, two lookup
tables those attributes point into, and two bookkeeping tables that make the sync
auditable. The source of truth is [`src/ctgov/models.py`](../src/ctgov/models.py).

```mermaid
erDiagram
    trials ||--|{ trial_phases : "has 1..n"
    trials ||--o{ trial_conditions : ""
    conditions ||--o{ trial_conditions : ""
    trials ||--|{ trial_sponsors : "1 lead, 0..n collaborators"
    sponsors ||--o{ trial_sponsors : ""
    trials ||--o{ interventions : ""
    trials ||--o{ trial_changes : ""
    sync_runs ||--o{ trial_changes : ""

    trials {
        text nct_id PK "NCT00623415"
        text brief_title
        text official_title
        text overall_status "indexed"
        text study_type
        int enrollment_count
        text enrollment_type
        date start_date "month-only dates stored as day 1"
        date primary_completion_date
        date completion_date
        date first_posted_date
        date last_update_posted "indexed; the registry's change signal"
        text content_hash "sha256 of the normalised record"
        json raw_json "full study document as fetched"
        timestamp first_seen_at
        timestamp last_synced_at
        timestamp last_changed_at
    }
    trial_phases {
        text nct_id PK, FK
        text phase PK "indexed"
    }
    conditions {
        int id PK
        text name "display form"
        text name_normalized UK "match key"
    }
    trial_conditions {
        text nct_id PK, FK
        int condition_id PK, FK "indexed"
    }
    sponsors {
        int id PK
        text name UK
        text agency_class "INDUSTRY, NIH, OTHER, ..."
    }
    trial_sponsors {
        text nct_id PK, FK
        int sponsor_id PK, FK "indexed"
        text role PK "LEAD or COLLABORATOR"
    }
    interventions {
        text nct_id PK, FK
        text intervention_type PK
        text name PK
    }
    sync_runs {
        int id PK
        timestamp started_at
        timestamp finished_at
        text condition_query
        text phase_query
        text status "RUNNING, SUCCESS, FAILED"
        int api_total_count
        int fetched
        int inserted
        int updated
        int unchanged
        int skipped
        text error
    }
    trial_changes {
        int id PK
        text nct_id FK
        int sync_run_id FK
        text field
        text old_value "JSON"
        text new_value "JSON"
        timestamp changed_at
    }
```

## Tables, one reason each

| Table | Why it exists |
| --- | --- |
| `trials` | One row per registered study. Everything that is one-to-one with a trial is a column here, so a trial is a single row and the common filters need no join. |
| `trial_phases` | A trial can carry two phases: 148 of the 500 MS Phase 2 trials are Phase 1/2 or Phase 2/3. With a join table, `phase = 'PHASE2'` is an exact, indexed match instead of a `LIKE` on a string. |
| `conditions` | Condition names are shared across trials and spelled inconsistently ("Relapsing-remitting Multiple Sclerosis" vs "Relapsing-Remitting Multiple Sclerosis"). One row per normalised name gives one place to match on and keeps the first display form. |
| `trial_conditions` | Trials have several conditions and conditions appear in many trials: many-to-many. |
| `sponsors` | Sponsors recur (Biogen leads 21 of these trials and collaborates on 6 more) and have an attribute of their own, `agency_class`. That makes them an entity, not a string. |
| `trial_sponsors` | Many-to-many with a role. The role is part of the key because the same organisation could be lead on one trial and collaborator on another. |
| `interventions` | Child rows with no lookup table: intervention names are free text ("Placebo", "placebo", "Placebo comparator", "Placebo oral capsule", "IV placebo" all appear) and rarely shared cleanly, so a lookup table would only hold near-duplicates. |
| `sync_runs` | One row per `ctgov sync`. It records what was asked for, what the API said it would return, and the inserted, updated and unchanged counts, which is the evidence that re-syncs are idempotent. |
| `trial_changes` | One row per changed field per changed trial per run. It makes "updates trials that have changed" something you can query, not just a claim. |

## Decisions

1. **Natural key for trials, surrogate keys for lookups.** NCT IDs are designed to be
   permanent and globally unique, and every other table references them. Sponsor
   and condition names are long, and their spelling is not stable, so they get
   integer ids.
2. **Join tables, not comma-joined strings.** Phases, conditions and sponsors are
   many-to-many. Join tables make the required filters exact and indexable, and
   "trials carrying both PHASE2 and PHASE3" becomes a two-line query.
3. **The database enforces the invariants.** Every join table has a composite
   primary key, so a duplicate is an error rather than a silent double count. A
   partial unique index (`UNIQUE (nct_id) WHERE role = 'LEAD'`) means a trial cannot
   have two lead sponsors.
4. **Keep `raw_json`.** A new column can be backfilled from the database instead
   of re-fetching from the API. It costs about 31 KB per trial (16 MB for 500),
   mostly the results section. At registry scale (about 500k trials) I would strip
   `resultsSection` or move raw documents to compressed object storage.
5. **Hash the normalised record, not the raw document.** `content_hash` covers
   exactly the stored fields, so a change to something we don't store (a new
   site location) doesn't trigger a rewrite. Lists are sorted before hashing, so a
   reorder in the registry is not a change either.

## Indexes and the queries they serve

| Index | Query |
| --- | --- |
| `trials(overall_status)` | `--status` |
| `trials(last_update_posted)` | default sort; future incremental sync |
| `trial_phases(phase)` | `--phase` (the PK covers lookups by trial) |
| `trial_conditions(condition_id)`, `conditions(name_normalized)` unique | `--condition` |
| `trial_sponsors(sponsor_id)`, `sponsors(name)` unique | `--sponsor`, top sponsors |
| `trial_changes(nct_id)`, `trial_changes(field, changed_at)` | `ctgov show`, "status changes since date X" |

The condition and sponsor filters are substring matches (`LIKE '%x%'`), which a
B-tree index cannot serve. At 500 trials a scan of a few hundred lookup rows is
instant. At registry scale I would add a trigram index (`pg_trgm`) on PostgreSQL.

## Known simplifications

- **Month-precision dates** (`2007-12`) are stored as the first of the month. That
  applies to 291 of the 500 start dates. A `*_date_precision` column would be the
  fix if durations were computed from them.
- **Sponsor name variants** ("Novartis" and "Novartis Pharmaceuticals") are kept as
  the registry gives them. Deduplication needs a curated alias table, which is a
  judgement call, not a parsing problem.
- **Unknown intervention type** is stored as `UNKNOWN`, because `intervention_type`
  is part of the primary key. The registry always supplied it in this dataset.
