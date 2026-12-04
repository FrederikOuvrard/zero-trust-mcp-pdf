from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from corpus_these.cli import app
from corpus_these.config import AppConfig
from corpus_these.doctor import (
    EXPECTED_MODELS,
    GIB,
    CheckResult,
    FoundationDoctor,
    Status,
    diagnostic_exit_code,
    results_as_json,
    sha256_file,
    sqlite_fts5_roundtrip,
)
from corpus_these.inventory import InventoryError, InventoryReport, InventoryService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_expected_model_inventory_is_exactly_28() -> None:
    assert len(EXPECTED_MODELS) == 28
    for required in {"lat", "Latin", "grc", "Greek", "chi_sim", "chi_tra", "jpn"}:
        assert required in EXPECTED_MODELS


def test_fts5_is_available(tmp_path: Path) -> None:
    database = tmp_path / "fts5-test.sqlite3"
    journal, hits, integrity = sqlite_fts5_roundtrip(database)
    assert (journal, hits, integrity) == ("wal", 1, "ok")


def test_diagnostic_exit_code() -> None:
    assert diagnostic_exit_code([CheckResult("ok", Status.PASS, "ok")]) == 0
    assert diagnostic_exit_code([CheckResult("warn", Status.WARNING, "expected")]) == 0
    assert diagnostic_exit_code([CheckResult("bad", Status.FAIL, "failed")]) == 1


def test_json_report_is_machine_readable() -> None:
    payload = json.loads(results_as_json([CheckResult("ok", Status.PASS, "detail")]))
    assert payload == [{"name": "ok", "status": "PASS", "detail": "detail"}]


def test_uv_version_must_match_exactly(valid_payload: dict, monkeypatch) -> None:
    doctor = FoundationDoctor(AppConfig.model_validate(valid_payload))
    monkeypatch.setattr(doctor, "_run_tool", lambda *_args, **_kwargs: "uv 0.12.3 (build)")
    assert doctor.check_uv().status is Status.PASS
    monkeypatch.setattr(doctor, "_run_tool", lambda *_args, **_kwargs: "uv 0.12.4 (build)")
    assert doctor.check_uv().status is Status.FAIL


def test_tesseract_version_must_match_config(valid_payload: dict, monkeypatch) -> None:
    doctor = FoundationDoctor(AppConfig.model_validate(valid_payload))
    monkeypatch.setattr(doctor, "_run_tool", lambda *_args, **_kwargs: "tesseract v5.5.0.20241111")
    assert doctor.check_tesseract().status is Status.PASS
    monkeypatch.setattr(doctor, "_run_tool", lambda *_args, **_kwargs: "tesseract v5.5.1")
    assert doctor.check_tesseract().status is Status.FAIL
    monkeypatch.setattr(doctor, "_run_tool", lambda *_args, **_kwargs: "tesseract v5.5.01")
    assert doctor.check_tesseract().status is Status.FAIL


def test_non_windows_doctor_aborts_before_filesystem_probes(valid_payload: dict) -> None:
    if __import__("os").name == "nt":
        return
    results = FoundationDoctor(AppConfig.model_validate(valid_payload)).run()
    assert results == [
        CheckResult(
            "Operating system",
            Status.FAIL,
            "Phase 3 diagnostics are Windows-only; no filesystem probe was run",
        )
    ]


def test_unsafe_configuration_blocks_all_mutating_probes(valid_payload: dict, monkeypatch) -> None:
    doctor = FoundationDoctor(AppConfig.model_validate(valid_payload))
    called = {"mutating": False}
    monkeypatch.setattr("corpus_these.doctor.os.name", "nt")
    monkeypatch.setattr(
        doctor,
        "check_operating_system",
        lambda: CheckResult("Operating system", Status.PASS, "simulated Windows"),
    )
    monkeypatch.setattr(
        doctor,
        "check_configuration",
        lambda: CheckResult("Configuration safety", Status.FAIL, "unsafe junction"),
    )

    def forbidden_probe() -> CheckResult:
        called["mutating"] = True
        return CheckResult("probe", Status.PASS, "must not run")

    monkeypatch.setattr(doctor, "check_fts5", forbidden_probe)
    monkeypatch.setattr(doctor, "check_write_access", forbidden_probe)
    results = doctor.run()
    assert diagnostic_exit_code(results) == 1
    assert called["mutating"] is False


