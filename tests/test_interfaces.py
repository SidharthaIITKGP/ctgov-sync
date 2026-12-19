"""Smoke tests for the two interfaces (CLI and REST) over a file-backed SQLite database."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ctgov.api import create_app
from ctgov.cli import app as cli
from ctgov.db import init_db, make_engine
from ctgov.sync import run_sync
from tests.helpers import FakeSource


@pytest.fixture
def db_url(tmp_path: Path, raw_studies: list) -> str:
    url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = make_engine(url)
    init_db(engine)
    run_sync(engine, FakeSource(raw_studies), condition="multiple sclerosis", phase="PHASE2")
    engine.dispose()
    return url


def test_cli_query_json_output(db_url: str) -> None:
    result = CliRunner().invoke(
        cli, ["--db", db_url, "query", "--phase", "PHASE3", "--status", "COMPLETED", "--json"]
    )

    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["total"] == len(body["items"]) > 0
    assert all(
        "PHASE3" in t["phases"] and t["overall_status"] == "COMPLETED" for t in body["items"]
    )


def test_cli_rejects_unknown_phase(db_url: str) -> None:
    result = CliRunner().invoke(cli, ["--db", db_url, "query", "--phase", "phase2"])
    assert result.exit_code != 0


def test_cli_show_and_stats(db_url: str, raw_studies: list) -> None:
    nct_id = raw_studies[0]["protocolSection"]["identificationModule"]["nctId"]
    runner = CliRunner()

    shown = runner.invoke(cli, ["--db", db_url, "show", nct_id, "--json"])
    missing = runner.invoke(cli, ["--db", db_url, "show", "NCT99999999"])
    stats = runner.invoke(cli, ["--db", db_url, "stats", "--json"])

    assert shown.exit_code == 0
    assert json.loads(shown.stdout)["nct_id"] == nct_id
    assert missing.exit_code == 1
    assert stats.exit_code == 0
    assert json.loads(stats.stdout)["sync_runs"][0]["inserted"] == 50


def test_api_endpoints(db_url: str, raw_studies: list) -> None:
    client = TestClient(create_app(make_engine(db_url)))
    nct_id = raw_studies[0]["protocolSection"]["identificationModule"]["nctId"]

    listing = client.get("/trials", params=[("phase", "PHASE1"), ("phase", "PHASE3"), ("limit", 5)])
    assert listing.status_code == 200
    body = listing.json()
    assert len(body["items"]) == 5
    assert body["total"] > 5
    assert all({"PHASE1", "PHASE3"} & set(t["phases"]) for t in body["items"])

    assert client.get(f"/trials/{nct_id}").json()["nct_id"] == nct_id
    assert client.get("/trials/NCT99999999").status_code == 404
    assert client.get(f"/trials/{nct_id}/changes").json() == []
    assert client.get("/sync-runs").json()[0]["status"] == "SUCCESS"
    assert client.get("/trials", params={"phase": "BOGUS"}).status_code == 422


def test_cli_prints_registry_text_literally(db_url: str, raw_studies: list) -> None:
    # Rich would swallow "[lead, OTHER]" as markup if the console parsed it.
    nct_id = raw_studies[0]["protocolSection"]["identificationModule"]["nctId"]
    result = CliRunner().invoke(cli, ["--db", db_url, "show", nct_id])
    assert result.exit_code == 0
    assert "[lead, " in result.stdout
