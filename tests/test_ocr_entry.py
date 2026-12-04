from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus_these import ocr_entry
from corpus_these.ocr_worker import SourceIdentity, WorkerReport


def _job_payload(tmp_path: Path) -> dict:
    source_root = tmp_path / "source"
    source_root.mkdir()
    source = source_root / "sample.pdf"
    source.write_bytes(b"%PDF-1.7\n")
    artifacts = tmp_path / "artifacts"
    controls = tmp_path / "controls"
    artifacts.mkdir()
    controls.mkdir()
    return {
        "job_id": "job_0123456789abcdef",
        "document_id": "document-1",
        "source_path": str(source),
        "allowed_roots": [str(source_root)],
        "excluded_roots": [],
        "artifact_directory": str(artifacts),
        "temp_directory": str(tmp_path),
        "tesseract_executable": str(tmp_path / "tesseract"),
        "tessdata_fast": str(tmp_path / "fast"),
        "tessdata_best": str(tmp_path / "best"),
        "sample_pages": 1,
    }


def test_entry_writes_one_bounded_success_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _job_payload(tmp_path)
    job_file = tmp_path / "controls" / "job.json"
    report_file = tmp_path / "controls" / f"{payload['job_id']}.report.json"
    job_file.write_text(json.dumps(payload), encoding="utf-8")
    artifact = tmp_path / "artifacts" / f"{payload['job_id']}.jsonl"
    identity = SourceIdentity(str(tmp_path / "source" / "sample.pdf"), 9, 1, 2, 3, True)

    def fake_worker(job):
        assert job.sample_pages == 1
        return WorkerReport(
            schema_version=2,
            job_id=job.job_id,
            document_id=job.document_id,
            status="completed",
            artifact_path=str(artifact),
            page_count=1,
            pages_requested=1,
            pages_completed=1,
            pages_failed=0,
            native_pages=1,
            ocr_pages=0,
            blank_pages=0,
            source_identity=identity,
            source_sha256="a" * 64,
            language_profile="french_latin",
            elapsed_seconds=0.1,
        )

    monkeypatch.setattr(ocr_entry, "run_pdf_worker", fake_worker)
    assert ocr_entry.main(["--job", str(job_file), "--report", str(report_file)]) == 0
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["status"] == "completed"
    assert report["document_id"] == "document-1"
    assert not report_file.with_suffix(".partial.json").exists()


def test_entry_rejects_report_outside_managed_temp(tmp_path: Path) -> None:
    payload = _job_payload(tmp_path)
    job_file = tmp_path / "controls" / "job.json"
    job_file.write_text(json.dumps(payload), encoding="utf-8")
    outside = tmp_path.parent / f"{payload['job_id']}.report.json"
    assert ocr_entry.main(["--job", str(job_file), "--report", str(outside)]) == 1
    assert not outside.exists()