def test_doctor_fails_closed_before_probing_a_reintroduced_redaction_root(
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
    doctor = FoundationDoctor(config.model_copy(update={"paths": unsafe_paths}))

    monkeypatch.setattr(
        "corpus_these.doctor.os.lstat",
        lambda _path: (_ for _ in ()).throw(AssertionError("filesystem probe forbidden")),
    )

    assert doctor.check_configuration().status is Status.FAIL
    source_result = doctor.check_source_roots()
    assert source_result.status is Status.FAIL
    assert "two approved branches" in source_result.detail


def test_doctor_fails_closed_when_redaction_exclusion_is_missing(valid_payload: dict) -> None:
    config = AppConfig.model_validate(valid_payload)
    unsafe_paths = config.paths.model_copy(
        update={
            "excluded_roots": tuple(
                root for root in config.paths.excluded_roots if root != r"D:\GoogleDrive\Rédaction"
            )
        }
    )
    doctor = FoundationDoctor(config.model_copy(update={"paths": unsafe_paths}))

    result = doctor.check_configuration()

    assert result.status is Status.FAIL
    assert "mandatory privacy exclusion" in result.detail


def test_run_tool_handles_success_nonzero_and_timeout() -> None:
    output = FoundationDoctor._run_tool(sys.executable, "-c", "print('ok')")
    assert output == "ok"
    try:
        FoundationDoctor._run_tool(sys.executable, "-c", "raise SystemExit(7)")
    except RuntimeError as exc:
        assert "exit=7" in str(exc)
    else:
        raise AssertionError("A non-zero native command must fail")
    try:
        FoundationDoctor._run_tool(sys.executable, "-c", "import time; time.sleep(2)", timeout=1)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise AssertionError("A timed-out native command must fail")


def test_disk_space_thresholds(valid_payload: dict, monkeypatch) -> None:
    doctor = FoundationDoctor(AppConfig.model_validate(valid_payload))

    monkeypatch.setattr(
        "corpus_these.doctor.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=4000 * GIB, free=300 * GIB),
    )
    assert doctor.check_disk_space().status is Status.FAIL

    monkeypatch.setattr(
        "corpus_these.doctor.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=4000 * GIB, free=920 * GIB),
    )
    assert doctor.check_disk_space().status is Status.WARNING

    monkeypatch.setattr(
        "corpus_these.doctor.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=4000 * GIB, free=2000 * GIB),
    )
    assert doctor.check_disk_space().status is Status.PASS


def test_environment_requires_tmpdir_on_d(valid_payload: dict, monkeypatch) -> None:
    expected = {
        "UV_CACHE_DIR": r"D:\TheseIA\cache\uv",
        "UV_PYTHON_CACHE_DIR": r"D:\TheseIA\cache\uv-python",
        "UV_PYTHON_INSTALL_DIR": r"D:\TheseIA\runtimes\python",
        "UV_PYTHON_BIN_DIR": r"D:\TheseIA\runtimes\python-bin",
        "UV_PROJECT_ENVIRONMENT": r"D:\TheseIA\runtimes\venvs\corpus-these",
        "UV_MANAGED_PYTHON": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "PIP_CACHE_DIR": r"D:\TheseIA\cache\pip",
        "PYTHONPYCACHEPREFIX": r"D:\TheseIA\cache\pycache",
        "XDG_CACHE_HOME": r"D:\TheseIA\cache\xdg",
        "TEMP": r"D:\TheseIA\temp",
        "TMP": r"D:\TheseIA\temp",
        "TMPDIR": r"D:\TheseIA\temp",
        "OMP_THREAD_LIMIT": "1",
    }
    for key, value in expected.items():
        monkeypatch.setenv(key, value)
    doctor = FoundationDoctor(AppConfig.model_validate(valid_payload))
    assert doctor.check_environment().status is Status.PASS
    monkeypatch.setenv("TMPDIR", r"C:\Temp")
    result = doctor.check_environment()
    assert result.status is Status.FAIL
    assert "TMPDIR" in result.detail


def _prepare_model_manifest(tmp_path: Path, valid_payload: dict) -> FoundationDoctor:
    if os.name == "nt":
        if tmp_path.drive.casefold() != "d:":
            pytest.skip("Windows safety tests require TEMP and TMP on the dedicated D: drive")
        fast = tmp_path / "tessdata-fast"
        best = tmp_path / "tessdata-best"
        manifest = tmp_path / "tessdata-sha256.csv"
        assert fast.parent == tmp_path
        assert best.parent == tmp_path
        assert manifest.parent == tmp_path
    else:
        fast = Path(r"D:\CorpusTheseTests\tessdata-fast")
        best = Path(r"D:\CorpusTheseTests\tessdata-best")
        manifest = Path(r"D:\CorpusTheseTests\tessdata-sha256.csv")

    base = AppConfig.model_validate(valid_payload)
    fast.mkdir()
    best.mkdir()
    rows: list[dict[str, str]] = []
    for directory, marker in ((fast, b"fast"), (best, b"best")):
        for name in sorted(EXPECTED_MODELS):
            model = directory / f"{name}.traineddata"
            model.write_bytes(marker + name.encode("ascii"))
            rows.append(
                {
                    "Algorithm": "SHA256",
                    "Hash": sha256_file(model),
                    "Path": str(model),
                }
            )
    with manifest.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["Algorithm", "Hash", "Path"])
        writer.writeheader()
        writer.writerows(rows)
    test_tools = base.tools.model_copy(
        update={
            "tessdata_fast": str(fast),
            "tessdata_best": str(best),
            "tessdata_hash_manifest": str(manifest),
        }
    )
    return FoundationDoctor(base.model_copy(update={"tools": test_tools}))


