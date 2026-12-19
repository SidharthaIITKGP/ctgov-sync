# ctgov-sync

[![CI](https://github.com/SidharthaIITKGP/ctgov-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/SidharthaIITKGP/ctgov-sync/actions/workflows/ci.yml)

A small service that pulls clinical trials from the [ClinicalTrials.gov v2 API](https://clinicaltrials.gov/data-api/api)
for one condition and phase, stores them in a normalised SQL database, and re-syncs
without creating duplicates. It updates only the trials that changed and records
what changed. By default it syncs **Phase 2 trials in multiple sclerosis**: 500
trials, 148 of which are registered as Phase 1/2 or Phase 2/3. Those multi-phase
trials shaped the schema.

Python 3.12 · httpx · SQLAlchemy 2 (SQLite by default, PostgreSQL via one env var) ·
Typer CLI · FastAPI · pytest. No test touches the network.

## Quickstart

```bash
git clone https://github.com/SidharthaIITKGP/ctgov-sync && cd ctgov-sync
uv sync                                   # Python 3.12 env from uv.lock
uv run ctgov sync                         # ~5 s: 500 inserted
uv run ctgov sync                         # again: 0 inserted, 0 updated, 500 unchanged
uv run ctgov query --phase PHASE2 --status RECRUITING --sponsor-role LEAD --sponsor university
uv run pytest                             # 58 tests, ~2 s, offline
```

No `uv`? `pip install -e . && ctgov sync` works too.

## What a sync does

1. Opens a `sync_runs` row with status `RUNNING`.
2. Requests `GET /studies?query.cond="multiple sclerosis"&filter.advanced=AREA[Phase]PHASE2&pageSize=1000`
   and follows `nextPageToken` until it runs out. It pauses 0.2 s between pages
   and retries 429/5xx and network errors with exponential backoff, honouring
   `Retry-After`.
3. For each page:
   1. Normalises every study into a `TrialRecord` and computes its content hash.
      Studies that fail the **client-side phase guard** (`PHASE2 in phases`) or lack
      a required field are skipped and counted.
   2. Loads the stored `(nct_id, content_hash)` pairs for the page in one query.
   3. Sorts each record into one of three cases:
      - **new**: insert it.
      - **hash differs**: write the field-level diff to `trial_changes`, update
        the row, and replace its child rows.
      - **hash equal**: touch `last_synced_at` only.
   4. Commits the page as **one transaction**.
4. Closes the run as `SUCCESS` with its counts, or `FAILED` with the error and the
   page it failed on. Pages already committed stay committed, and re-running is
   always safe.

Two consecutive runs, real output:

```text
$ uv run ctgov sync
20:45:23 INFO    sync run 1: condition='"multiple sclerosis"' phase=PHASE2
20:45:26 INFO    page 1: 500 fetched, 500 inserted, 0 updated, 0 unchanged, 0 skipped (500/500 studies)
20:45:26 INFO    sync run 1 done: 500 fetched, 500 inserted, 0 updated, 0 unchanged, 0 skipped
Run 1 ("multiple sclerosis", PHASE2): 500 inserted, 0 updated, 0 unchanged, 0 skipped of 500 fetched (API total 500)

$ uv run ctgov sync
20:45:27 INFO    sync run 2: condition='"multiple sclerosis"' phase=PHASE2
20:45:30 INFO    page 1: 500 fetched, 0 inserted, 0 updated, 500 unchanged, 0 skipped (500/500 studies)
20:45:30 INFO    sync run 2 done: 500 fetched, 0 inserted, 0 updated, 500 unchanged, 0 skipped
Run 2 ("multiple sclerosis", PHASE2): 0 inserted, 0 updated, 500 unchanged, 0 skipped of 500 fetched (API total 500)
```

**Why the condition is quoted.** My first sync used `query.cond=multiple sclerosis`
and returned 584 trials. When I profiled them, 86 never mentioned multiple
sclerosis in their conditions, keywords or MeSH terms. They were ALS, systemic
sclerosis and tuberous sclerosis trials, because the registry's Essie search
matches the words separately. Quoting the phrase gives 500. The 84 trials the
first run had stored were not deleted; `ctgov stats` lists them as "not seen by
the latest sync" (see [Deletions](#deletions)).

## Schema

Nine tables: `trials`, three many-to-many attributes (phases, conditions,
sponsors), interventions, and two bookkeeping tables. Full diagram, every
column, and the index-to-query mapping: **[docs/schema.md](docs/schema.md)**.

```mermaid
erDiagram
    trials ||--|{ trial_phases : ""
    trials ||--o{ trial_conditions : ""
    conditions ||--o{ trial_conditions : ""
    trials ||--|{ trial_sponsors : "role: LEAD / COLLABORATOR"
    sponsors ||--o{ trial_sponsors : ""
    trials ||--o{ interventions : ""
    trials ||--o{ trial_changes : ""
    sync_runs ||--o{ trial_changes : ""
```

| Table | Why |
| --- | --- |
| `trials` | One row per study, keyed by NCT ID. All one-to-one fields: titles, status, enrollment, five dates, plus `content_hash`, `raw_json` and three sync timestamps. |
| `trial_phases` | A trial can have two phases (148 of 500 do). A join table makes `phase = 'PHASE2'` exact and indexed. |
| `conditions` / `trial_conditions` | Many-to-many. Conditions are matched on a normalised name, so "Relapsing-remitting MS" and "Relapsing-Remitting MS" are one row. |
| `sponsors` / `trial_sponsors` | Sponsors recur and carry `agency_class` (INDUSTRY, NIH, ...), so they are an entity. The role is part of the key. |
| `interventions` | Child rows. No lookup table, because names are free text ("Placebo", "placebo", "IV placebo"). |
| `sync_runs` | One row per run, with what was asked, what the API promised, and the counts. |
| `trial_changes` | One row per changed field per trial per run, with old and new values. |

The decisions I would defend first:

1. **NCT ID as the natural primary key; surrogate ids for sponsors and conditions.**
   NCT IDs are designed to be permanent. Organisation and condition names are
   long, and their spelling drifts.
2. **No comma-joined strings.** Phases, conditions and sponsors are many-to-many,
   so they are join tables with composite primary keys. Filters are exact, and a
   duplicate row is a database error, not a silent double count. A partial unique
   index also guarantees at most one `LEAD` sponsor per trial.
3. **Keep `raw_json`.** A new field can be backfilled from the database without
   re-fetching. It is the largest column (about 31 KB per trial), and I chose that
   cost on purpose.

## Change detection

`content_hash` is the SHA-256 of the normalised record: every stored field,
including the sorted lists of phases, conditions, sponsors and interventions, and
excluding `raw_json` and the timestamps. A sync rewrites a trial only when the
hash differs.

**Why a hash and not `last_update_posted`.** The registry's update date is a
useful signal, but it has day granularity, and it moves when fields I don't store
change (a new site, a results upload). The hash is exact for this schema: it
changes when, and only when, something I store changes. It also stays stable when
the registry merely reorders a list. I still store `last_update_posted`: it is
the default sort, and it is what an incremental sync would filter on.

**What gets recorded.** For each changed trial, the stored raw document and the
new one are both normalised with the same code and compared field by field. Each
difference becomes a `trial_changes` row, with old and new values as JSON. Lists
are recorded as whole sets.

```bash
uv run ctgov changes --field overall_status --since 2026-12-01   # status changes since a date
uv run ctgov show NCT07220252                                     # one trial + its history
```

**Child rows on update** (phases, conditions, sponsors, interventions) are deleted
and re-inserted for that trial inside the page transaction. The registry is the
source of truth, each set is small, and replacing is simpler than diffing while
being just as correct. The field-level history is already in `trial_changes`.

### Deletions

Nothing is deleted. A trial can stop matching the query, for example when its
phase or conditions are edited. In that case `last_synced_at` falls behind the
latest successful run, and `ctgov stats` lists it. Deleting would throw away
history on the strength of one API response. Flagging it keeps the decision with
a person.

### Failure

The transaction is per page: one bad page loses that page, not the whole run, and
per-page commits are much faster than per-trial ones. A failed page rolls back
completely, so there are no half-written trials. The run is marked `FAILED` with
the page number, and the next run picks everything up because every step is
idempotent. `test_failed_page_rolls_back` proves this by injecting an exception
between a page's trial rows and its child rows.

## Querying

The four required filters are optional and combine with AND. Repeating `--phase`
or `--status` means OR within that filter. The many-to-many filters are `EXISTS`
subqueries, not joins, so a trial with three matching conditions comes back once,
without `DISTINCT`.

| Filter | Matching |
| --- | --- |
| `--condition` | case-insensitive substring of a condition name |
| `--phase` | exact enum, repeatable; `phase2` is rejected with the valid list |
| `--status` | exact enum, repeatable |
| `--sponsor` | case-insensitive substring of a sponsor name; `--sponsor-role LEAD` narrows it |

```bash
uv run ctgov query --condition progressive --phase PHASE3 --status RECRUITING --status ACTIVE_NOT_RECRUITING
uv run ctgov query --sponsor biogen --sponsor-role LEAD --json     # machine-readable
uv run ctgov stats                                                 # runs, breakdowns, top sponsors, dropped trials
```

```text
$ uv run ctgov show NCT07220252
NCT07220252  Study to Assess Effects of Ublituximab in Pediatric Participants With Relapsing Forms of Multiple Sclerosis
Status                         RECRUITING
Phases                         PHASE2, PHASE3
Enrollment                     240 (ESTIMATED)
Start                          2026-07-01
Last update posted             2026-12-17
Conditions                     Relapsing Multiple Sclerosis
Sponsors                       TG Therapeutics, Inc. [lead, INDUSTRY]
Interventions                  Fingolimod (drug); Placebo (drug); Ublituximab (drug)
```

### REST API

`uv run ctgov serve` starts a read-only API over the same query functions, with
Swagger UI at <http://127.0.0.1:8000/docs>.

```text
GET /trials?condition=relapsing&phase=PHASE2&phase=PHASE3&status=RECRUITING&sponsor=university&limit=20&offset=0
GET /trials/{nct_id}
GET /trials/{nct_id}/changes
GET /sync-runs
```

### SQL

Every one of these runs unchanged on SQLite and PostgreSQL.

```sql
-- Recruiting trials whose lead sponsor is industry (15)
SELECT t.nct_id, s.name AS lead_sponsor, t.brief_title
FROM trials t
JOIN trial_sponsors ts ON ts.nct_id = t.nct_id AND ts.role = 'LEAD'
JOIN sponsors s        ON s.id = ts.sponsor_id
WHERE t.overall_status = 'RECRUITING' AND s.agency_class = 'INDUSTRY'
ORDER BY t.last_update_posted DESC;

-- Top sponsors, lead vs collaborator (Biogen 21 / 6; National MS Society 1 / 25)
SELECT s.name,
       SUM(CASE WHEN ts.role = 'LEAD' THEN 1 ELSE 0 END)         AS as_lead,
       SUM(CASE WHEN ts.role = 'COLLABORATOR' THEN 1 ELSE 0 END) AS as_collaborator
FROM sponsors s JOIN trial_sponsors ts ON ts.sponsor_id = s.id
GROUP BY s.id, s.name
ORDER BY COUNT(*) DESC
LIMIT 10;

-- Status changes recorded by the most recent successful sync
SELECT c.nct_id, c.old_value, c.new_value, c.changed_at
FROM trial_changes c
WHERE c.field = 'overall_status'
  AND c.sync_run_id = (SELECT MAX(id) FROM sync_runs WHERE status = 'SUCCESS');

-- Phase 2/3 trials: why phases are a table, not a string (44)
SELECT t.nct_id, t.overall_status, t.brief_title
FROM trials t
WHERE EXISTS (SELECT 1 FROM trial_phases p WHERE p.nct_id = t.nct_id AND p.phase = 'PHASE2')
  AND EXISTS (SELECT 1 FROM trial_phases p WHERE p.nct_id = t.nct_id AND p.phase = 'PHASE3');
```

## Configuration

Everything is optional. Settings come from the environment or a `.env` file (see
[.env.example](.env.example)).

| Variable | Default |
| --- | --- |
| `DATABASE_URL` | `sqlite:///ctgov.db` |
| `CTGOV_CONDITION` | `"multiple sclerosis"` (quotes included) |
| `CTGOV_PHASE` | `PHASE2` |
| `CTGOV_PAGE_SIZE` | `1000` (the API maximum) |

The condition and phase are configuration, not constants. A second dataset is one
command, best kept in its own database:
`uv run ctgov --db sqlite:///psoriasis.db sync --condition psoriasis --phase PHASE3`.

**PostgreSQL:**

```bash
docker compose up -d --wait
export DATABASE_URL=postgresql+psycopg://ctgov:ctgov@localhost:5433/ctgov
uv sync --extra postgres && uv run ctgov sync
```

Three small pieces are dialect-aware: the insert-if-absent used for the sponsor and
condition lookups (`ON CONFLICT DO NOTHING`, which both databases support), the
partial unique index on lead sponsors, and `raw_json`, which is `JSONB` on
PostgreSQL. Everything else is portable SQLAlchemy Core.

## Tests

```bash
uv run pytest          # 58 tests, ~2 s, in-memory SQLite
make test-pg           # the same suite against PostgreSQL in Docker
```

CI is set up to run lint and the suite on both database backends on every push.

| File | What it proves |
| --- | --- |
| `test_normalize.py` | Every mapped field, hand-checked against a real study. Missing modules give nulls, not crashes. Partial dates parse. The hash is stable, ignores `raw_json`, and ignores list order. |
| `test_repo_upsert.py` | First sync inserts all. **Second sync is idempotent: 0 inserted, 0 updated, 50 unchanged, and identical row counts in every table.** A change updates one row and logs old and new values. Child rows are replaced, not duplicated. Shared sponsors and spelling variants map to one row. The schema rejects a second lead sponsor. |
| `test_sync.py` | Two runs give inserted-then-unchanged counts in `sync_runs`. The phase guard skips off-phase studies. **A failure mid-page rolls the page back, marks the run FAILED, and a re-run recovers.** |
| `test_queries.py` | Each filter, and combinations of them, checked against a plain-Python re-implementation over 50 real studies. A multi-phase trial matches either phase exactly once. LIKE wildcards in user input are literal. Ordering and pagination. |
| `test_client.py` | Page-token following and parameters (respx-mocked). Retry on 429 honours `Retry-After`. Backoff on 5xx and network errors. Gives up after 3 attempts. No retry on 4xx. |
| `test_interfaces.py` | CLI `--json` output, enum validation, `show` and `stats`, every API endpoint, and registry text printed literally rather than as terminal markup. |

The fixtures are real API responses ([tests/fixtures/](tests/fixtures/README.md)),
chosen to include the awkward cases. To check that the key tests can fail, I broke
the hash comparison and the child-row delete on purpose. The idempotency,
change-log and child-row tests each failed as they should.

## Adding a field

This is the change the design is meant to make cheap. Take eligibility sex as an
example:

1. `models.py`: add `Column("sex", String(8))` to `trials`. There are no
   migrations, so an existing database also needs
   `ALTER TABLE trials ADD COLUMN sex VARCHAR(8)`.
2. `normalize.py`: add `sex: str | None` to `TrialRecord` and fill it from
   `_dig(proto, "eligibilityModule", "sex")`. It is now automatically part of
   the hash and the diff.
3. `repo.py`: add it to `_trial_row`. `queries.py`: add it to `TrialOut` so the
   CLI and API return it.
4. Backfill from `raw_json` with no API call:
   `UPDATE trials SET sex = json_extract(raw_json, '$.protocolSection.eligibilityModule.sex')`
   on SQLite, or `raw_json #>> '{protocolSection,eligibilityModule,sex}'` on
   PostgreSQL.
5. One assertion in `test_parses_full_study`.

One consequence to expect: the stored hashes were computed without the new field,
so the next sync counts every trial as updated once. `trial_changes` stays empty
for them, because the diff normalises the old and new documents with the same
code, so the old side has the field too.

A list field such as locations or outcomes follows the `interventions` pattern: a
child table, plus one line each in `_write_children` and `CHILD_TABLES`.

## Limits and next steps

- **Full sync every time.** About 5 s for 500 trials is fine at this size. The next
  step is an incremental mode that filters on
  `AREA[LastUpdatePostDate]RANGE[<last successful run>,MAX]`, with a full sync
  weekly to catch anything that dropped out.
- **No migrations.** `create_all` builds the schema. A long-lived deployment
  would use Alembic, starting from one initial migration.
- **Sponsor name variants are not merged.** "Novartis" (4 trials) and "Novartis
  Pharmaceuticals" (13) are separate rows. Merging needs a curated
  `sponsor_aliases` table. That is a judgement call I left out deliberately
  rather than guess at.
- **Month-precision dates are stored as day 1.** 291 of 500 start dates are
  month-only. Before anyone computes durations from them, I would add a
  `*_date_precision` column.
- **Not modelled:** locations, outcomes, eligibility, arms, and results. They are
  all in `raw_json`, ready to backfill.
- **Substring filters scan.** `LIKE '%x%'` cannot use a B-tree index. That is fine
  at this size; at registry scale I would add a `pg_trgm` index.
- **One query per database for stale detection.** "Not seen by the latest run"
  assumes a database holds one (condition, phase) dataset. Several datasets in
  one database would need a `trial_queries` link table.
- **`raw_json` is large** (16 MB for 500 trials, mostly `resultsSection`). At
  500k trials I would strip results or move raw documents to compressed object
  storage.

## Project layout

```text
src/ctgov/
  client.py      API client: pagination, retries. Knows nothing about the database.
  normalize.py   raw JSON -> TrialRecord, partial dates, content hash. The only module that knows JSON paths.
  models.py      the schema (SQLAlchemy Core tables) and the enums
  repo.py        write side: idempotent upsert, change log, sync-run rows
  queries.py     read side: filters, trial lookup, stats; the API's response models
  sync.py        orchestration: pages -> records -> one transaction per page
  cli.py         Typer CLI;  api.py  FastAPI;  db.py  engine;  config.py  settings
tests/           58 tests over real API fixtures, no network
docs/schema.md   ER diagram and the reasoning behind each table
```

## How I worked

I planned the schema, the sync semantics and the test list first, then built it
with Claude Code as a pair: it drafted most of the code and tests from that plan,
and I reviewed every change and ran everything against the real API. Two things it
got wrong that the tests or a real run caught: `dict()` over a SQLAlchemy result
(results have a `.keys()` method, so `dict()` treats them as a mapping), and
registry text such as `[lead, INDUSTRY]` being swallowed as terminal markup. The
quoted-condition finding came from profiling the first real sync rather than
trusting the count.
