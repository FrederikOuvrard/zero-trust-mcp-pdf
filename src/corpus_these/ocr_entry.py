"""Minimal command entry for one disposable OCR worker process."""

from __future__ import annotations

import argparse
import json
import ntpath
import os
import sys
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

from corpus_these.ocr_worker import PdfWorkerJob, run_pdf_worker

MAX_JOB_BYTES = 1024**2
MAX_ERROR_CHARACTERS = 1_000


def _read_job(path: Path) -> PdfWorkerJob:
    if not path.is_file():
        raise ValueError("Worker job file is missing")
    if path.stat().st_size > MAX_JOB_BYTES:
        raise ValueError("Worker job exceeds the bounded IPC limit")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Worker job must be a JSON object")
    for field in ("allowed_roots", "excluded_roots"):
        value = payload.get(field)
        if value is not None:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"Invalid worker sequence field: {field}")
            payload[field] = tuple(value)
    page_indices = payload.get("page_indices")
    if page_indices is not None:
        if not isinstance(page_indices, list) or not all(
            isinstance(item, int) and not isinstance(item, bool) for item in page_indices
        ):
            raise ValueError("Invalid worker sequence field: page_indices")
        payload["page_indices"] = tuple(page_indices)
    return PdfWorkerJob(**payload)


def _safe_report_path(path: Path, job: PdfWorkerJob) -> Path:
    report = path.resolve(strict=False)
    temporary_root = Path(job.temp_directory).resolve(strict=True)
    report_parent = report.parent.resolve(strict=True)
    if os.name == "nt":
        if ntpath.splitdrive(str(temporary_root))[0].casefold() != "d:":
            raise ValueError("Worker reports are restricted to the managed D: drive")
        report_key = ntpath.normcase(ntpath.normpath(str(report_parent)))
        temporary_key = ntpath.normcase(ntpath.normpath(str(temporary_root)))
        if ntpath.commonpath((report_key, temporary_key)) != temporary_key:
            raise ValueError("Worker report must remain inside the managed temporary directory")
    elif os.path.commonpath((report_parent, temporary_root)) != str(temporary_root):
        raise ValueError("Worker report must remain inside the managed temporary directory")
    for component in (report_parent, *report_parent.parents):
        if component == temporary_root.parent:
            break
        if component.is_symlink():
            raise ValueError("Worker report path cannot contain a symbolic link")
    if report.name != f"{job.job_id}.report.json":
        raise ValueError("Worker report must use the opaque job identifier")
    return report


def _write_report(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(".partial.json")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_JOB_BYTES:
        raise ValueError("Worker report exceeds the bounded IPC limit")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(encoded)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--job", required=True)
    parser.add_argument("--report", required=True)
    arguments = parser.parse_args(argv)
    job: PdfWorkerJob | None = None
    report_path: Path | None = None
    try:
        job = _read_job(Path(arguments.job))
        report_path = _safe_report_path(Path(arguments.report), job)
        report = run_pdf_worker(job)
        _write_report(report_path, asdict(report))
        return 0 if report.status in {"completed", "partial"} else 1
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        detail = str(exc).replace("\r", " ").replace("\n", " ")[:MAX_ERROR_CHARACTERS]
        payload = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error_detail": detail,
        }
        if job is not None:
            payload["job_id"] = job.job_id
            payload["document_id"] = job.document_id
        if report_path is not None:
            with suppress(OSError):
                _write_report(report_path, payload)
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
