from __future__ import annotations

from copy import deepcopy

import pytest

BASE_CONFIG = {
    "schema_version": 4,
    "paths": {
        "drive_root": r"D:\GoogleDrive",
        "source_roots": [
            r"D:\GoogleDrive\Thèse",
            r"D:\GoogleDrive\Thèse modèle",
        ],
        "excluded_roots": [
            r"D:\GoogleDrive\Rédaction",
            r"D:\GoogleDrive\Anglais",
            r"D:\GoogleDrive\Cours",
            r"D:\GoogleDrive\Dossier de location",
            r"D:\GoogleDrive\Recettes",
            r"D:\GoogleDrive\Réinscription",
            r"D:\GoogleDrive\.tmp.drivedownload",
            r"D:\GoogleDrive\.tmp.driveupload",
            r"D:\GoogleDrive.tmp.drivedownload",
            r"D:\GoogleDrive.tmp.driveupload",
        ],
        "index_database": r"D:\TheseIA\data\index\corpus.sqlite3",
        "search_database": r"D:\TheseIA\data\index\search.sqlite3",
        "ocr_store": r"D:\TheseIA\data\ocr-store",
        "temp_directory": r"D:\TheseIA\temp",
        "log_directory": r"D:\TheseIA\logs",
        "state_directory": r"D:\TheseIA\state",
    },
    "tools": {
        "uv_executable": r"D:\TheseIA\runtimes\python-bin\uv.exe",
        "python_executable": (r"D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe"),
        "tesseract_executable": r"D:\TheseIA\runtimes\tesseract\tesseract.exe",
        "tessdata_fast": r"D:\TheseIA\models\tessdata-fast",
        "tessdata_best": r"D:\TheseIA\models\tessdata-best",
        "git_executable": r"D:\TheseIA\tools\Git\cmd\git.exe",
        "git_bash_executable": r"D:\TheseIA\tools\Git\bin\bash.exe",
        "tessdata_hash_manifest": r"D:\TheseIA\state\tessdata-sha256.csv",
    },
    "runtime": {
        "ocr_workers": 4,
        "tesseract_threads_per_worker": 1,
        "sqlite_writers": 1,
        "max_inflight_pages": 8,
        "gpu_workers": 0,
    },
    "inventory": {
        "progress_interval_seconds": 5.0,
        "max_files": 2_000_000,
        "max_errors": 1_000,
    },
    "pilot": {
        "max_documents": 12,
        "pages_per_document": 12,
        "max_total_pages": 144,
        "workers": 1,
        "worker_memory_gib": 4.0,
        "worker_timeout_seconds": 3_600,
        "tesseract_timeout_seconds": 300,
        "render_dpi": 300,
        "max_render_pixels": 25_000_000,
        "max_page_dimension": 32_768,
        "max_document_pages": 200_000,
        "max_worker_output_bytes": 1_048_576,
        "max_task_temp_mib": 512,
        "min_available_memory_gib": 16.0,
        "stop_available_memory_gib": 8.0,
        "native_min_characters": 80,
        "best_retry_confidence": 65.0,
        "chunk_characters": 1_400,
        "chunk_overlap": 180,
        "max_page_text_characters": 500_000,
        "progress_interval_seconds": 5.0,
    },
    "safety": {
        "warn_free_percent": 25.0,
        "stop_free_percent": 20.0,
        "stop_free_gib": 500.0,
        "expected_fast_models": 28,
        "expected_best_models": 28,
        "minimum_sqlite_version": "3.51.3",
        "expected_uv_version": "0.12.3",
        "expected_tesseract_version": "5.5.0",
    },
}


@pytest.fixture
def valid_payload() -> dict:
    return deepcopy(BASE_CONFIG)
