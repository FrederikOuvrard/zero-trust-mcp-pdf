from __future__ import annotations

import inspect
import os
import sys
import time
from pathlib import Path

import pytest

from corpus_these.process_control import (
    BoundedProcessResult,
    ProcessExecutionError,
    ProcessLimits,
    ProcessTimeoutError,
    run_bounded_process,
)


def python_command(source: str, *arguments: str) -> list[str]:
    return [str(Path(sys.executable).resolve()), "-I", "-B", "-c", source, *arguments]


def test_process_limits_reject_unsafe_values() -> None:
    with pytest.raises(ValueError, match="positive"):
        ProcessLimits(process_memory_bytes=0)
    with pytest.raises(ValueError, match="at least"):
        ProcessLimits(process_memory_bytes=10, job_memory_bytes=9)
    with pytest.raises(ValueError, match="between 1 and 64"):
        ProcessLimits(active_process_limit=0)


def test_success_captures_binary_output_and_never_uses_a_shell(tmp_path: Path) -> None:
    marker = tmp_path / "shell-injection-marker"
    hostile_argument = f"; echo injected > {marker}"
    source = "import sys; print(sys.argv[1]); print('diagnostic', file=sys.stderr)"

    result = run_bounded_process(
        python_command(source, hostile_argument),
        timeout_seconds=10,
        cwd=tmp_path,
        check=True,
    )

    assert isinstance(result, BoundedProcessResult)
    assert result.returncode == 0
    assert result.timed_out is False
    assert hostile_argument in result.stdout_text()
    assert result.stderr_text().strip() == "diagnostic"
    assert not marker.exists()


def test_output_is_drained_but_retained_prefix_is_bounded(tmp_path: Path) -> None:
    source = "import os; os.write(1, b'A' * 200000); os.write(2, b'B' * 200000)"
    result = run_bounded_process(
        python_command(source),
        timeout_seconds=10,
        cwd=tmp_path,
        max_output_bytes=4096,
    )

    assert result.returncode == 0
    assert result.stdout == b"A" * 4096
    assert result.stderr == b"B" * 4096
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True


def test_timeout_kills_descendant_tree(tmp_path: Path) -> None:
    marker = tmp_path / "descendant-survived"
    descendant_source = (
        "import pathlib, sys, time; time.sleep(1.5); pathlib.Path(sys.argv[1]).write_text('alive')"
    )
    parent_source = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-I', '-B', '-c', sys.argv[1], sys.argv[2]]); "
        "time.sleep(30)"
    )

    result = run_bounded_process(
        python_command(parent_source, descendant_source, str(marker)),
        timeout_seconds=0.25,
        cwd=tmp_path,
    )

    assert result.timed_out is True
    assert result.returncode != 0
    time.sleep(1.75)
    assert not marker.exists(), "a descendant escaped the bounded process tree"


def test_normal_root_exit_also_cleans_up_descendants(tmp_path: Path) -> None:
    marker = tmp_path / "orphan-survived"
    descendant_source = (
        "import pathlib, sys, time; time.sleep(1.5); pathlib.Path(sys.argv[1]).write_text('alive')"
    )
    parent_source = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-I', '-B', '-c', sys.argv[1], sys.argv[2]])"
    )

    result = run_bounded_process(
        python_command(parent_source, descendant_source, str(marker)),
        timeout_seconds=10,
        cwd=tmp_path,
    )

    assert result.returncode == 0
    time.sleep(1.75)
    assert not marker.exists(), "a descendant survived after the root process exited"


def test_check_raises_structured_exit_and_timeout_errors(tmp_path: Path) -> None:
    with pytest.raises(ProcessExecutionError) as failure:
        run_bounded_process(
            python_command("raise SystemExit(7)"),
            timeout_seconds=10,
            cwd=tmp_path,
            check=True,
        )
    assert failure.value.result.returncode == 7
    assert failure.value.result.timed_out is False

    with pytest.raises(ProcessTimeoutError) as timeout:
        run_bounded_process(
            python_command("import time; time.sleep(30)"),
            timeout_seconds=0.1,
            cwd=tmp_path,
            check=True,
        )
    assert timeout.value.result.timed_out is True


def test_stdin_and_explicit_environment_are_supported(tmp_path: Path) -> None:
    source = (
        "import os, sys; "
        "payload = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(payload + os.environ['BOUND_TEST'].encode())"
    )
    environment = dict(os.environ)
    environment["BOUND_TEST"] = "-environment"
    result = run_bounded_process(
        python_command(source),
        timeout_seconds=10,
        cwd=tmp_path,
        env=environment,
        input_bytes=b"stdin",
        check=True,
    )
    assert result.stdout == b"stdin-environment"


def test_arguments_timeout_output_and_cwd_are_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute"):
        run_bounded_process(["python", "--version"], timeout_seconds=1)
    with pytest.raises(ValueError, match="finite and positive"):
        run_bounded_process(python_command("pass"), timeout_seconds=float("inf"))
    with pytest.raises(ValueError, match="positive"):
        run_bounded_process(python_command("pass"), timeout_seconds=1, max_output_bytes=0)
    with pytest.raises(FileNotFoundError):
        run_bounded_process(python_command("pass"), timeout_seconds=1, cwd=tmp_path / "missing")


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_windows_job_object_enforces_process_memory_limit(tmp_path: Path) -> None:
    result = run_bounded_process(
        python_command("bytearray(512 * 1024 * 1024)"),
        timeout_seconds=20,
        cwd=tmp_path,
        limits=ProcessLimits(
            process_memory_bytes=128 * 1024 * 1024,
            job_memory_bytes=192 * 1024 * 1024,
            active_process_limit=1,
        ),
    )
    assert result.returncode != 0
    assert result.timed_out is False


def test_implementation_does_not_offer_shell_or_breakaway_switches() -> None:
    parameters = inspect.signature(run_bounded_process).parameters
    assert "shell" not in parameters
    assert "creationflags" not in parameters
    assert "start_new_session" not in parameters
    assert "preexec_fn" not in parameters
    assert "CREATE_BREAKAWAY_FROM_JOB" not in inspect.getsource(run_bounded_process)
