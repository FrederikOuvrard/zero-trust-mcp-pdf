from __future__ import annotations

import builtins
import io
import os
import stat
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import apsw
import pytest
import typer

import corpus_these.cli as cli
from corpus_these.config import AppConfig
from corpus_these.inventory import (
    AUTHORITATIVE_RUN_META_KEY,
    FILE_ATTRIBUTE_DIRECTORY,
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_REPARSE_POINT,
    IO_REPARSE_TAG_CLOUD,
    ChildDirectory,
    InventoryError,
    InventoryLimitError,
    InventoryRepository,
    InventorySafetyError,
    InventoryService,
    exact_path_bytes,
    inventory_lock_path,
    sqlite_sidecar_paths,
    validate_inventory_policy,
)


def make_service(
    root: Path,
    database: Path,
    *,
    excluded: tuple[Path, ...] = (),
    max_files: int = 10_000,
) -> InventoryService:
    config = SimpleNamespace(
        schema_version=2,
        paths=SimpleNamespace(
            source_roots=(str(root),),
            excluded_roots=tuple(str(path) for path in excluded),
            index_database=str(database),
            state_directory=str(database.parent),
        ),
        inventory=SimpleNamespace(
            max_files=max_files,
            max_errors=100,
            progress_interval_seconds=1.0,
        ),
    )
    return InventoryService(config)  # type: ignore[arg-type]


def drain_run(
    repository: InventoryRepository,
    service: InventoryService,
    run_id: str,
) -> None:
    while job := repository.claim_directory(run_id):
        service._scan_directory(repository, job)


def start_run(
    repository: InventoryRepository,
    service: InventoryService,
    *,
    resume: bool = False,
) -> tuple[str, bool]:
    return repository.start_or_resume(
        service.source_roots,
        "test-policy",
        resume=resume,
        drive_synchronized_confirmed=True,
    )


@pytest.mark.parametrize(
    ("resume", "message"),
    (
        (False, "--new requires --confirm-drive-synchronized"),
        (True, "--resume requires --confirm-drive-synchronized"),
    ),
)
def test_inventory_cli_refuses_ambiguous_confirmation_before_config_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    resume: bool,
    message: str,
) -> None:
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda _path: pytest.fail("Invalid confirmation must fail before configuration access"),
    )

    with pytest.raises(typer.Exit) as raised:
        cli.inventory_command(
            tmp_path / "config.toml",
            resume=resume,
            confirm_drive_synchronized=False,
            json_output=True,
        )

    assert raised.value.exit_code == 2
    assert message in capsys.readouterr().out


@pytest.mark.parametrize("resume", (False, True))
def test_every_inventory_invocation_requires_confirmation_before_platform_or_database_checks(
    tmp_path: Path, resume: bool
) -> None:
    database = tmp_path / "inventory.sqlite3"
    service = make_service(tmp_path / "corpus", database)

    with pytest.raises(InventorySafetyError, match="explicit confirmation"):
        service.run(resume=resume)

    assert not database.exists()


def test_resume_without_matching_checkpoint_never_creates_a_new_run(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)

    with pytest.raises(InventoryError, match="No matching interrupted inventory run"):
        start_run(repository, service, resume=True)

    assert next(repository.connection.execute("SELECT count(*) FROM inventory_run"))[0] == 0
    assert next(repository.connection.execute("SELECT count(*) FROM source_root"))[0] == 0
    repository.close()


def test_completion_marker_is_never_written_without_current_confirmation(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)
    run_id, resumed = start_run(repository, service)
    drain_run(repository, service, run_id)

    with pytest.raises(InventorySafetyError, match="cannot become authoritative"):
        repository.finalize_run(
            run_id,
            resumed=resumed,
            drive_synchronized_confirmed=False,
        )

    assert (
        next(
            repository.connection.execute(
                "SELECT count(*) FROM inventory_meta WHERE key=?",
                (AUTHORITATIVE_RUN_META_KEY,),
            )
        )[0]
        == 0
    )
    assert (
        next(
            repository.connection.execute(
                "SELECT status FROM inventory_run WHERE run_id=?", (run_id,)
            )
        )[0]
        == "running"
    )
    repository.close()


