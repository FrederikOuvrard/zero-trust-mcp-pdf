from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from corpus_these.config import (
    APPROVED_MANAGED_PATHS,
    APPROVED_TOOL_PATHS,
    AppConfig,
    expected_source_roots,
    is_windows_subpath,
    load_config,
    required_excluded_roots,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_active_config_loads() -> None:
    config = load_config(PROJECT_ROOT / "config" / "config.toml")
    assert config.schema_version == 4
    assert config.paths.source_roots == (
        r"D:\GoogleDrive\Thèse",
        r"D:\GoogleDrive\Thèse modèle",
    )
    assert r"D:\GoogleDrive\Rédaction" in config.paths.excluded_roots
    assert r"D:\GoogleDrive\Cours" in config.paths.excluded_roots
    assert config.runtime.ocr_workers == 4
    assert config.runtime.sqlite_writers == 1
    assert config.paths.search_database == r"D:\TheseIA\data\index\search.sqlite3"
    assert {
        name: getattr(config.paths, name) for name in APPROVED_MANAGED_PATHS
    } == APPROVED_MANAGED_PATHS
    assert {name: getattr(config.tools, name) for name in APPROVED_TOOL_PATHS} == (
        APPROVED_TOOL_PATHS
    )
    assert config.pilot.workers == 1


def test_example_and_active_policies_cannot_drift() -> None:
    active = load_config(PROJECT_ROOT / "config" / "config.toml")
    example = load_config(PROJECT_ROOT / "config" / "config.example.toml")
    assert active == example


def test_rejects_index_inside_google_drive(valid_payload: dict) -> None:
    valid_payload["paths"]["index_database"] = r"D:\GoogleDrive\These\index\corpus.sqlite3"
    with pytest.raises(ValidationError, match="must exactly match the managed path"):
        AppConfig.model_validate(valid_payload)


def test_rejects_search_database_inside_google_drive(valid_payload: dict) -> None:
    valid_payload["paths"]["search_database"] = r"D:\GoogleDrive\search.sqlite3"
    with pytest.raises(ValidationError, match="must exactly match the managed path"):
        AppConfig.model_validate(valid_payload)


@pytest.mark.parametrize(
    "field", ["ocr_store", "temp_directory", "log_directory", "state_directory"]
)
def test_rejects_any_managed_output_inside_google_drive(valid_payload: dict, field: str) -> None:
    valid_payload["paths"][field] = rf"D:\GoogleDrive\Thèse\unsafe-{field}"
    with pytest.raises(ValidationError, match="must exactly match the managed path"):
        AppConfig.model_validate(valid_payload)


def test_search_database_cannot_alias_the_inventory_database(valid_payload: dict) -> None:
    valid_payload["paths"]["search_database"] = valid_payload["paths"]["index_database"]
    with pytest.raises(ValidationError, match="must exactly match the managed path"):
        AppConfig.model_validate(valid_payload)


@pytest.mark.parametrize(
    ("section", "field", "alternate"),
    [
        ("paths", "index_database", r"D:\Other\corpus.sqlite3"),
        ("paths", "search_database", r"D:\Other\search.sqlite3"),
        ("paths", "ocr_store", r"D:\Other\ocr-store"),
        ("paths", "temp_directory", r"D:\Other\temp"),
        ("paths", "log_directory", r"D:\Other\logs"),
        ("paths", "state_directory", r"D:\Other\state"),
        ("tools", "uv_executable", r"D:\Other\uv.exe"),
        ("tools", "python_executable", r"D:\Other\python.exe"),
        ("tools", "tesseract_executable", r"D:\Other\tesseract.exe"),
        ("tools", "tessdata_fast", r"D:\Other\tessdata-fast"),
        ("tools", "tessdata_best", r"D:\Other\tessdata-best"),
        ("tools", "git_executable", r"D:\Other\git.exe"),
        ("tools", "git_bash_executable", r"D:\Other\bash.exe"),
        ("tools", "tessdata_hash_manifest", r"D:\Other\hashes.csv"),
    ],
)
def test_outputs_and_tools_are_pinned_below_theseia(
    valid_payload: dict, section: str, field: str, alternate: str
) -> None:
    valid_payload[section][field] = alternate
    with pytest.raises(ValidationError, match="must exactly match the managed path"):
        AppConfig.model_validate(valid_payload)


def test_rejects_incoherent_pilot_limits(valid_payload: dict) -> None:
    valid_payload["pilot"]["chunk_overlap"] = valid_payload["pilot"]["chunk_characters"]
    with pytest.raises(ValidationError, match="chunk_overlap"):
        AppConfig.model_validate(valid_payload)
    valid_payload["pilot"]["chunk_overlap"] = 180
    valid_payload["pilot"]["stop_available_memory_gib"] = 16.0
    with pytest.raises(ValidationError, match="stop_available_memory"):
        AppConfig.model_validate(valid_payload)


@pytest.mark.parametrize(
    ("field", "unsafe_path"),
    [
        ("index_database", r"C:\TheseIA\data\index\corpus.sqlite3"),
        ("search_database", r"C:\TheseIA\data\index\search.sqlite3"),
        ("ocr_store", r"C:\TheseIA\data\ocr-store"),
        ("temp_directory", r"C:\TheseIA\temp"),
        ("log_directory", r"C:\TheseIA\logs"),
        ("state_directory", r"C:\TheseIA\state"),
    ],
)
def test_rejects_managed_paths_on_c(valid_payload: dict, field: str, unsafe_path: str) -> None:
    valid_payload["paths"][field] = unsafe_path
    with pytest.raises(ValidationError, match=r"must be located on D"):
        AppConfig.model_validate(valid_payload)


def test_rejects_source_root_on_c(valid_payload: dict) -> None:
    valid_payload["paths"]["source_roots"] = [r"C:\Corpus"]
    with pytest.raises(ValidationError, match=r"must be located on D"):
        AppConfig.model_validate(valid_payload)


def test_rejects_tool_on_c(valid_payload: dict) -> None:
    valid_payload["tools"]["tesseract_executable"] = r"C:\Program Files\Tesseract\tesseract.exe"
    with pytest.raises(ValidationError, match=r"must be located on D"):
        AppConfig.model_validate(valid_payload)


def test_windows_subpath_normalizes_case_and_parent_segments() -> None:
    assert is_windows_subpath(r"d:\GoogleDrive\Corpus\..\index.sqlite3", r"D:\GOOGLEDRIVE")
    assert not is_windows_subpath(r"D:\TheseIA\data\index\corpus.sqlite3", r"D:\GoogleDrive")


@pytest.mark.parametrize(
    "unsafe_path",
    [
        r"D:\GoogleDrive.\index.sqlite3",
        r"D:\TheseIA\data\index\corpus.sqlite3:stream",
        r"D:\TheseIA\data\index\CON.db",
        "D:\\TheseIA\\data\\index\\corpus.sqlite3 ",
        "D:\\",
    ],
)
def test_rejects_ambiguous_or_broad_windows_paths(valid_payload: dict, unsafe_path: str) -> None:
    valid_payload["paths"]["index_database"] = unsafe_path
    with pytest.raises(ValidationError):
        AppConfig.model_validate(valid_payload)


def test_configuration_is_deeply_immutable(valid_payload: dict) -> None:
    config = AppConfig.model_validate(valid_payload)
    with pytest.raises(ValidationError):
        config.paths.index_database = r"D:\GoogleDrive\bad.sqlite3"
    with pytest.raises(AttributeError):
        config.paths.source_roots.append(r"C:\unsafe")


def test_rejects_virtual_or_streaming_drive_root(valid_payload: dict) -> None:
    valid_payload["paths"]["drive_root"] = r"G:\My Drive"
    with pytest.raises(ValidationError, match="must be located on D"):
        AppConfig.model_validate(valid_payload)
    with pytest.raises(ValueError, match="must be located on D"):
        expected_source_roots(r"G:\My Drive")
    with pytest.raises(ValueError, match="must be located on D"):
        required_excluded_roots(r"G:\My Drive")
    valid_payload["paths"]["drive_root"] = r"D:\OtherDriveFolder"
    with pytest.raises(ValidationError, match="approved local mirror"):
        AppConfig.model_validate(valid_payload)


def test_rejects_source_outside_drive_root(valid_payload: dict) -> None:
    valid_payload["paths"]["source_roots"] = [r"D:\AnotherFolder\Corpus"]
    with pytest.raises(ValidationError, match="inside drive_root"):
        AppConfig.model_validate(valid_payload)


def test_drive_root_cannot_be_a_whole_drive(valid_payload: dict) -> None:
    valid_payload["paths"]["drive_root"] = "G:\\"
    with pytest.raises(ValidationError, match="must be located on D"):
        AppConfig.model_validate(valid_payload)


def test_rejects_windows_device_namespace_source(valid_payload: dict) -> None:
    valid_payload["paths"]["drive_root"] = r"\\?\C:\Users\Public"
    with pytest.raises(ValidationError, match="device namespace"):
        AppConfig.model_validate(valid_payload)


def test_rejects_missing_mandatory_privacy_exclusion(valid_payload: dict) -> None:
    valid_payload["paths"]["excluded_roots"].remove(r"D:\GoogleDrive\Rédaction")
    with pytest.raises(ValidationError, match="mandatory privacy exclusions"):
        AppConfig.model_validate(valid_payload)


def test_rejects_source_allowlist_expansion(valid_payload: dict) -> None:
    valid_payload["paths"]["source_roots"].append(r"D:\GoogleDrive\Rédaction")
    with pytest.raises(ValidationError, match="approved thesis corpus allowlist"):
        AppConfig.model_validate(valid_payload)


def test_rejects_noncanonical_source_root_order(valid_payload: dict) -> None:
    roots = valid_payload["paths"]["source_roots"]
    valid_payload["paths"]["source_roots"] = [roots[1], roots[0]]
    with pytest.raises(ValidationError, match="canonical order"):
        AppConfig.model_validate(valid_payload)


def test_rejects_source_and_exclusion_overlap(valid_payload: dict) -> None:
    valid_payload["paths"]["excluded_roots"].append(r"D:\GoogleDrive\Thèse\Privé")
    with pytest.raises(ValidationError, match="cannot overlap"):
        AppConfig.model_validate(valid_payload)
