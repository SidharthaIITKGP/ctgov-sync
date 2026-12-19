# Test fixtures

Real ClinicalTrials.gov v2 API responses, saved on 2026-12-19 so tests never touch the network.

- `studies_page.json`: the first page of `GET /studies?query.cond=multiple sclerosis&filter.advanced=AREA[Phase]PHASE2&pageSize=3`,
  as returned, `nextPageToken` included. `test_parses_full_study` hand-checks NCT00623415 from it.
- `studies_50.json`: 50 studies fetched with `filter.ids=...`, chosen so the fixture contains
  the awkward cases: Phase 1/2 and Phase 2/3 trials, missing start dates and enrollment,
  a sponsor shared across trials, collaborators, two spellings of the same condition,
  and repeated interventions.

Both files have `resultsSection` and `documentSection` removed to keep them small (3.8 MB
to 0.9 MB). The normaliser never reads those sections.