def test_completed_status_and_authority_marker_commit_atomically(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)
    run_id, resumed = start_run(repository, service)
    drain_run(repository, service, run_id)
    repository.connection.execute(
        """
        CREATE TRIGGER reject_authority_marker
        BEFORE INSERT ON inventory_meta
        WHEN NEW.key='authoritative_run_id'
        BEGIN
            SELECT RAISE(ABORT, 'simulated marker failure');
        END
        """
    )

    with pytest.raises(apsw.ConstraintError, match="simulated marker failure"):
        repository.finalize_run(
            run_id,
            resumed=resumed,
            drive_synchronized_confirmed=True,
        )

    assert (
        next(
            repository.connection.execute(
                "SELECT status FROM inventory_run WHERE run_id=?",
                (run_id,),
            )
        )[0]
        == "running"
    )
    assert (
        next(
            repository.connection.execute(
                "SELECT count(*) FROM inventory_meta WHERE key=?",
                (AUTHORITATIVE_RUN_META_KEY,),
            )
        )[0]
        == 0
    )
    repository.close()


def test_inventory_fails_closed_before_probing_a_reintroduced_redaction_root(
    valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    unsafe_paths = config.paths.model_copy(
        update={
            "source_roots": (
                *config.paths.source_roots,
                r"D:\GoogleDrive\Rédaction",
            )
        }
    )
    service = InventoryService(config.model_copy(update={"paths": unsafe_paths}))
    monkeypatch.setattr("corpus_these.inventory.os.name", "nt")
    monkeypatch.setattr(
        "corpus_these.inventory.assert_no_reparse_components",
        lambda _path: (_ for _ in ()).throw(AssertionError("filesystem probe forbidden")),
    )

    with pytest.raises(InventorySafetyError, match="two approved branches"):
        service.run(drive_synchronized_confirmed=True)


def test_inventory_policy_requires_redaction_exclusion(valid_payload: dict) -> None:
    config = AppConfig.model_validate(valid_payload)
    unsafe_paths = config.paths.model_copy(
        update={
            "excluded_roots": tuple(
                root for root in config.paths.excluded_roots if root != r"D:\GoogleDrive\Rédaction"
            )
        }
    )

    with pytest.raises(InventorySafetyError, match="mandatory privacy exclusion"):
        validate_inventory_policy(config.model_copy(update={"paths": unsafe_paths}))


def test_metadata_inventory_preserves_unicode_and_never_opens_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "corpus"
    blocked = root / "private"
    temporary = root / "nested" / ".tmp.driveupload"
    root.mkdir()
    blocked.mkdir()
    temporary.mkdir(parents=True)
    (root / "plain.PDF").write_bytes(b"pdf-content-must-not-be-read")
    (root / "nume\u0301rique.pdf").write_bytes(b"nfd")
    (root / "numérique.pdf").write_bytes(b"nfc")
    (blocked / "secret.pdf").write_bytes(b"secret")
    (temporary / "drive-secret.pdf").write_bytes(b"secret")

    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database, excluded=(blocked,))
    repository = InventoryRepository(database)
    run_id, resumed = start_run(repository, service)

    def forbidden_open(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Document content must never be opened during inventory")

    monkeypatch.setattr(builtins, "open", forbidden_open)
    monkeypatch.setattr(io, "open", forbidden_open)
    monkeypatch.setattr(os, "open", forbidden_open)
    drain_run(repository, service, run_id)
    report = repository.finalize_run(run_id, resumed=resumed, drive_synchronized_confirmed=True)
    authoritative_run_id = next(
        repository.connection.execute(
            "SELECT value FROM inventory_meta WHERE key=?",
            (AUTHORITATIVE_RUN_META_KEY,),
        )
    )[0]

    rows = list(
        repository.connection.execute(
            "SELECT relative_raw, relative_utf16, name_raw, name_nfc, extension "
            "FROM document ORDER BY relative_utf16"
        )
    )
    repository.close()

    assert report.status == "completed"
    assert report.authoritative is True
    assert authoritative_run_id == run_id
    assert report.files_seen == 3
    assert {str(row[0]) for row in rows} == {
        "plain.PDF",
        "nume\u0301rique.pdf",
        "numérique.pdf",
    }
    assert all(bytes(row[1]) == exact_path_bytes(str(row[0])) for row in rows)
    unicode_rows = [row for row in rows if str(row[0]).casefold() != "plain.pdf"]
    assert unicode_rows[0][1] != unicode_rows[1][1]
    assert {unicodedata.normalize("NFC", str(row[2])) for row in unicode_rows} == {"numérique.pdf"}
    assert {str(row[3]) for row in unicode_rows} == {"numérique.pdf"}
    assert {str(row[4]) for row in rows} == {".pdf"}


def test_hard_crash_directory_staging_is_discarded_before_resume(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    document_path = root / "transient.pdf"
    document_path.write_bytes(b"transient")
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)

    repository = InventoryRepository(database)
    run_id, _ = start_run(repository, service)
    job = repository.claim_directory(run_id)
    assert job is not None
    info = document_path.stat(follow_symlinks=False)
    document = service._document_metadata(
        job,
        str(document_path),
        document_path.name,
        document_path.name,
        info,
        reparse=False,
    )
    repository.commit_batch(job, [document], [])
    assert next(repository.connection.execute("SELECT count(*) FROM staged_document"))[0] == 1
    assert next(repository.connection.execute("SELECT count(*) FROM document"))[0] == 0
    repository.close()

    document_path.unlink()
    repository = InventoryRepository(database)
    resumed_run_id, resumed = start_run(repository, service, resume=True)
    assert (resumed_run_id, resumed) == (run_id, True)
    resumed_job = repository.claim_directory(run_id)
    assert resumed_job is not None
    assert next(repository.connection.execute("SELECT count(*) FROM staged_document"))[0] == 0
    service._scan_directory(repository, resumed_job)
    report = repository.finalize_run(run_id, resumed=True, drive_synchronized_confirmed=True)
    assert report.files_present == 0
    assert next(repository.connection.execute("SELECT count(*) FROM document"))[0] == 0
    repository.close()


def test_resume_requeues_scanning_directory_without_duplicates(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    child = root / "child"
    child.mkdir(parents=True)
    (root / "root.pdf").write_bytes(b"root")
    (child / "child.pdf").write_bytes(b"child")
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)

    repository = InventoryRepository(database)
    run_id, _ = start_run(repository, service)
    root_job = repository.claim_directory(run_id)
    assert root_job is not None
    service._scan_directory(repository, root_job)
    child_job = repository.claim_directory(run_id)
    assert child_job is not None
    repository.interrupt_run(run_id)
    repository.close()

    repository = InventoryRepository(database)
    resumed_run_id, resumed = start_run(repository, service, resume=True)
    assert (resumed_run_id, resumed) == (run_id, True)
    drain_run(repository, service, run_id)
    report = repository.finalize_run(run_id, resumed=True, drive_synchronized_confirmed=True)
    assert report.status == "completed"
    assert report.resumed is True
    assert report.authoritative is False
    assert report.files_seen == 2
    assert next(repository.connection.execute("SELECT count(*) FROM document"))[0] == 2
    repository.close()


def test_resumed_completion_cannot_publish_or_replace_authority_even_if_caller_lies(
    tmp_path: Path,
) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "document.pdf").write_bytes(b"stable")
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)

    authoritative_run, resumed = start_run(repository, service)
    drain_run(repository, service, authoritative_run)
    authoritative_report = repository.finalize_run(
        authoritative_run,
        resumed=resumed,
        drive_synchronized_confirmed=True,
    )
    assert authoritative_report.authoritative is True

    resumed_run, _ = start_run(repository, service)
    repository.interrupt_run(resumed_run)
    selected_run, was_resumed = start_run(repository, service, resume=True)
    assert (selected_run, was_resumed) == (resumed_run, True)
    drain_run(repository, service, resumed_run)

    report = repository.finalize_run(
        resumed_run,
        resumed=False,
        drive_synchronized_confirmed=True,
    )
    marker = next(
        repository.connection.execute(
            "SELECT value FROM inventory_meta WHERE key=?",
            (AUTHORITATIVE_RUN_META_KEY,),
        )
    )[0]

    assert report.status == "completed"
    assert report.resumed is True
    assert report.authoritative is False
    assert marker == authoritative_run
    repository.close()


