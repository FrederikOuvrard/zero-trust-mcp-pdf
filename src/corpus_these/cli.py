"""Command-line interface for diagnostics, inventory, and the local PDF pilot."""

from __future__ import annotations

import json
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from corpus_these.config import ConfigurationError, load_config
from corpus_these.doctor import (
    CheckResult,
    FoundationDoctor,
    Status,
    diagnostic_exit_code,
    results_as_json,
)
from corpus_these.inventory import (
    InventoryError,
    InventoryProgress,
    InventoryReport,
    InventoryService,
)
from corpus_these.pilot import PilotPlan
from corpus_these.pilot_runtime import (
    PilotProgress,
    PilotRunReport,
    PilotRuntimeError,
    PilotStatus,
    PreparedPilotPlan,
    get_pilot_status,
    prepare_pilot,
    run_pilot,
    validate_search_snapshot,
)
from corpus_these.sanitize import (
    DerivedDataSanitizationReport,
    SanitizationError,
    sanitize_derived_corpus_data,
)
from corpus_these.search_index import SearchIndex, SearchIndexError

app = typer.Typer(
    name="corpus-these",
    help="Diagnostics, inventory, and bounded local search for the thesis corpus.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def main() -> None:
    """Diagnostics and safe metadata inventory for the thesis corpus."""


def render_results(results: list[CheckResult]) -> None:
    console = Console()
    table = Table(title="CORPUS THESE - DOCTOR SUMMARY")
    table.add_column("Check", style="bold")
    table.add_column("Status", justify="center")
    table.add_column("Detail")
    status_styles = {
        Status.PASS: "green",
        Status.WARNING: "yellow",
        Status.FAIL: "bold red",
    }
    for result in results:
        table.add_row(
            Text(result.name),
            Text(str(result.status), style=status_styles[result.status]),
            Text(result.detail),
        )
    console.print(table)
    counts = {status: sum(result.status is status for result in results) for status in Status}
    console.print(
        f"PASS={counts[Status.PASS]}  WARNING={counts[Status.WARNING]}  FAIL={counts[Status.FAIL]}"
    )


def format_gib(value: int) -> str:
    return f"{value / (1024**3):.2f} GiB"


def render_pilot_plan(plan: PilotPlan | PreparedPilotPlan) -> None:
    console = Console()
    summary = Table(title="CORPUS THESE - PDF PILOT PLAN")
    summary.add_column("Field", style="bold")
    summary.add_column("Value")
    rows: list[tuple[str, str]] = []
    if isinstance(plan, PreparedPilotPlan):
        rows.extend((("Prepared run", plan.run_id), ("Reused", str(plan.reused))))
    rows.extend(
        (
            ("Inventory run", plan.inventory_run_id),
            ("Local PDF candidates", str(plan.pdf_candidates)),
            ("Candidate bytes", format_gib(plan.pdf_bytes)),
            ("Selected documents", str(len(plan.selected))),
            ("Selected source bytes", format_gib(plan.selected_bytes)),
        )
    )
    for field, value in rows:
        summary.add_row(Text(field), Text(value))
    console.print(summary)

    selection = Table(title="STRATIFIED SELECTION (METADATA ONLY)")
    selection.add_column("Cohort")
    selection.add_column("Root")
    selection.add_column("Size", justify="right")
    selection.add_column("Relative path")
    for candidate in plan.selected:
        selection.add_row(
            Text(candidate.cohort),
            Text(candidate.root_code),
            Text(format_gib(candidate.size_bytes)),
            Text(candidate.relative_raw),
        )
    console.print(selection)


def render_pilot_progress(progress: PilotProgress) -> None:
    Console().print(
        "Pilot: "
        f"published={progress.documents_published}/{progress.documents_total}, "
        f"failed={progress.documents_failed}, "
        f"deferred_by_drive={progress.documents_deferred}, "
        f"remaining={progress.documents_remaining}, "
        f"pages={progress.pages_published}, "
        f"page_failures={progress.page_failures}"
    )


def _pilot_is_waiting_for_drive(status: PilotStatus | PilotRunReport) -> bool:
    return status.status == "interrupted" and status.documents_deferred > 0


def _pilot_display_status(status: PilotStatus | PilotRunReport) -> str:
    return "waiting_for_drive" if _pilot_is_waiting_for_drive(status) else status.status


def _pilot_json_payload(status: PilotStatus | PilotRunReport) -> dict[str, object]:
    payload = status.as_dict()
    payload["display_status"] = _pilot_display_status(status)
    return payload


def _pilot_status_rows(status: PilotStatus | PilotRunReport) -> tuple[tuple[str, str], ...]:
    rows = [
        ("Run", status.run_id),
        ("Inventory run", status.inventory_run_id),
        ("Status", _pilot_display_status(status)),
        ("Documents", str(status.documents_total)),
        ("Published", str(status.documents_published)),
        ("Failed", str(status.documents_failed)),
        ("Deferred by Drive", str(status.documents_deferred)),
        ("Attempts", str(status.attempts)),
        ("Pages requested", str(status.pages_requested)),
        ("Pages published", str(status.pages_published)),
        ("Page failures", str(status.page_failures)),
        ("Selected source bytes", format_gib(status.selected_bytes)),
    ]
    if isinstance(status, PilotStatus) and status.last_error_type:
        rows.append(("Last error", f"{status.last_error_type}: {status.last_error_detail}"))
    return tuple(rows)


def render_pilot_status(status: PilotStatus | PilotRunReport) -> None:
    table = Table(title="CORPUS THESE - PDF PILOT SUMMARY")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    for field, value in _pilot_status_rows(status):
        table.add_row(Text(field), Text(value))
    Console().print(table)


def render_inventory_report(report: InventoryReport) -> None:
    console = Console()
    table = Table(title="CORPUS THESE - INVENTORY SUMMARY")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    rows = (
        ("Run", report.run_id),
        ("Status", report.status),
        ("Resumed", str(report.resumed)),
        ("Authoritative", str(report.authoritative)),
        ("Roots completed", str(report.roots_completed)),
        ("Roots partial", str(report.roots_partial)),
        ("Directories", str(report.directories_done)),
        ("Files seen", str(report.files_seen)),
        ("Bytes seen", format_gib(report.bytes_seen)),
        ("Files present", str(report.files_present)),
        ("Files missing", str(report.files_missing)),
        ("Deferred files", str(report.deferred_files)),
        ("Blocking issues", str(report.blocking_issues)),
    )
    for field, value in rows:
        table.add_row(Text(field), Text(value))
    console.print(table)
    if report.status == "completed" and not report.authoritative:
        console.print(
            Text(
                "This completed checkpoint is non-authoritative and cannot be used by "
                "pilot or search. After Drive reports synchronization complete, run a "
                "new inventory with -New and explicit synchronization confirmation.",
                style="yellow",
            )
        )


def render_inventory_progress(progress: InventoryProgress) -> None:
    Console().print(
        "Inventory: "
        f"directories={progress.directories_done}, "
        f"pending={progress.directories_pending}, "
        f"files={progress.files_seen}, "
        f"size={format_gib(progress.bytes_seen)}, "
        f"issues={progress.blocking_issues}"
    )


def render_sanitization_report(report: DerivedDataSanitizationReport) -> None:
    payload = asdict(report)
    table = Table(title="CORPUS THESE - DERIVED DATA SANITIZATION")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    labels = (
        ("Search schema", "search_schema_version"),
        ("Search files removed", "search_files_removed"),
        ("Inventory files removed", "inventory_files_removed"),
        ("OCR files removed", "ocr_files_removed"),
        ("OCR directories removed", "ocr_directories_removed"),
        ("Temporary files removed", "temporary_files_removed"),
        ("Temporary directories removed", "temporary_directories_removed"),
        ("Bytes removed", "bytes_removed"),
        ("Empty search database recreated", "search_database_recreated"),
        ("New inventory required", "inventory_rebuild_required"),
        ("Source files touched", "source_files_touched"),
    )
    for label, key in labels:
        table.add_row(Text(label), Text(str(payload[key])))
    Console().print(table)


@app.command("doctor")
def doctor_command(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the validated TOML configuration.",
        ),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON instead of a Rich table."),
    ] = False,
) -> None:
    """Validate the local foundation without traversing the corpus."""
    try:
        loaded = load_config(config)
        results = FoundationDoctor(loaded).run()
    except (OSError, tomllib.TOMLDecodeError, ConfigurationError, ValidationError) as exc:
        results = [CheckResult("Configuration", Status.FAIL, str(exc))]

    if json_output:
        typer.echo(results_as_json(results))
    else:
        render_results(results)
    raise typer.Exit(code=diagnostic_exit_code(results))