def test_hash_manifest_verifies_every_model(
    tmp_path: Path, valid_payload: dict, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    doctor = _prepare_model_manifest(tmp_path, valid_payload)
    assert doctor.check_hash_manifest().status is Status.PASS
    corrupt = Path(doctor.config.tools.tessdata_fast) / "lat.traineddata"
    corrupt.write_bytes(b"corrupt")
    result = doctor.check_hash_manifest()
    assert result.status is Status.FAIL
    assert "lat.traineddata" in result.detail


def test_cli_returns_nonzero_when_doctor_reports_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        FoundationDoctor,
        "run",
        lambda _self: [CheckResult("simulated", Status.FAIL, "controlled failure")],
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "doctor",
            "--config",
            str(PROJECT_ROOT / "config" / "config.toml"),
        ],
    )
    assert result.exit_code == 1
    assert "controlled failure" in result.output


def test_cli_returns_json_failure_for_malformed_toml(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.toml"
    invalid.write_text("[paths\ninvalid", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["doctor", "--config", str(invalid), "--json"],
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload[0]["name"] == "Configuration"
    assert payload[0]["status"] == "FAIL"


def test_inventory_status_json_is_valid_when_not_started(monkeypatch) -> None:
    monkeypatch.setattr(InventoryService, "latest_status", lambda _self: None)
    result = CliRunner().invoke(
        app,
        [
            "inventory-status",
            "--config",
            str(PROJECT_ROOT / "config" / "config.toml"),
            "--json",
        ],
    )
    assert result.exit_code == 0
    assert json.loads(result.output) == {"status": "not_started"}


def test_inventory_status_json_is_valid_on_failure(monkeypatch) -> None:
    def fail(_self: InventoryService) -> None:
        raise InventoryError("controlled failure")

    monkeypatch.setattr(InventoryService, "latest_status", fail)
    result = CliRunner().invoke(
        app,
        [
            "inventory-status",
            "--config",
            str(PROJECT_ROOT / "config" / "config.toml"),
            "--json",
        ],
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"
    assert "controlled failure" in payload["error"]


def test_inventory_status_missing_config_still_returns_json(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        [
            "inventory-status",
            "--config",
            str(tmp_path / "missing.toml"),
            "--json",
        ],
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"
    assert "FileNotFoundError" in payload["error"]


def test_inventory_json_is_valid_on_success_and_failure(monkeypatch) -> None:
    report = InventoryReport(
        run_id="run-id",
        status="completed",
        resumed=False,
        authoritative=True,
        roots_completed=2,
        roots_partial=0,
        directories_done=10,
        files_seen=20,
        bytes_seen=30,
        files_present=20,
        files_missing=0,
        deferred_files=0,
        blocking_issues=0,
        started_utc="2026-08-09T00:00:00+00:00",
        finished_utc="2026-08-09T00:01:00+00:00",
    )
    monkeypatch.setattr(InventoryService, "run", lambda _self, **_kwargs: report)
    arguments = [
        "inventory",
        "--config",
        str(PROJECT_ROOT / "config" / "config.toml"),
        "--confirm-drive-synchronized",
        "--json",
    ]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0
    assert json.loads(result.output)["run_id"] == "run-id"

    monkeypatch.setattr(
        InventoryService,
        "run",
        lambda _self, **_kwargs: replace(report, resumed=True, authoritative=False),
    )
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 1
    assert json.loads(result.output)["authoritative"] is False

    def fail(_self: InventoryService, **_kwargs: object) -> None:
        raise InventoryError("controlled inventory failure")

    monkeypatch.setattr(InventoryService, "run", fail)
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"
    assert "controlled inventory failure" in payload["error"]