def test_partial_run_never_marks_unseen_document_missing(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    document_path = root / "old.pdf"
    document_path.write_bytes(b"old")
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)

    first_run, resumed = start_run(repository, service)
    drain_run(repository, service, first_run)
    assert (
        repository.finalize_run(
            first_run, resumed=resumed, drive_synchronized_confirmed=True
        ).status
        == "completed"
    )

    document_path.unlink()
    partial_run, resumed = start_run(repository, service)
    partial_job = repository.claim_directory(partial_run)
    assert partial_job is not None
    service._scan_directory(repository, partial_job)
    repository.record_issue(
        partial_job,
        str(root / "untrusted-link"),
        "reparse_entry",
        "enumerate",
        "simulated blocking metadata issue",
        blocking=True,
    )
    partial_report = repository.finalize_run(
        partial_run, resumed=resumed, drive_synchronized_confirmed=True
    )
    assert partial_report.status == "partial"
    assert partial_report.authoritative is False
    assert next(repository.connection.execute("SELECT state FROM document"))[0] == "present"

    final_run, resumed = start_run(repository, service)
    drain_run(repository, service, final_run)
    final_report = repository.finalize_run(
        final_run, resumed=resumed, drive_synchronized_confirmed=True
    )
    assert final_report.status == "completed"
    assert final_report.authoritative is True
    assert (
        next(
            repository.connection.execute(
                "SELECT value FROM inventory_meta WHERE key=?",
                (AUTHORITATIVE_RUN_META_KEY,),
            )
        )[0]
        == final_run
    )
    assert next(repository.connection.execute("SELECT state FROM document"))[0] == "missing"
    repository.close()