@app.command("inventory")
def inventory_command(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the validated TOML configuration.",
        ),
    ],
    resume: Annotated[
        bool,
        typer.Option(
            "--resume/--new",
            help="Resume a matching interrupted run; --new never resumes implicitly.",
        ),
    ] = True,
    confirm_drive_synchronized: Annotated[
        bool,
        typer.Option(
            "--confirm-drive-synchronized",
            help=(
                "Attest that the Google Drive UI reports synchronization complete; "
                "required for both --new and --resume."
            ),
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Inventory metadata in approved roots without opening document contents."""
    confirmation_error: str | None = None
    if not confirm_drive_synchronized:
        mode = "--resume" if resume else "--new"
        confirmation_error = (
            f"{mode} requires --confirm-drive-synchronized after the Google Drive UI "
            "reports synchronization complete"
        )
    if confirmation_error is not None:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "not_confirmed", "error": confirmation_error},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Inventory refused: {confirmation_error}", style="red"))
        raise typer.Exit(code=2)

    try:
        loaded = load_config(config)
        report = InventoryService(loaded).run(
            resume=resume,
            drive_synchronized_confirmed=confirm_drive_synchronized,
            progress_callback=None if json_output else render_inventory_progress,
        )
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        InventoryError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Inventory failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    else:
        render_inventory_report(report)
    if report.status == "interrupted":
        raise typer.Exit(code=130)
    if report.status != "completed" or not report.authoritative:
        raise typer.Exit(code=1)


@app.command("inventory-status")
def inventory_status_command(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the validated TOML configuration.",
        ),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Show the latest inventory checkpoint without touching document files."""
    try:
        report = InventoryService(load_config(config)).latest_status()
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        InventoryError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(
                Text(f"Inventory status failed: {type(exc).__name__}: {exc}", style="red")
            )
        raise typer.Exit(code=1) from exc
    if report is None:
        if json_output:
            typer.echo(json.dumps({"status": "not_started"}, indent=2))
        else:
            typer.echo("No inventory run exists yet.")
    elif json_output:
        typer.echo(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    else:
        render_inventory_report(report)


@app.command("sanitize-redaction")
def sanitize_redaction_command(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to the validated TOML configuration."),
    ],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help=(
                "Confirm permanent removal of reconstructible inventory, search, OCR, "
                "and pilot temporary data. Source documents are never touched."
            ),
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Remove every derived artefact created under the obsolete three-root policy."""
    if not confirm:
        message = "Explicit --confirm is required; no derived data was removed."
        if json_output:
            typer.echo(json.dumps({"status": "not_confirmed", "error": message}, indent=2))
        else:
            Console().print(Text(message, style="red"))
        raise typer.Exit(code=2)
    try:
        loaded = load_config(config)
        report = sanitize_derived_corpus_data(
            loaded.paths.index_database,
            loaded.paths.search_database,
            loaded.paths.ocr_store,
            loaded.paths.temp_directory,
            loaded.paths.state_directory,
        )
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        SanitizationError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Sanitization failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        render_sanitization_report(report)
        Console().print(
            Text(
                "Derived data sanitized. No source file was touched. "
                "Wait for Drive synchronization to finish, then run a new inventory."
            )
        )


@app.command("pilot-plan")
def pilot_plan_command(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to the validated TOML configuration."),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Select a bounded PDF sample using metadata only; no document is opened."""
    try:
        plan = prepare_pilot(load_config(config))
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        PilotRuntimeError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Pilot plan failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc
    if json_output:
        typer.echo(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
    else:
        render_pilot_plan(plan)


@app.command("search")
def search_command(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to the validated TOML configuration."),
    ],
    query: Annotated[str, typer.Option("--query", "-q", help="Simple bounded query.")],
    limit: Annotated[int, typer.Option("--limit", min=1, max=50)] = 10,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Search only the locally published pilot text."""
    try:
        loaded = load_config(config)
        with SearchIndex(loaded.paths.search_database, read_only=True) as index:
            validate_search_snapshot(loaded, index)
            hits = index.search(query, limit=limit)
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        PilotRuntimeError,
        SearchIndexError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Search failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps([hit.as_dict() for hit in hits], ensure_ascii=False, indent=2))
        return
    console = Console()
    if not hits:
        console.print("No pilot passage matched the query.")
        return
    for rank, hit in enumerate(hits, start=1):
        console.print(Text(f"{rank}. {hit.root_label}\\{hit.relative_path}"), style="bold")
        console.print(Text(hit.locator))
        page_total = "?" if hit.source_page_count is None else str(hit.source_page_count)
        extraction = hit.extraction_method
        if hit.ocr_confidence is not None:
            extraction += f" (confiance OCR {hit.ocr_confidence:.1f} %)"
        console.print(
            Text(
                f"Couverture: {hit.coverage_status}; "
                f"pages indexées: {hit.indexed_page_count}/{page_total}; "
                f"extraction: {extraction}"
            )
        )
        console.print(
            Text(f"Inventaire: {hit.inventory_run_id}; version d'index: {hit.version_id}")
        )
        console.print(Text(hit.excerpt))
        console.print()


@app.command("pilot-run")
def pilot_run_command(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to the validated TOML configuration."),
    ],
    resume: Annotated[
        bool,
        typer.Option(
            "--resume/--new",
            help=(
                "Resume the latest run; --new executes an already prepared plan "
                "and never creates one."
            ),
        ),
    ] = True,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Explicitly execute or resume the bounded local PDF extraction pilot."""
    try:
        report = run_pilot(
            load_config(config),
            resume=resume,
            progress=None if json_output else render_pilot_progress,
        )
    except KeyboardInterrupt as exc:
        if json_output:
            typer.echo(json.dumps({"status": "interrupted"}, indent=2))
        else:
            Console().print(Text("Pilot interrupted safely; rerun the same command to resume."))
        raise typer.Exit(code=130) from exc
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        PilotRuntimeError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Pilot failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(_pilot_json_payload(report), ensure_ascii=False, indent=2))
    else:
        render_pilot_status(report)
    if _pilot_is_waiting_for_drive(report):
        if not json_output:
            Console().print(
                Text(
                    "Checkpoint saved: Google Drive is still synchronizing. "
                    "Stable documents were processed; deferred documents consumed no OCR "
                    "attempt. Rerun the same command later."
                )
            )
        return
    if report.status != "completed":
        raise typer.Exit(code=1)


@app.command("pilot-status")
def pilot_status_command(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to the validated TOML configuration."),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Show the latest pilot checkpoint without opening any corpus document."""
    try:
        status = get_pilot_status(load_config(config))
    except (
        OSError,
        tomllib.TOMLDecodeError,
        ConfigurationError,
        ValidationError,
        PilotRuntimeError,
    ) as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            Console().print(Text(f"Pilot status failed: {type(exc).__name__}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc
    if status is None:
        if json_output:
            typer.echo(json.dumps({"status": "not_started"}, indent=2))
        else:
            typer.echo("No PDF pilot run exists yet.")
    elif json_output:
        typer.echo(json.dumps(_pilot_json_payload(status), ensure_ascii=False, indent=2))
    else:
        render_pilot_status(status)
