from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

import corpus_these.cli as cli
import corpus_these.pilot_runtime as runtime
from corpus_these.pilot import PilotCandidate, PilotPlan
from corpus_these.process_control import BoundedProcessResult
from corpus_these.search_index import PageInput, SearchIndex


@pytest.fixture(autouse=True)
def _allow_ephemeral_runtime_source_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind the worker trust boundary to this test's synthetic corpus on Windows.

    Production keeps the hard-coded two-root allowlist. Runtime tests use an isolated
    ``tmp_path`` corpus instead; on Windows that path is also on D: and must therefore
    be explicitly substituted in-process. Dedicated worker tests cover the production
    long-name allowlist and its DOS 8.3 rejection.
    """

    monkeypatch.setattr(
        runtime.ocr_worker,
        "MANDATORY_ALLOWED_WINDOWS_ROOTS",
        (str(tmp_path / "corpus"),),
    )


def _config(tmp_path: Path) -> SimpleNamespace:
    source_root = tmp_path / "corpus"
    ocr_store = tmp_path / "ocr-store"
    temp = tmp_path / "temp"
    index = tmp_path / "index"
    state = tmp_path / "state"
    source_roots = (source_root, source_root / "r", source_root / "m")
    for directory in (*source_roots, ocr_store, temp, index, state):
        directory.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        paths=SimpleNamespace(
            drive_root=r"D:\GoogleDrive",
            source_roots=tuple(str(root) for root in source_roots),
            excluded_roots=(str(tmp_path / "excluded"),),
            index_database=str(index / "corpus.sqlite3"),
            search_database=str(index / "search.sqlite3"),
            ocr_store=str(ocr_store),
            temp_directory=str(temp),
            state_directory=str(state),
        ),
        tools=SimpleNamespace(
            python_executable=str(tmp_path / "python.exe"),
            tesseract_executable=str(tmp_path / "tesseract.exe"),
            tessdata_fast=str(tmp_path / "tessdata-fast"),
            tessdata_best=str(tmp_path / "tessdata-best"),
        ),
        runtime=SimpleNamespace(tesseract_threads_per_worker=1),
        pilot=SimpleNamespace(
            max_documents=12,
            pages_per_document=12,
            max_total_pages=144,
            workers=2,
            worker_memory_gib=4.0,
            worker_timeout_seconds=3_600,
            tesseract_timeout_seconds=300,
            render_dpi=300,
            max_render_pixels=25_000_000,
            max_page_dimension=32_768,
            max_document_pages=200_000,
            max_worker_output_bytes=1_048_576,
            max_task_temp_mib=512,
            min_available_memory_gib=16.0,
            stop_available_memory_gib=8.0,
            native_min_characters=80,
            best_retry_confidence=65.0,
            chunk_characters=1_400,
            chunk_overlap=180,
            max_page_text_characters=500_000,
        ),
        safety=SimpleNamespace(stop_free_gib=0.001, stop_free_percent=0.001),
    )


def test_config_fixture_creates_all_runtime_managed_parents(tmp_path: Path) -> None:
    config = _config(tmp_path)
    managed_directories = {
        *(Path(root) for root in config.paths.source_roots),
        Path(config.paths.index_database).parent,
        Path(config.paths.search_database).parent,
        Path(config.paths.ocr_store),
        Path(config.paths.temp_directory),
        Path(config.paths.state_directory),
    }

    assert all(directory.is_dir() for directory in managed_directories)


def _candidate(source: Path, document_id: str = "doc-001") -> PilotCandidate:
    info = source.stat()
    return PilotCandidate(
        document_id=document_id,
        root_id="root-001",
        root_code="these",
        relative_raw=r"Doctrine\document.pdf",
        name="document.pdf",
        size_bytes=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        cohort="stable-fill",
    )


def _install_plan(
    monkeypatch: pytest.MonkeyPatch,
    config: SimpleNamespace,
    source: Path,
    candidates: tuple[PilotCandidate, ...],
) -> runtime.PreparedPilotPlan:
    monkeypatch.setattr(
        runtime,
        "build_pilot_plan",
        lambda _config, **_kwargs: PilotPlan(
            inventory_run_id="inventory-completed",
            pdf_candidates=len(candidates),
            pdf_bytes=sum(item.size_bytes for item in candidates),
            selected=candidates,
        ),
    )
    monkeypatch.setattr(runtime, "source_path", lambda _config, _candidate: str(source))
    monkeypatch.setattr(runtime, "validate_candidate_binding", lambda *_args: str(source.parent))
    monkeypatch.setattr(runtime, "_assert_resources", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime, "_assert_latest_inventory_matches", lambda *_args: None)
    return runtime.prepare_pilot(config)


def _identity(job: dict) -> dict:
    return {
        "final_path": job["source_path"],
        "size_bytes": job["expected_size_bytes"],
        "mtime_ns": job["expected_mtime_ns"],
        "ctime_ns": job["expected_ctime_ns"],
        "attributes": 0,
        "volume_serial": 42,
        "file_index": 84,
        "locked": True,
    }


def _write_worker_success(
    job_path: Path,
    report_path: Path,
    *,
    partial: bool = False,
    all_failed: bool = False,
) -> BoundedProcessResult:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    artifact = Path(job["artifact_directory"]) / f"{job['job_id']}.jsonl"
    identity = _identity(job)
    source_sha256 = hashlib.sha256(Path(job["source_path"]).read_bytes()).hexdigest()
    records: list[dict] = [
        {
            "record_type": "document_start",
            "schema_version": runtime.ocr_worker.JSONL_SCHEMA_VERSION,
            "job_id": job["job_id"],
            "document_id": job["document_id"],
            "source_path": job["source_path"],
            "source_identity": identity,
            "source_sha256": source_sha256,
            "language_profile": "french_latin",
        },
    ]
    if not all_failed:
        records.append(
            {
                "record_type": "page",
                "page_index": 0,
                "page_number": 1,
                "status": "completed",
                "method": "native",
                "search_text": "L'hypothèque garantit effectivement la créance.",
                "ocr_confidence": None,
            }
        )
    if partial or all_failed:
        records.append(
            {
                "record_type": "page",
                "page_index": 4,
                "page_number": 5,
                "status": "failed",
                "method": "failed",
                "error_type": "OversizedPageError",
                "error_detail": "page trop grande",
            }
        )
    records.append(
        {
            "record_type": "document_end",
            "status": "failed" if all_failed else "partial" if partial else "completed",
            "page_count": 20,
            "pages_requested": 2 if partial else 1,
            "pages_completed": 0 if all_failed else 1,
            "pages_failed": 1 if (partial or all_failed) else 0,
            "source_identity": identity,
            "source_sha256": source_sha256,
        }
    )
    artifact.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    report_path.write_text(
        json.dumps(
            {
                "schema_version": runtime.ocr_worker.JSONL_SCHEMA_VERSION,
                "job_id": job["job_id"],
                "document_id": job["document_id"],
                "status": "failed" if all_failed else "partial" if partial else "completed",
                "artifact_path": str(artifact),
                "page_count": 20,
                "pages_requested": 2 if partial else 1,
                "pages_completed": 0 if all_failed else 1,
                "pages_failed": 1 if (partial or all_failed) else 0,
                "source_sha256": source_sha256,
            }
        ),
        encoding="utf-8",
    )
    return BoundedProcessResult(
        args=("python.exe",),
        returncode=1 if all_failed else 0,
        stdout=b"",
        stderr=b"",
        timed_out=False,
        stdout_truncated=False,
        stderr_truncated=False,
        duration_seconds=0.1,
    )


def _write_worker_failure(
    job_path: Path,
    report_path: Path,
    *,
    error_type: str,
    error_detail: str,
) -> BoundedProcessResult:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    report_path.write_text(
        json.dumps(
            {
                "job_id": job["job_id"],
                "document_id": job["document_id"],
                "status": "failed",
                "error_type": error_type,
                "error_detail": error_detail,
            }
        ),
        encoding="utf-8",
    )
    return BoundedProcessResult(
        args=("python.exe",),
        returncode=1,
        stdout=b"",
        stderr=b"worker failed safely",
        timed_out=False,
        stdout_truncated=False,
        stderr_truncated=False,
        duration_seconds=0.1,
    )


def test_successful_run_publishes_sample_and_status_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    candidate = _candidate(source)
    _install_plan(monkeypatch, config, source, (candidate,))
    calls: list[str] = []

    def invoke(_config, *, job_path: Path, report_path: Path):
        calls.append(job_path.name)
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)
    events: list[runtime.PilotProgress] = []

    report = runtime.run_pilot(config, progress=events.append)

    assert report.status == "completed"
    assert report.documents_total == report.documents_published == 1
    assert report.pages_published == 1
    assert report.attempts == 1
    assert len(calls) == 1
    assert events[-1].status == "completed"
    status = runtime.get_pilot_status(config)
    assert status is not None
    assert status.run_id == report.run_id
    assert status.documents_remaining == 0
    with SearchIndex(config.paths.search_database, read_only=True) as search:
        hits = search.search("hypothèque")
        assert len(hits) == 1
        assert hits[0].coverage_status == "pilot_sample"
        persisted = next(
            search.connection.execute(
                "SELECT root_code, relative_raw, active_job_id FROM pilot_document"
            )
        )
        assert persisted[0:2] == ("these", r"Doctrine\document.pdf")
        assert str(source) not in str(persisted)
    assert not list((Path(config.paths.temp_directory) / "pilot-control").rglob("*.job.json"))


def test_terminal_pilot_still_refuses_a_non_authoritative_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(
            job_path,
            report_path,
        ),
    )
    assert runtime.run_pilot(config).status == "completed"

    monkeypatch.setattr(
        runtime,
        "_assert_latest_inventory_matches",
        lambda *_args: (_ for _ in ()).throw(
            runtime.PilotSafetyError("inventory is not authoritative")
        ),
    )

    with pytest.raises(runtime.PilotSafetyError, match="not authoritative"):
        runtime.run_pilot(config)


def test_keyboard_interrupt_is_durable_and_resume_uses_second_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    candidate = _candidate(source)
    _install_plan(monkeypatch, config, source, (candidate,))

    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    with pytest.raises(KeyboardInterrupt):
        runtime.run_pilot(config)
    interrupted = runtime.get_pilot_status(config)
    assert interrupted is not None
    assert interrupted.status == "interrupted"
    assert interrupted.attempts == 1

    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(job_path, report_path),
    )
    resumed = runtime.run_pilot(config)
    assert resumed.run_id == interrupted.run_id
    assert resumed.resumed is True
    assert resumed.status == "completed"
    assert resumed.attempts == 2


def test_worker_is_never_attempted_more_than_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    calls = 0

    def failed_worker(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return BoundedProcessResult(
            args=("python.exe",),
            returncode=9,
            stdout=b"",
            stderr=b"parser failure",
            timed_out=False,
            stdout_truncated=False,
            stderr_truncated=False,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(runtime, "_invoke_worker", failed_worker)
    report = runtime.run_pilot(config)
    assert calls == runtime.MAX_ATTEMPTS == 2
    assert report.status == "completed_with_issues"
    assert report.documents_failed == 1
    assert report.documents_published == 0
    assert report.attempts == 2


def test_drive_deferred_source_is_skipped_while_stable_document_proceeds_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source_waiting = Path(config.paths.source_roots[0]) / "waiting.pdf"
    source_stable = Path(config.paths.source_roots[0]) / "stable.pdf"
    source_waiting.write_bytes(b"%PDF- waiting")
    source_stable.write_bytes(b"%PDF- stable")
    waiting = replace(
        _candidate(source_waiting, "doc-waiting"),
        relative_raw=r"Doctrine\waiting.pdf",
        name="waiting.pdf",
    )
    stable = replace(
        _candidate(source_stable, "doc-stable"),
        relative_raw=r"Doctrine\stable.pdf",
        name="stable.pdf",
    )
    _install_plan(monkeypatch, config, source_waiting, (waiting, stable))
    paths = {
        waiting.document_id: str(source_waiting),
        stable.document_id: str(source_stable),
    }
    monkeypatch.setattr(runtime, "source_path", lambda _config, item: paths[item.document_id])
    drive_waiting = True
    preflight_calls: list[str] = []

    def preflight(_config, candidate, **_kwargs) -> None:
        preflight_calls.append(candidate.document_id)
        if drive_waiting and candidate.document_id == waiting.document_id:
            raise runtime.PilotSourceDeferredError("Drive is still synchronizing")

    monkeypatch.setattr(runtime, "_preflight_source", preflight)
    worker_documents: list[str] = []

    def invoke(_config, *, job_path: Path, report_path: Path):
        worker_documents.append(json.loads(job_path.read_text())["document_id"])
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)

    interrupted = runtime.run_pilot(config)

    assert interrupted.status == "interrupted"
    assert interrupted.documents_published == 1
    assert interrupted.documents_failed == 0
    assert interrupted.documents_deferred == 1
    assert interrupted.attempts == 1
    assert worker_documents == [stable.document_id]
    assert preflight_calls.count(waiting.document_id) == 1
    with SearchIndex(config.paths.search_database, read_only=True) as index:
        states = {
            str(row[0]): tuple(row[1:])
            for row in index.connection.execute(
                "SELECT document_id, status, attempts, last_error_type "
                "FROM pilot_document ORDER BY document_id"
            )
        }
    assert states[waiting.document_id] == ("queued", 0, runtime.DRIVE_DEFERRED_MARKER)
    assert states[stable.document_id] == ("published", 1, None)

    drive_waiting = False
    monkeypatch.setattr(
        runtime,
        "_inventory_revision_map",
        lambda *_args: {
            item.document_id: (item.size_bytes, item.mtime_ns, item.ctime_ns)
            for item in (waiting, stable)
        },
    )
    resumed = runtime.run_pilot(config)

    assert resumed.status == "completed"
    assert resumed.resumed is True
    assert resumed.documents_published == 2
    assert resumed.documents_deferred == 0
    assert resumed.attempts == 2
    assert worker_documents == [stable.document_id, waiting.document_id]


def test_preflight_source_revision_change_is_deferred_and_marks_old_head_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- replacement")
    candidate = _candidate(source)
    _install_plan(monkeypatch, config, source, (candidate,))
    stale_documents: list[str] = []
    monkeypatch.setattr(
        runtime,
        "_mark_active_search_version_stale",
        lambda _index, document_id: stale_documents.append(document_id),
    )
    monkeypatch.setattr(
        runtime,
        "_preflight_source",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            runtime.PilotSourceChangedDeferredError("new inventory required")
        ),
    )

    report = runtime.run_pilot(config)

    assert report.status == "interrupted"
    assert report.documents_deferred == 1
    assert report.attempts == 0
    assert stale_documents == [candidate.document_id]


@pytest.mark.parametrize(
    ("error_type", "error_detail", "leaves_partial", "marks_stale"),
    [
        (
            "SourceBusyError",
            "CreateFileW deferred because source is busy (WinError 32)",
            False,
            False,
        ),
        ("SourceChangedError", "Source identity changed during extraction", True, True),
    ],
)
def test_reported_transient_after_dispatch_rolls_back_attempt_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
    error_detail: str,
    leaves_partial: bool,
    marks_stale: bool,
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    stale_documents: list[str] = []
    monkeypatch.setattr(
        runtime,
        "_mark_active_search_version_stale",
        lambda _index, document_id: stale_documents.append(document_id),
    )
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        if invocations == 1:
            if leaves_partial:
                job = json.loads(job_path.read_text(encoding="utf-8"))
                Path(
                    job["artifact_directory"],
                    f"{job['job_id']}.partial.jsonl",
                ).write_text('{"record_type":"document_start"}\n', encoding="utf-8")
            return _write_worker_failure(
                job_path,
                report_path,
                error_type=error_type,
                error_detail=error_detail,
            )
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)

    interrupted = runtime.run_pilot(config)

    assert interrupted.status == "interrupted"
    assert interrupted.documents_failed == 0
    assert interrupted.documents_deferred == 1
    assert interrupted.attempts == 0
    assert invocations == 1
    assert not list(Path(config.paths.ocr_store).rglob("*.partial.jsonl"))
    durable = runtime.get_pilot_status(config)
    assert durable is not None
    assert durable.documents_deferred == 1
    assert durable.documents_remaining == 1
    assert stale_documents == (["doc-001"] if marks_stale else [])

    resumed = runtime.run_pilot(config)

    assert resumed.status == "completed"
    assert resumed.attempts == 1
    assert resumed.documents_deferred == 0
    assert invocations == 2


@pytest.mark.parametrize(
    ("error_type", "error_detail"),
    [
        (
            "OcrWorkerSafetyError",
            "Opened handle resolved inside a Google Drive temporary path",
        ),
        ("SourceLockError", "GetFinalPathNameByHandleW failed (WinError 5)"),
    ],
)
def test_non_transient_worker_failure_is_never_downgraded_to_drive_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
    error_detail: str,
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        return _write_worker_failure(
            job_path,
            report_path,
            error_type=error_type,
            error_detail=error_detail,
        )

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)

    report = runtime.run_pilot(config)

    assert report.status == "completed_with_issues"
    assert report.documents_failed == 1
    assert report.documents_deferred == 0
    assert report.attempts == runtime.MAX_ATTEMPTS
    assert invocations == runtime.MAX_ATTEMPTS


def test_partial_document_publishes_only_successes_and_records_page_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(
            job_path, report_path, partial=True
        ),
    )

    report = runtime.run_pilot(config)

    assert report.status == "completed_with_issues"
    assert report.documents_published == 1
    assert report.pages_requested == 2
    assert report.pages_published == 1
    assert report.page_failures == 1
    with SearchIndex(config.paths.search_database, read_only=True) as search:
        failure = next(
            search.connection.execute(
                "SELECT page_index, error_type, error_detail FROM pilot_page_failure"
            )
        )
        assert failure == (4, "OversizedPageError", "page trop grande")
        assert len(search.search("créance")) == 1


def test_all_failed_document_keeps_explicit_page_issue_without_fts_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(
            job_path, report_path, all_failed=True
        ),
    )

    report = runtime.run_pilot(config)

    assert report.status == "completed_with_issues"
    assert report.documents_failed == 1
    assert report.pages_requested == report.page_failures == 1
    assert report.pages_published == 0
    assert report.attempts == 1
    with SearchIndex(config.paths.search_database, read_only=True) as search:
        assert next(search.connection.execute("SELECT count(*) FROM pilot_page_failure"))[0] == 1
        assert search.search("hypothèque") == []


def test_low_resources_before_publication_preserve_artefact_for_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)
    checks: list[str] = []

    def resources(_config, *, stage: str) -> None:
        checks.append(stage)
        if stage == "publication":
            raise runtime.PilotResourceError("RAM low")

    monkeypatch.setattr(runtime, "_assert_resources", resources)
    with pytest.raises(runtime.PilotResourceError):
        runtime.run_pilot(config)
    interrupted = runtime.get_pilot_status(config)
    assert interrupted is not None and interrupted.status == "interrupted"
    assert invocations == 1
    assert checks == ["dispatch", "publication"]

    monkeypatch.setattr(runtime, "_assert_resources", lambda *_args, **_kwargs: None)
    resumed = runtime.run_pilot(config)
    assert resumed.status == "completed"
    assert resumed.attempts == 1
    assert invocations == 1


@pytest.mark.parametrize("source_change", ["replace", "delete"])
def test_resumed_artefact_is_never_published_after_source_revision_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_change: str,
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- original revision")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)

    def pause_before_publication(_config, *, stage: str) -> None:
        if stage == "publication":
            raise runtime.PilotResourceError("publication paused")

    monkeypatch.setattr(runtime, "_assert_resources", pause_before_publication)
    with pytest.raises(runtime.PilotResourceError):
        runtime.run_pilot(config)

    if source_change == "replace":
        source.write_bytes(b"%PDF- replacement revision with different content")
    else:
        source.unlink()
    monkeypatch.setattr(runtime, "_assert_resources", lambda *_args, **_kwargs: None)

    resumed = runtime.run_pilot(config)

    assert resumed.status == "interrupted"
    assert resumed.documents_published == 0
    assert resumed.documents_failed == 0
    assert resumed.documents_deferred == 1
    assert resumed.attempts == 0
    assert invocations == 1
    with SearchIndex(config.paths.search_database, read_only=True) as search:
        assert search.search("hypothèque") == []
        state = next(
            search.connection.execute(
                "SELECT status, last_error_type, last_error_detail FROM pilot_document"
            )
        )
    assert state[0:2] == ("running", runtime.DRIVE_DEFERRED_MARKER)
    detail = str(state[2])
    assert any(
        phrase in detail
        for phrase in ("temporarily unavailable", "identity changed", "new inventory")
    )


def test_source_changed_after_worker_exit_is_not_published_or_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- original revision")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        result = _write_worker_success(job_path, report_path)
        source.write_bytes(b"%PDF- Drive replacement after worker exit")
        return result

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)

    report = runtime.run_pilot(config)

    assert report.status == "interrupted"
    assert report.documents_failed == 0
    assert report.documents_deferred == 1
    assert report.attempts == 0
    assert report.documents_published == 0
    assert invocations == 1
    with SearchIndex(config.paths.search_database, read_only=True) as search:
        assert search.search("hypothèque") == []


def test_complete_artefact_deferred_after_dispatch_is_reused_without_a_new_worker_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable revision")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(runtime, "_preflight_source", lambda *_args, **_kwargs: None)
    invocations = 0

    def invoke(_config, *, job_path: Path, report_path: Path):
        nonlocal invocations
        invocations += 1
        return _write_worker_success(job_path, report_path)

    monkeypatch.setattr(runtime, "_invoke_worker", invoke)
    locks = 0

    @contextmanager
    def synchronized_lock(*_args, **_kwargs):
        nonlocal locks
        locks += 1
        if locks == 1:
            raise runtime.PilotSourceDeferredError("Drive replaced the name after extraction")
        yield SimpleNamespace(sha256=lambda: hashlib.sha256(source.read_bytes()).hexdigest())

    monkeypatch.setattr(runtime, "_locked_current_source", synchronized_lock)

    interrupted = runtime.run_pilot(config)

    assert interrupted.status == "interrupted"
    assert interrupted.documents_deferred == 1
    assert interrupted.attempts == 0
    assert invocations == 1

    resumed = runtime.run_pilot(config)

    assert resumed.status == "completed"
    assert resumed.documents_deferred == 0
    assert resumed.attempts == 1
    assert invocations == 1
    assert locks == 2


def test_source_handle_remains_held_through_search_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable revision")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(job_path, report_path),
    )
    source_held = False
    original_handle = runtime.ocr_worker.LockedSourceHandle
    original_publish = SearchIndex.index_document

    class TrackingHandle(original_handle):
        def __enter__(self):
            nonlocal source_held
            opened = super().__enter__()
            source_held = True
            return opened

        def __exit__(self, *_exc: object) -> None:
            nonlocal source_held
            try:
                super().__exit__(*_exc)
            finally:
                source_held = False

    def checked_publish(self, **kwargs):
        assert source_held is True
        return original_publish(self, **kwargs)

    monkeypatch.setattr(runtime.ocr_worker, "LockedSourceHandle", TrackingHandle)
    monkeypatch.setattr(SearchIndex, "index_document", checked_publish)

    report = runtime.run_pilot(config)

    assert report.status == "completed"
    assert source_held is False


def test_completed_jsonl_must_have_a_newline_terminated_final_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    candidate = _candidate(source)
    _install_plan(monkeypatch, config, source, (candidate,))
    artefact = tmp_path / "job_bad.jsonl"
    artefact.write_bytes(b'{"record_type":"document_start"}\n{"record_type":"document_end"}')

    with pytest.raises(runtime.PilotSafetyError, match="truncated"):
        runtime._parse_artifact(
            artefact,
            config=config,
            candidate=candidate,
            job_id="job_bad",
            expected_source=str(source),
        )


def test_phase_three_hard_caps_cannot_be_relaxed(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.pilot.max_documents = 13
    with pytest.raises(runtime.PilotSafetyError, match="12 documents"):
        runtime.run_pilot(config)


def test_run_requires_a_durably_prepared_plan(tmp_path: Path) -> None:
    config = _config(tmp_path)
    with pytest.raises(runtime.PilotRuntimeError, match="pilot-plan"):
        runtime.run_pilot(config)


def test_prepare_is_idempotent_for_the_same_config_and_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    first = _install_plan(monkeypatch, config, source, (_candidate(source),))

    second = runtime.prepare_pilot(config)

    assert second.run_id == first.run_id
    assert second.inventory_run_id == first.inventory_run_id
    assert second.selected == first.selected
    assert second.reused is True


def test_new_inventory_can_prepare_a_new_plan_without_mutating_an_old_drive_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable")
    candidate = _candidate(source)
    inventory_run_id = "inventory-old"

    def plan(_config, **_kwargs):
        return PilotPlan(
            inventory_run_id=inventory_run_id,
            pdf_candidates=1,
            pdf_bytes=candidate.size_bytes,
            selected=(candidate,),
        )

    monkeypatch.setattr(runtime, "build_pilot_plan", plan)
    monkeypatch.setattr(runtime, "source_path", lambda *_args: str(source))
    monkeypatch.setattr(runtime, "validate_candidate_binding", lambda *_args: str(source.parent))
    monkeypatch.setattr(runtime, "_assert_resources", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime, "_assert_latest_inventory_matches", lambda *_args: None)
    monkeypatch.setattr(
        runtime,
        "_preflight_source",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            runtime.PilotSourceDeferredError("Drive is synchronizing")
        ),
    )
    old_plan = runtime.prepare_pilot(config)
    old_wait = runtime.run_pilot(config)
    assert old_wait.status == "interrupted"
    assert old_wait.documents_deferred == 1

    with pytest.raises(runtime.PilotRuntimeError, match="same inventory"):
        runtime.prepare_pilot(config)

    inventory_run_id = "inventory-new"
    new_plan = runtime.prepare_pilot(config)

    assert new_plan.run_id != old_plan.run_id
    assert new_plan.inventory_run_id == "inventory-new"
    old_status = runtime.get_pilot_status(config, old_plan.run_id)
    latest_status = runtime.get_pilot_status(config)
    assert old_status is not None
    assert old_status.status == "interrupted"
    assert old_status.inventory_run_id == "inventory-old"
    assert old_status.documents_deferred == 1
    assert latest_status is not None
    assert latest_status.run_id == new_plan.run_id
    assert latest_status.status == "planned"
    with SearchIndex(config.paths.search_database, read_only=True) as index:
        runs = list(
            index.connection.execute(
                "SELECT run_id, inventory_run_id, status FROM pilot_run ORDER BY created_utc"
            )
        )
    assert runs == [
        (old_plan.run_id, "inventory-old", "interrupted"),
        (new_plan.run_id, "inventory-new", "planned"),
    ]


def test_resume_refuses_changed_pipeline_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    config.pilot.chunk_characters = 1_500

    with pytest.raises(runtime.PilotSafetyError, match="configuration or pipeline changed"):
        runtime.run_pilot(config)


def test_resume_refuses_a_run_prepared_by_an_older_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    plan = _install_plan(monkeypatch, config, source, (_candidate(source),))
    with SearchIndex(config.paths.search_database) as index:
        index.connection.execute(
            "UPDATE pilot_run SET pipeline_version='pilot-0.3.4', "
            "status='interrupted' WHERE run_id=?",
            (plan.run_id,),
        )

    with pytest.raises(runtime.PilotSafetyError, match="configuration or pipeline changed"):
        runtime.run_pilot(config)
    with SearchIndex(config.paths.search_database, read_only=True) as index:
        status = next(
            index.connection.execute("SELECT status FROM pilot_run WHERE run_id=?", (plan.run_id,))
        )[0]
        attempts = next(
            index.connection.execute(
                "SELECT sum(attempts) FROM pilot_document WHERE run_id=?", (plan.run_id,)
            )
        )[0]
        assert status == "interrupted"
        assert attempts == 0
        assert next(index.connection.execute("SELECT count(*) FROM document_head"))[0] == 0


@pytest.mark.parametrize(
    ("latest_status", "expected_message"),
    [
        ("interrupted", "latest inventory run is not completed"),
        ("completed", "differs from the snapshot bound"),
    ],
)
def test_run_refuses_a_newer_or_incomplete_inventory_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    latest_status: str,
    expected_message: str,
) -> None:
    import apsw

    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- fake")
    candidate = _candidate(source)
    monkeypatch.setattr(
        runtime,
        "build_pilot_plan",
        lambda _config, **_kwargs: PilotPlan(
            inventory_run_id="inventory-completed",
            pdf_candidates=1,
            pdf_bytes=candidate.size_bytes,
            selected=(candidate,),
        ),
    )
    monkeypatch.setattr(runtime, "source_path", lambda _config, _candidate: str(source))
    monkeypatch.setattr(runtime, "validate_candidate_binding", lambda *_args: str(source.parent))
    monkeypatch.setattr(runtime, "_assert_resources", lambda *_args, **_kwargs: None)

    inventory = apsw.Connection(config.paths.index_database)
    inventory.execute("CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    inventory.execute(
        "CREATE TABLE inventory_run(run_id TEXT PRIMARY KEY, status TEXT, started_utc TEXT)"
    )
    inventory.execute(
        "INSERT INTO inventory_run VALUES(?, 'completed', ?)",
        ("inventory-completed", "2026-08-09T10:00:00+00:00"),
    )
    inventory.execute(
        "INSERT INTO inventory_meta VALUES('authoritative_run_id', 'inventory-completed')"
    )
    inventory.close()
    runtime._assert_latest_inventory_matches(config, "inventory-completed")
    prepared = runtime.prepare_pilot(config)

    inventory = apsw.Connection(config.paths.index_database)
    inventory.execute(
        "INSERT INTO inventory_run VALUES(?, ?, ?)",
        ("inventory-new", latest_status, "2026-08-09T11:00:00+00:00"),
    )
    if latest_status == "completed":
        inventory.execute(
            "UPDATE inventory_meta SET value='inventory-new' WHERE key='authoritative_run_id'"
        )
    inventory.close()
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda *_args, **_kwargs: pytest.fail("No PDF worker may start"),
    )

    with pytest.raises(runtime.PilotSafetyError, match=expected_message):
        runtime.run_pilot(config)

    status = runtime.get_pilot_status(config, prepared.run_id)
    assert status is not None and status.status == "planned"


def test_pilot_and_search_refuse_legacy_completed_inventory_without_authority_marker(
    tmp_path: Path,
) -> None:
    import apsw

    config = _config(tmp_path)
    inventory = apsw.Connection(config.paths.index_database)
    inventory.execute("CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    inventory.execute(
        "CREATE TABLE inventory_run(run_id TEXT PRIMARY KEY, status TEXT, started_utc TEXT)"
    )
    inventory.execute("INSERT INTO inventory_run VALUES('legacy-completed', 'completed', '1')")
    inventory.close()

    with pytest.raises(runtime.PilotSafetyError, match="not authoritative"):
        runtime._latest_inventory_run(config)

    with (
        SearchIndex(config.paths.search_database) as index,
        pytest.raises(runtime.PilotSafetyError, match="not authoritative"),
    ):
        runtime.validate_search_snapshot(config, index)


def test_worker_environment_does_not_inherit_secrets_or_proxies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("HTTPS_PROXY", "https://user:password@example.invalid")
    monkeypatch.setenv("PATH", r"C:\untrusted")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")

    environment = runtime._worker_environment(config)

    assert environment["SystemRoot"] == r"C:\Windows"
    assert environment["PATH"] == ""
    assert environment["TEMP"] == config.paths.temp_directory
    assert "ANTHROPIC_API_KEY" not in environment
    assert "HTTPS_PROXY" not in environment
    assert set(environment) <= {
        "SystemRoot",
        "WINDIR",
        "ComSpec",
        "PATHEXT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "PATH",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "OMP_THREAD_LIMIT",
        "OMP_NUM_THREADS",
    }


def test_worker_process_forces_utf8_before_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    captured: dict[str, object] = {}

    def run(args: tuple[str, ...], **kwargs: object) -> BoundedProcessResult:
        captured["args"] = tuple(args)
        captured["kwargs"] = kwargs
        return BoundedProcessResult(
            args=tuple(args),
            returncode=0,
            stdout=b"",
            stderr=b"",
            timed_out=False,
            stdout_truncated=False,
            stderr_truncated=False,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(runtime, "run_bounded_process", run)
    runtime._invoke_worker(
        config,
        job_path=tmp_path / "job.json",
        report_path=tmp_path / "report.json",
    )

    args = captured["args"]
    assert isinstance(args, tuple)
    assert args[:5] == (config.tools.python_executable, "-X", "utf8", "-I", "-B")


@pytest.mark.parametrize("locked_database", ["inventory", "search"])
def test_interprocess_locks_exclude_inventory_and_a_second_pilot(
    tmp_path: Path,
    locked_database: str,
) -> None:
    config = _config(tmp_path)
    lock_path = (
        runtime.inventory_lock_path(Path(config.paths.index_database))
        if locked_database == "inventory"
        else runtime._search_process_lock_path(config.paths.search_database)
    )
    with (
        runtime.InventoryProcessLock(lock_path),
        pytest.raises(runtime.PilotRuntimeError, match="locked by another process"),
    ):
        runtime.run_pilot(config)
    assert not Path(config.paths.search_database).exists()


def test_search_reconciliation_rebinds_unchanged_and_hides_changed_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable")
    candidate = _candidate(source)
    with SearchIndex(config.paths.search_database) as index:
        index.index_document(
            document_id=candidate.document_id,
            root_code=candidate.root_code,
            relative_path=candidate.relative_raw,
            source_size_bytes=candidate.size_bytes,
            source_mtime_ns=candidate.mtime_ns,
            source_ctime_ns=candidate.ctime_ns,
            version_id="version-1",
            inventory_run_id="inventory-old",
            pages=(PageInput(0, "hypothèque"),),
            source_page_count=20,
            status="pilot_sample",
        )
        monkeypatch.setattr(
            runtime,
            "_inventory_revision_map",
            lambda *_args: {
                candidate.document_id: (
                    candidate.size_bytes,
                    candidate.mtime_ns,
                    candidate.ctime_ns,
                )
            },
        )
        runtime._reconcile_search_inventory(index, config, "inventory-new")
        assert index.search("hypothèque")[0].inventory_run_id == "inventory-new"

        monkeypatch.setattr(runtime, "_inventory_revision_map", lambda *_args: {})
        runtime._reconcile_search_inventory(index, config, "inventory-newer")
        assert index.search("hypothèque") == []


def test_search_refuses_results_bound_to_an_older_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    with SearchIndex(config.paths.search_database) as index:
        index.index_document(
            document_id="doc-001",
            root_code="these",
            relative_path=r"Doctrine\document.pdf",
            source_size_bytes=100,
            source_mtime_ns=200,
            source_ctime_ns=300,
            version_id="version-1",
            inventory_run_id="inventory-old",
            pages=(PageInput(0, "gage"),),
            source_page_count=10,
            status="pilot_sample",
        )
        monkeypatch.setattr(
            runtime,
            "_latest_inventory_run",
            lambda *_args: ("inventory-new", "completed"),
        )
        with pytest.raises(runtime.PilotSafetyError, match="older than"):
            runtime.validate_search_snapshot(config, index)


def test_post_commit_identity_failure_marks_published_text_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    source = Path(config.paths.source_roots[0]) / "document.pdf"
    source.write_bytes(b"%PDF- stable revision")
    _install_plan(monkeypatch, config, source, (_candidate(source),))
    monkeypatch.setattr(
        runtime,
        "_invoke_worker",
        lambda _config, *, job_path, report_path: _write_worker_success(job_path, report_path),
    )
    original_handle = runtime.ocr_worker.LockedSourceHandle

    class ChangedAtReleaseHandle(original_handle):
        identity_calls = 0

        def identity(self):
            identity = super().identity()
            type(self).identity_calls += 1
            if type(self).identity_calls == 5:
                return replace(identity, ctime_ns=identity.ctime_ns + 1)
            return identity

    monkeypatch.setattr(runtime.ocr_worker, "LockedSourceHandle", ChangedAtReleaseHandle)

    report = runtime.run_pilot(config)

    assert report.status == "interrupted"
    assert report.documents_failed == 0
    assert report.documents_deferred == 1
    assert report.attempts == 0
    with SearchIndex(config.paths.search_database, read_only=True) as index:
        assert index.search("hypothèque") == []
        assert next(index.connection.execute("SELECT status FROM document_version"))[0] == "stale"


def _cli_report(*, status: runtime.RunStatus, deferred: int) -> runtime.PilotRunReport:
    return runtime.PilotRunReport(
        run_id="pr_" + "a" * 32,
        inventory_run_id="inventory-001",
        status=status,
        resumed=True,
        documents_total=2,
        documents_published=1,
        documents_failed=0,
        documents_deferred=deferred,
        attempts=1,
        pages_requested=1,
        pages_published=1,
        page_failures=0,
        selected_bytes=100,
    )


def test_cli_treats_drive_wait_checkpoint_as_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = _cli_report(status="interrupted", deferred=1)
    monkeypatch.setattr(cli, "load_config", lambda _path: object())
    monkeypatch.setattr(cli, "run_pilot", lambda *_args, **_kwargs: report)

    cli.pilot_run_command(Path("config.toml"), resume=True, json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "interrupted"
    assert payload["display_status"] == "waiting_for_drive"
    assert payload["documents_deferred"] == 1


def test_cli_keeps_real_pilot_issue_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _cli_report(status="completed_with_issues", deferred=0)
    monkeypatch.setattr(cli, "load_config", lambda _path: object())
    monkeypatch.setattr(cli, "run_pilot", lambda *_args, **_kwargs: report)

    with pytest.raises(typer.Exit) as captured:
        cli.pilot_run_command(Path("config.toml"), resume=True, json_output=True)

    assert captured.value.exit_code == 1