def test_new_generation_abandons_and_blocks_old_generation(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)

    old_run, _ = start_run(repository, service)
    drain_run(repository, service, old_run)
    new_run, _ = start_run(repository, service, resume=False)

    old_status = next(
        repository.connection.execute("SELECT status FROM inventory_run WHERE run_id=?", (old_run,))
    )[0]
    assert old_status == "abandoned"
    with pytest.raises(InventoryError, match="superseded"):
        repository.finalize_run(old_run, resumed=False, drive_synchronized_confirmed=True)

    drain_run(repository, service, new_run)
    assert (
        repository.finalize_run(new_run, resumed=False, drive_synchronized_confirmed=True).status
        == "completed"
    )
    repository.interrupt_run(new_run)
    assert (
        next(
            repository.connection.execute(
                "SELECT status FROM inventory_run WHERE run_id=?", (new_run,)
            )
        )[0]
        == "completed"
    )
    repository.close()


class FakeEntry:
    def __init__(
        self,
        path: Path,
        attributes: int,
        reparse_tag: int,
        *,
        mode: int = stat.S_IFREG,
    ) -> None:
        self.path = str(path)
        self.name = path.name
        self._stat = SimpleNamespace(
            st_mode=mode,
            st_size=10,
            st_mtime_ns=1,
            st_ctime_ns=1,
            st_file_attributes=attributes,
            st_reparse_tag=reparse_tag,
        )

    def stat(self, *, follow_symlinks: bool) -> SimpleNamespace:
        assert follow_symlinks is False
        return self._stat

    def is_symlink(self) -> bool:
        return False


class FakeScandir:
    def __init__(self, entries: list[FakeEntry]) -> None:
        self.entries = entries

    def __enter__(self) -> iter:
        return iter(self.entries)

    def __exit__(self, *_args: object) -> None:
        return None


def test_only_trusted_cloud_reparse_files_are_recorded(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)
    run_id, resumed = start_run(repository, service)
    job = repository.claim_directory(run_id)
    assert job is not None

    cloud = FakeEntry(
        root / "cloud.pdf",
        FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_OFFLINE,
        IO_REPARSE_TAG_CLOUD,
    )
    unknown = FakeEntry(
        root / "unknown.pdf",
        FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_OFFLINE,
        0xA000000C,
    )
    monkeypatch.setattr(os, "scandir", lambda _path: FakeScandir([cloud, unknown]))
    service._scan_directory(repository, job)
    report = repository.finalize_run(run_id, resumed=resumed, drive_synchronized_confirmed=True)

    assert report.status == "partial"
    assert report.files_present == 1
    assert report.deferred_files == 1
    assert report.blocking_issues == 1
    row = next(repository.connection.execute("SELECT name_raw, availability FROM document"))
    assert row == ("cloud.pdf", "deferred_placeholder")
    repository.close()


def test_staged_children_from_abandoned_attempt_are_removed(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)
    run_id, _ = start_run(repository, service)
    job = repository.claim_directory(run_id)
    assert job is not None
    ghost = ChildDirectory(str(root / "ghost"), "ghost")
    repository.commit_batch(job, [], [ghost])
    repository.interrupt_run(run_id)
    repository.close()

    repository = InventoryRepository(database)
    resumed_run, resumed = start_run(repository, service, resume=True)
    assert (resumed_run, resumed) == (run_id, True)
    resumed_job = repository.claim_directory(run_id)
    assert resumed_job is not None
    service._scan_directory(repository, resumed_job)
    assert repository.claim_directory(run_id) is None
    assert (
        repository.finalize_run(run_id, resumed=True, drive_synchronized_confirmed=True).status
        == "completed"
    )
    repository.close()


