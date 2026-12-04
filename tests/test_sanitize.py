from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import corpus_these.cli as cli
import corpus_these.sanitize as sanitize_module
from corpus_these.inventory import InventoryProcessLock, inventory_lock_path
from corpus_these.sanitize import (
    DerivedDataSanitizationReport,
    SanitizationBusyError,
    SanitizationSafetyError,
    sanitize_derived_corpus_data,
)
from corpus_these.search_index import SEARCH_SCHEMA_VERSION, SearchIndex


@pytest.fixture(autouse=True)
def use_portable_managed_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise sanitizer logic in each test's isolated tree, including on Windows."""

    monkeypatch.setattr(sanitize_module, "_running_on_windows", lambda: False)


def managed_paths(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    managed = tmp_path / "TheseIA"
    index = managed / "data" / "index"
    ocr_store = managed / "data" / "ocr-store"
    temp = managed / "temp"
    state = managed / "state"
    for directory in (index, ocr_store, temp, state):
        directory.mkdir(parents=True)
    return (
        index / "corpus.sqlite3",
        index / "search.sqlite3",
        ocr_store,
        temp,
        state,
    )


def write_database_family(database: Path, marker: bytes) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        payload = marker + suffix.encode("ascii")
        Path(f"{database}{suffix}").write_bytes(payload)
        total += len(payload)
    return total


def test_sanitization_removes_all_derived_content_but_no_source(tmp_path: Path) -> None:
    inventory, search, ocr_store, temp, state = managed_paths(tmp_path)
    expected_bytes = write_database_family(inventory, "old inventory Rédaction".encode())
    expected_bytes += write_database_family(search, b"old search thesis text")

    ocr_payload = ocr_store / "pilot" / "old-run" / "job.jsonl"
    ocr_payload.parent.mkdir(parents=True)
    ocr_payload.write_bytes(b"extracted thesis body")
    expected_bytes += ocr_payload.stat().st_size

    control_payload = temp / "pilot-control" / "old-run" / "job.json"
    control_payload.parent.mkdir(parents=True)
    control_payload.write_bytes(b'{"source_path":"D:\\\\GoogleDrive\\\\Redaction"}')
    expected_bytes += control_payload.stat().st_size
    scratch_payload = temp / "corpus-these-ocr-worker" / "page.png"
    scratch_payload.parent.mkdir(parents=True)
    scratch_payload.write_bytes(b"rendered page")
    expected_bytes += scratch_payload.stat().st_size

    unrelated_temp = temp / "keep.txt"
    unrelated_temp.write_text("unrelated", encoding="utf-8")
    source = tmp_path / "GoogleDrive" / "Rédaction" / "Thèse.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"immutable source")

    report = sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)

    assert report.search_schema_version == SEARCH_SCHEMA_VERSION
    assert report.search_files_removed == 4
    assert report.inventory_files_removed == 4
    assert report.ocr_files_removed == 1
    assert report.ocr_directories_removed == 2
    assert report.temporary_files_removed == 2
    assert report.temporary_directories_removed == 3
    assert report.bytes_removed == expected_bytes
    assert report.search_database_recreated is True
    assert report.inventory_rebuild_required is True
    assert report.source_files_touched == 0

    assert not inventory.exists()
    assert list(ocr_store.iterdir()) == []
    assert not (temp / "pilot-control").exists()
    assert not (temp / "corpus-these-ocr-worker").exists()
    assert unrelated_temp.read_text(encoding="utf-8") == "unrelated"
    assert source.read_bytes() == b"immutable source"
    assert inventory_lock_path(inventory).is_file()
    assert search.with_name(f"{search.name}.search.lock").is_file()
    with SearchIndex(search, read_only=True) as index:
        assert next(index.connection.execute("SELECT count(*) FROM indexed_document"))[0] == 0


def test_sanitization_is_idempotent_and_keeps_inventory_invalidated(tmp_path: Path) -> None:
    inventory, search, ocr_store, temp, state = managed_paths(tmp_path)
    first = sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)
    second = sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)

    assert first.search_database_recreated is True
    assert second.search_database_recreated is True
    assert second.inventory_files_removed == 0
    assert second.ocr_files_removed == 0
    assert second.temporary_files_removed == 0
    assert not inventory.exists()
    with SearchIndex(search, read_only=True) as index:
        assert index.search("sûreté") == []


