"""Command-line interface: `ctgov sync | query | show | changes | stats | serve`."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Annotated, Any

import typer
from pydantic import BaseModel
from rich.console import Console
from rich.table import Table
from rich.text import Text
from sqlalchemy import Engine

from ctgov.client import CtGovClient
from ctgov.config import Settings
from ctgov.db import init_db, make_engine
from ctgov.models import Phase, SponsorRole, Status
from ctgov.queries import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    TrialFilters,
    count_trials,
    get_trial,
    list_changes,
    list_sync_runs,
    phase_combination_counts,
    query_trials,
    stale_trials,
    status_counts,
    top_sponsors,
)
from ctgov.sync import run_sync

app = typer.Typer(
    help="Sync ClinicalTrials.gov studies into a normalised database and query them.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
# markup=False: registry text such as "[lead, INDUSTRY]" or a title with brackets must
# print literally, never be parsed as rich styling. Styles are applied with style= instead.
console = Console(markup=False, highlight=False)

JsonFlag = Annotated[bool, typer.Option("--json", help="Print JSON instead of a table.")]


@app.callback()
def main(
    ctx: typer.Context,
    db: Annotated[
        str | None,
        typer.Option("--db", help="SQLAlchemy URL. Default: $DATABASE_URL or sqlite:///ctgov.db"),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    if db:
        settings = settings.model_copy(update={"database_url": db})
    ctx.obj = settings


@app.command()
def sync(
    ctx: typer.Context,
    condition: Annotated[
        str | None, typer.Option(help="Condition search. Default: $CTGOV_CONDITION")
    ] = None,
    phase: Annotated[Phase | None, typer.Option(help="Phase. Default: $CTGOV_PHASE")] = None,
) -> None:
    """Fetch every matching study and upsert it. Safe to run repeatedly."""
    settings: Settings = ctx.obj
    condition = condition or settings.condition
    phase_value = (phase or Phase(settings.phase)).value
    engine = _engine(settings)
    with CtGovClient(page_size=settings.page_size) as client:
        try:
            result = run_sync(engine, client, condition=condition, phase=phase_value)
        except Exception as exc:
            console.print(f"Sync failed: {exc}", style="red")
            raise typer.Exit(1) from exc
    s = result.stats
    console.print(
        Text.assemble(
            (f"Run {result.run_id}", "bold"),
            f" ({condition}, {phase_value}): ",
            (f"{s.inserted} inserted", "green"),
            ", ",
            (f"{s.updated} updated", "yellow"),
            f", {s.unchanged} unchanged, {s.skipped} skipped of {s.fetched} fetched"
            f" (API total {result.api_total_count})",
        )
    )


@app.command()
def query(
    ctx: typer.Context,
    condition: Annotated[str | None, typer.Option(help="Substring of a condition name.")] = None,
    phase: Annotated[list[Phase] | None, typer.Option(help="Repeatable; any matches.")] = None,
    status: Annotated[list[Status] | None, typer.Option(help="Repeatable; any matches.")] = None,
    sponsor: Annotated[str | None, typer.Option(help="Substring of a sponsor name.")] = None,
    sponsor_role: Annotated[SponsorRole | None, typer.Option(help="Restrict --sponsor.")] = None,
    limit: Annotated[int, typer.Option(min=1, max=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, typer.Option(min=0)] = 0,
    as_json: JsonFlag = False,
) -> None:
    """List trials matching every given filter, most recently updated first."""
    filters = TrialFilters(
        condition=condition,
        phases=tuple(p.value for p in phase or ()),
        statuses=tuple(s.value for s in status or ()),
        sponsor=sponsor,
        sponsor_role=sponsor_role.value if sponsor_role else None,
    )
    with _engine(ctx.obj).connect() as conn:
        total = count_trials(conn, filters)
        rows = query_trials(conn, filters, limit=limit, offset=offset)
    if as_json:
        _print_json({"total": total, "limit": limit, "offset": offset, "items": rows})
        return
    table = Table(caption=f"{len(rows)} of {total} matching trials", caption_justify="left")
    table.add_column("NCT ID", no_wrap=True)
    table.add_column("Phase", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Updated", no_wrap=True)
    table.add_column("Lead sponsor", max_width=28, overflow="ellipsis", no_wrap=True)
    table.add_column("Title", ratio=1, min_width=20, overflow="fold")
    for t in rows:
        lead = t.lead_sponsor
        table.add_row(
            t.nct_id,
            _phase_label(t.phases),
            t.overall_status,
            t.last_update_posted.isoformat(),
            lead.name if lead else "",
            t.brief_title,
        )
    console.print(table)


@app.command()
def show(
    ctx: typer.Context,
    nct_id: Annotated[str, typer.Argument(help="e.g. NCT04512345")],
    as_json: JsonFlag = False,
) -> None:
    """Show one trial with its sponsors, conditions, interventions and change history."""
    with _engine(ctx.obj).connect() as conn:
        trial = get_trial(conn, nct_id.upper())
        changes = list_changes(conn, nct_id=nct_id.upper()) if trial else []
    if trial is None:
        console.print(f"{nct_id} is not in the database.", style="red")
        raise typer.Exit(1)
    if as_json:
        _print_json(trial.model_dump(mode="json") | {"changes": changes})
        return
    console.print(Text.assemble((trial.nct_id, "bold"), "  ", trial.brief_title))
    if trial.official_title:
        console.print(trial.official_title, style="dim")
    details = Table.grid(padding=(0, 2))
    for label, value in [
        ("Status", trial.overall_status),
        ("Phases", ", ".join(trial.phases)),
        ("Type", trial.study_type),
        (
            "Enrollment",
            f"{trial.enrollment_count} ({trial.enrollment_type})"
            if trial.enrollment_count is not None
            else None,
        ),
        ("Start", trial.start_date),
        ("Primary completion", trial.primary_completion_date),
        ("Completion", trial.completion_date),
        ("First posted", trial.first_posted_date),
        ("Last update posted", trial.last_update_posted),
        ("Conditions", "; ".join(trial.conditions)),
        (
            "Sponsors",
            "; ".join(f"{s.name} [{s.role.lower()}, {s.agency_class}]" for s in trial.sponsors),
        ),
        (
            "Interventions",
            "; ".join(f"{i.name} ({i.intervention_type.lower()})" for i in trial.interventions),
        ),
        (
            "First seen / changed / synced",
            f"{_ts(trial.first_seen_at)} / "
            f"{_ts(trial.last_changed_at)} / {_ts(trial.last_synced_at)}",
        ),
    ]:
        details.add_row(Text(label, style="cyan"), "" if value is None else str(value))
    console.print(details)
    if changes:
        console.print(_changes_table(changes, title="Change history"))


@app.command()
def changes(
    ctx: typer.Context,
    since: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"])] = None,
    nct: Annotated[str | None, typer.Option(help="Only this trial.")] = None,
    field: Annotated[str | None, typer.Option(help="Only this field, e.g. overall_status.")] = None,
    run: Annotated[int | None, typer.Option(help="Only changes from this sync run.")] = None,
    limit: Annotated[int, typer.Option(min=1)] = 100,
    as_json: JsonFlag = False,
) -> None:
    """Field-level changes recorded by past syncs, newest first."""
    with _engine(ctx.obj).connect() as conn:
        rows = list_changes(
            conn,
            nct_id=nct.upper() if nct else None,
            field=field,
            since=since,
            run_id=run,
            limit=limit,
        )
    if as_json:
        _print_json(rows)
    elif rows:
        console.print(_changes_table(rows))
    else:
        console.print("No changes recorded.")


@app.command()
def stats(ctx: typer.Context, as_json: JsonFlag = False) -> None:
    """Sync history, breakdowns, top sponsors, and trials the latest run did not see."""
    with _engine(ctx.obj).connect() as conn:
        runs = list_sync_runs(conn, limit=10)
        statuses = status_counts(conn)
        phases = phase_combination_counts(conn)
        sponsors = top_sponsors(conn, limit=10)
        stale = stale_trials(conn)
    if as_json:
        _print_json(
            {
                "sync_runs": runs,
                "status_counts": dict(statuses),
                "phase_combinations": dict(phases),
                "top_sponsors": [
                    {"name": n, "agency_class": c, "lead": lead, "collaborator": col}
                    for n, c, lead, col in sponsors
                ],
                "stale_trials": [
                    {"nct_id": i, "brief_title": t, "last_synced_at": s} for i, t, s in stale
                ],
            }
        )
        return

    runs_table = Table(title="Sync runs (latest 10)", title_justify="left")
    for col in ("Run", "Started (UTC)", "Query", "Status"):
        runs_table.add_column(col)
    for col in ("API", "Fetched", "New", "Changed", "Same", "Skipped"):
        runs_table.add_column(col, justify="right")
    for r in runs:
        runs_table.add_row(
            str(r.id),
            _ts(r.started_at)[:16],
            f"{r.condition_query} {r.phase_query}",
            r.status,
            str(r.api_total_count or ""),
            str(r.fetched),
            str(r.inserted),
            str(r.updated),
            str(r.unchanged),
            str(r.skipped),
        )
    console.print(runs_table)

    console.print(_pairs_table("Trials by status", "Status", statuses))
    console.print(_pairs_table("Trials by phase combination", "Phases", phases))

    sponsor_table = Table(title="Top sponsors", title_justify="left")
    for col in ("Sponsor", "Class", "Lead", "Collaborator"):
        sponsor_table.add_column(col)
    for name, cls, lead, col in sponsors:
        sponsor_table.add_row(name, cls or "", str(lead), str(col))
    console.print(sponsor_table)

    if stale:
        console.print(
            f"{len(stale)} trial(s) not seen by the latest successful sync "
            "(dropped out of the query; kept, not deleted):",
            style="yellow",
        )
        for nct_id, title, synced in stale[:20]:
            console.print(f"  {nct_id}  last seen {_ts(synced)}  {title}")
    else:
        console.print("Every stored trial was seen by the latest successful sync.")


@app.command()
def serve(
    ctx: typer.Context,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> None:
    """Run the read-only REST API (Swagger UI at /docs)."""
    import uvicorn

    from ctgov.api import create_app

    uvicorn.run(create_app(_engine(ctx.obj)), host=host, port=port)


def _engine(settings: Settings) -> Engine:
    engine = make_engine(settings.database_url)
    init_db(engine)
    return engine


def _print_json(value: Any) -> None:
    def default(obj: Any) -> Any:
        if isinstance(obj, BaseModel):
            return obj.model_dump(mode="json")
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        raise TypeError(f"not JSON serialisable: {type(obj).__name__}")

    typer.echo(json.dumps(value, default=default, indent=2))


def _phase_label(phases: list[str]) -> str:
    """PHASE1+PHASE2 -> "1/2", as the registry's website writes it."""
    return "/".join(p.removeprefix("PHASE").replace("EARLY_", "Early ") for p in phases)


def _ts(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _pairs_table(title: str, label: str, pairs: list[tuple[str, int]]) -> Table:
    table = Table(title=title, title_justify="left")
    table.add_column(label)
    table.add_column("Trials", justify="right")
    for key, n in pairs:
        table.add_row(key, str(n))
    return table


def _changes_table(rows: list[Any], title: str | None = None) -> Table:
    table = Table(title=title, title_justify="left")
    for col in ("When (UTC)", "Run", "NCT ID", "Field", "Old", "New"):
        table.add_column(col, overflow="fold", max_width=40)
    for c in rows:
        table.add_row(
            _ts(c.changed_at),
            str(c.sync_run_id),
            c.nct_id,
            c.field,
            json.dumps(c.old_value),
            json.dumps(c.new_value),
        )
    return table
