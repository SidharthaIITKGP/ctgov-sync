"""Read-only REST API over the same query functions the CLI uses.

Run with `ctgov serve`, or `uvicorn ctgov.api:create_app --factory`. Swagger UI at /docs.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import Connection, Engine

from ctgov import __version__
from ctgov.config import Settings
from ctgov.db import init_db, make_engine
from ctgov.models import Phase, SponsorRole, Status
from ctgov.queries import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    ChangeOut,
    SyncRunOut,
    TrialFilters,
    TrialOut,
    count_trials,
    get_trial,
    list_changes,
    list_sync_runs,
    query_trials,
)


class TrialPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[TrialOut]


def _connection(request: Request) -> Iterator[Connection]:
    with request.app.state.engine.connect() as conn:
        yield conn


Conn = Annotated[Connection, Depends(_connection)]
router = APIRouter()


@router.get("/trials", response_model=TrialPage)
def list_trials(
    conn: Conn,
    condition: str | None = None,
    phase: Annotated[list[Phase] | None, Query()] = None,
    status: Annotated[list[Status] | None, Query()] = None,
    sponsor: str | None = None,
    sponsor_role: SponsorRole | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TrialPage:
    """Filters combine with AND; repeated `phase` or `status` values combine with OR."""
    filters = TrialFilters(
        condition=condition,
        phases=tuple(p.value for p in phase or ()),
        statuses=tuple(s.value for s in status or ()),
        sponsor=sponsor,
        sponsor_role=sponsor_role.value if sponsor_role else None,
    )
    return TrialPage(
        total=count_trials(conn, filters),
        limit=limit,
        offset=offset,
        items=query_trials(conn, filters, limit=limit, offset=offset),
    )


@router.get("/trials/{nct_id}", response_model=TrialOut)
def trial(conn: Conn, nct_id: str) -> TrialOut:
    found = get_trial(conn, nct_id.upper())
    if found is None:
        raise HTTPException(status_code=404, detail=f"{nct_id} not found")
    return found


@router.get("/trials/{nct_id}/changes", response_model=list[ChangeOut])
def trial_changes(conn: Conn, nct_id: str) -> list[ChangeOut]:
    return list_changes(conn, nct_id=nct_id.upper())


@router.get("/sync-runs", response_model=list[SyncRunOut])
def sync_runs(conn: Conn, limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[SyncRunOut]:
    return list_sync_runs(conn, limit=limit)


def create_app(engine: Engine | None = None) -> FastAPI:
    if engine is None:
        engine = make_engine(Settings().database_url)
        init_db(engine)
    app = FastAPI(
        title="ctgov-sync",
        version=__version__,
        description="Clinical trials synced from ClinicalTrials.gov. Read-only.",
    )
    app.state.engine = engine
    app.include_router(router)
    return app