def test_ocr_reparse_is_rejected_before_any_database_deletion(tmp_path: Path) -> None:
    inventory, search, ocr_store, temp, state = managed_paths(tmp_path)
    inventory.write_bytes(b"inventory remains")
    search.write_bytes(b"search remains")
    source = tmp_path / "outside.txt"
    source.write_bytes(b"source remains")
    try:
        (ocr_store / "escape").symlink_to(source)
    except OSError:
        pytest.skip("Symbolic links are unavailable to this non-administrator account")

    with pytest.raises(SanitizationSafetyError, match="Reparse point forbidden"):
        sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)

    assert inventory.read_bytes() == b"inventory remains"
    assert search.read_bytes() == b"search remains"
    assert source.read_bytes() == b"source remains"


def test_temporary_reparse_is_rejected_before_any_database_deletion(tmp_path: Path) -> None:
    inventory, search, ocr_store, temp, state = managed_paths(tmp_path)
    inventory.write_bytes(b"inventory remains")
    search.write_bytes(b"search remains")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (temp / "pilot-control").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symbolic links are unavailable to this non-administrator account")

    with pytest.raises(SanitizationSafetyError, match="Managed derived tree"):
        sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)

    assert inventory.exists()
    assert search.exists()
    assert outside.is_dir()


def test_sanitization_refuses_a_busy_inventory_without_deleting(tmp_path: Path) -> None:
    inventory, search, ocr_store, temp, state = managed_paths(tmp_path)
    inventory.write_bytes(b"inventory remains")
    search.write_bytes(b"search remains")

    with (
        InventoryProcessLock(inventory_lock_path(inventory)),
        pytest.raises(SanitizationBusyError, match="locked"),
    ):
        sanitize_derived_corpus_data(inventory, search, ocr_store, temp, state)

    assert inventory.read_bytes() == b"inventory remains"
    assert search.read_bytes() == b"search remains"


def test_sanitization_refuses_broad_or_misnamed_posix_targets(tmp_path: Path) -> None:
    inventory, search, _ocr_store, temp, state = managed_paths(tmp_path)
    with pytest.raises(SanitizationSafetyError, match="too broad or misnamed"):
        sanitize_derived_corpus_data(
            inventory,
            search,
            tmp_path,
            temp,
            state,
        )


@pytest.mark.parametrize(
    ("value", "field"),
    (
        (r"D:\GoogleDrive\Rédaction\search.sqlite3", "search_database"),
        (r"D:\TheseIA\data\index\other.sqlite3", "search_database"),
        (r"\\?\D:\TheseIA\data\ocr-store", "ocr_store"),
        (r"D:\TheseIA\temp\pilot-control", "temp_directory"),
    ),
)
def test_windows_sanitization_targets_are_pinned_exactly(value: str, field: str) -> None:
    with pytest.raises(SanitizationSafetyError, match="exact managed path"):
        sanitize_module._exact_windows_managed_path(value, field)


def test_windows_sanitization_accepts_only_the_canonical_search_target() -> None:
    sanitize_module._exact_windows_managed_path(
        r"D:\TheseIA\data\index\search.sqlite3", "search_database"
    )


def test_cli_requires_confirmation_before_loading_configuration(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda *_args: pytest.fail("configuration must not be loaded without confirmation"),
    )

    result = CliRunner().invoke(
        cli.app,
        ["sanitize-redaction", "--config", "ignored.toml"],
    )

    assert result.exit_code == 2
    assert "Explicit --confirm is required" in result.output


def test_cli_passes_only_managed_derived_paths_to_sanitizer(monkeypatch) -> None:
    paths = SimpleNamespace(
        index_database="inventory.sqlite3",
        search_database="search.sqlite3",
        ocr_store="ocr-store",
        temp_directory="temp",
        state_directory="state",
    )
    monkeypatch.setattr(cli, "load_config", lambda *_args: SimpleNamespace(paths=paths))
    captured: list[tuple[str, ...]] = []

    def fake_sanitize(*arguments: str) -> DerivedDataSanitizationReport:
        captured.append(arguments)
        return DerivedDataSanitizationReport(
            search_schema_version=SEARCH_SCHEMA_VERSION,
            search_files_removed=1,
            inventory_files_removed=1,
            ocr_files_removed=1,
            ocr_directories_removed=1,
            temporary_files_removed=1,
            temporary_directories_removed=1,
            bytes_removed=100,
            search_database_recreated=True,
            inventory_rebuild_required=True,
        )

    monkeypatch.setattr(cli, "sanitize_derived_corpus_data", fake_sanitize)

    result = CliRunner().invoke(
        cli.app,
        ["sanitize-redaction", "--config", "ignored.toml", "--confirm", "--json"],
    )

    assert result.exit_code == 0
    assert captured == [
        (
            "inventory.sqlite3",
            "search.sqlite3",
            "ocr-store",
            "temp",
            "state",
        )
    ]
    assert '"source_files_touched": 0' in result.output
