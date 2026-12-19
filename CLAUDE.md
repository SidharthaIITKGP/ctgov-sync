# Project rules for Claude Code sessions

- Read README.md and docs/schema.md first; they hold the design decisions and their reasons.
- Python 3.12, uv, ruff, SQLAlchemy 2.x Core, Typer, FastAPI, pytest. No new frameworks without asking.
- Keep the layers one-directional: client -> normalize -> repo / queries -> sync -> cli / api.
  Only normalize.py knows JSON paths; only repo.py and queries.py write or read SQL.
- Never call the live ClinicalTrials.gov API from tests. Use tests/fixtures; when unsure of a
  JSON path, read tests/fixtures/studies_page.json instead of guessing.
- A new stored field goes in models.py, TrialRecord, `_trial_row`, and TrialOut, and gets one test.
- `make lint test` must pass before a change is shown. Do not commit; the author commits.
- Type hints on every function. Docstrings only where the why is not obvious.