def test_cloud_directory_placeholder_is_never_queued(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database)
    repository = InventoryRepository(database)
    run_id, resumed = start_run(repository, service)
    job = repository.claim_directory(run_id)
    assert job is not None
    cloud_directory = FakeEntry(
        root / "cloud-directory",
        FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_OFFLINE,
        0,
        mode=stat.S_IFDIR,
    )
    calls: list[str] = []

    def fake_scandir(path: str) -> FakeScandir:
        calls.append(str(path))
        return FakeScandir([cloud_directory])

    monkeypatch.setattr(os, "scandir", fake_scandir)
    service._scan_directory(repository, job)
    assert repository.claim_directory(run_id) is None
    report = repository.finalize_run(run_id, resumed=resumed, drive_synchronized_confirmed=True)
    assert report.status == "partial"
    assert report.blocking_issues == 1
    assert calls == [str(root)]
    repository.close()


def test_read_only_repository_cannot_write_and_future_schema_is_untouched(
    tmp_path: Path,
) -> None:
    database = tmp_path / "inventory.sqlite3"
    repository = InventoryRepository(database)
    repository.close()
    modified = database.stat().st_mtime_ns

    reader = InventoryRepository(database, read_only=True)
    assert next(reader.connection.execute("PRAGMA query_only"))[0] == 1
    with pytest.raises(apsw.ReadOnlyError):
        reader.connection.execute("INSERT INTO inventory_meta VALUES('forbidden', 'write')")
    reader.close()
    assert database.stat().st_mtime_ns == modified

    future = tmp_path / "future.sqlite3"
    connection = apsw.Connection(str(future))
    connection.execute("CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO inventory_meta VALUES('schema_version', '999')")
    connection.close()
    with pytest.raises(InventoryError, match="Unsupported"):
        InventoryRepository(future)
    connection = apsw.Connection(str(future), flags=apsw.SQLITE_OPEN_READONLY)
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert tables == {"inventory_meta"}
    assert next(connection.execute("SELECT value FROM inventory_meta"))[0] == "999"
    connection.close()


def test_legacy_three_root_inventory_schema_is_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.sqlite3"
    connection = apsw.Connection(str(database))
    connection.execute("CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO inventory_meta VALUES('schema_version', '1')")
    connection.close()
    original = database.read_bytes()

    with pytest.raises(InventoryError, match="Unsupported"):
        InventoryRepository(database)

    assert database.read_bytes() == original


def test_lock_is_bound_to_database_path(tmp_path: Path) -> None:
    first = inventory_lock_path(tmp_path / "first.sqlite3")
    second = inventory_lock_path(tmp_path / "second.sqlite3")
    assert first == tmp_path / "first.sqlite3.inventory.lock"
    assert first != second
    assert sqlite_sidecar_paths(tmp_path / "first.sqlite3") == (
        tmp_path / "first.sqlite3-wal",
        tmp_path / "first.sqlite3-shm",
        tmp_path / "first.sqlite3-journal",
    )


def test_global_file_limit_is_checked_after_staged_batch(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    child = root / "child"
    child.mkdir(parents=True)
    (root / "one.pdf").write_bytes(b"1")
    (child / "two.pdf").write_bytes(b"2")
    (child / "three.pdf").write_bytes(b"3")
    database = tmp_path / "inventory.sqlite3"
    service = make_service(root, database, max_files=2)
    repository = InventoryRepository(database)
    run_id, _ = start_run(repository, service)

    root_job = repository.claim_directory(run_id)
    assert root_job is not None
    service._scan_directory(repository, root_job)
    child_job = repository.claim_directory(run_id)
    assert child_job is not None
    with pytest.raises(InventoryLimitError, match="max_files=2"):
        service._scan_directory(repository, child_job)

    assert next(repository.connection.execute("SELECT count(*) FROM document"))[0] == 1
    assert next(repository.connection.execute("SELECT count(*) FROM staged_document"))[0] == 2
    repository.interrupt_run(run_id)
    assert next(repository.connection.execute("SELECT count(*) FROM staged_document"))[0] == 0
    repository.close()

    (child / "three.pdf").unlink()
    repository = InventoryRepository(database)
    resumed_run, resumed = start_run(repository, service, resume=True)
    assert (resumed_run, resumed) == (run_id, True)
    drain_run(repository, service, run_id)
    report = repository.finalize_run(run_id, resumed=True, drive_synchronized_confirmed=True)
    assert report.status == "completed"
    assert report.files_present == 2
    repository.close()
