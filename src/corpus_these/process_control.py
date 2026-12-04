"""Bounded subprocess execution with Windows process-tree containment.

The OCR pipeline treats native PDF and OCR parsers as untrusted workers.  On
Windows every worker is placed in a Job Object before it is allowed to run.
Closing or terminating the job therefore also terminates every descendant.
POSIX uses a fresh process session as a testable, best-effort fallback.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

GIB = 1024**3
DEFAULT_OUTPUT_LIMIT_BYTES = 1024**2
_READ_CHUNK_SIZE = 64 * 1024
_TERMINATION_GRACE_SECONDS = 10.0


class ProcessControlError(RuntimeError):
    """Raised when a bounded worker cannot be launched or contained safely."""


class ProcessExecutionError(ProcessControlError):
    """Raised for a non-zero exit when ``check=True`` was requested."""

    def __init__(self, result: BoundedProcessResult) -> None:
        self.result = result
        super().__init__(
            f"Bounded process exited with code {result.returncode}: {result.executable}"
        )


class ProcessTimeoutError(ProcessControlError):
    """Raised for a timeout when ``check=True`` was requested."""

    def __init__(self, result: BoundedProcessResult) -> None:
        self.result = result
        super().__init__(
            f"Bounded process timed out after {result.duration_seconds:.3f}s: {result.executable}"
        )


@dataclass(frozen=True, slots=True)
class ProcessLimits:
    """Hard Windows Job Object limits for one worker tree."""

    process_memory_bytes: int = 4 * GIB
    job_memory_bytes: int = 6 * GIB
    active_process_limit: int = 3

    def __post_init__(self) -> None:
        if self.process_memory_bytes <= 0:
            raise ValueError("process_memory_bytes must be positive")
        if self.job_memory_bytes < self.process_memory_bytes:
            raise ValueError("job_memory_bytes must be at least process_memory_bytes")
        if not 1 <= self.active_process_limit <= 64:
            raise ValueError("active_process_limit must be between 1 and 64")


@dataclass(frozen=True, slots=True)
class BoundedProcessResult:
    """Result from one fully reaped bounded process tree."""

    args: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    duration_seconds: float

    @property
    def executable(self) -> str:
        return self.args[0]

    def stdout_text(self, encoding: str = "utf-8") -> str:
        return self.stdout.decode(encoding, errors="replace")

    def stderr_text(self, encoding: str = "utf-8") -> str:
        return self.stderr.decode(encoding, errors="replace")


class _BoundedCollector:
    """Drain a pipe completely while retaining only a bounded prefix."""

    def __init__(self, stream: BinaryIO, limit: int) -> None:
        self.stream = stream
        self.limit = limit
        self.buffer = bytearray()
        self.truncated = False
        self.thread = threading.Thread(target=self._read, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _read(self) -> None:
        try:
            while chunk := self.stream.read(_READ_CHUNK_SIZE):
                remaining = self.limit - len(self.buffer)
                if remaining > 0:
                    self.buffer.extend(chunk[:remaining])
                if len(chunk) > max(remaining, 0):
                    self.truncated = True
        except (OSError, ValueError):
            # Process termination can close a Windows pipe while a reader is blocked.
            return

    def finish(self) -> None:
        self.thread.join(_TERMINATION_GRACE_SECONDS)
        if self.thread.is_alive():
            with suppress(OSError):
                self.stream.close()
            self.thread.join(_TERMINATION_GRACE_SECONDS)
        if self.thread.is_alive():
            raise ProcessControlError("A worker output pipe did not close after tree termination")


if os.name == "nt":  # pragma: no cover - exercised by the Windows acceptance suite
    import ctypes
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NO_WINDOW = 0x08000000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _CONTROLLED_TERMINATION_EXIT_CODE = 0xC0DE0001

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    def _win_error(operation: str, error_code: int | None = None) -> ProcessControlError:
        code = ctypes.get_last_error() if error_code is None else error_code
        return ProcessControlError(f"{operation} failed: {ctypes.WinError(code)}")

    class _WindowsJob:
        """Own a configured Job Object and never permit an uncontained fallback."""

        def __init__(self, limits: ProcessLimits) -> None:
            handle = _kernel32.CreateJobObjectW(None, None)
            if not handle:
                raise _win_error("CreateJobObjectW")
            self.handle: wintypes.HANDLE | None = handle
            information = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            information.BasicLimitInformation.LimitFlags = (
                _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
                | _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
                | _JOB_OBJECT_LIMIT_JOB_MEMORY
            )
            information.BasicLimitInformation.ActiveProcessLimit = limits.active_process_limit
            information.ProcessMemoryLimit = limits.process_memory_bytes
            information.JobMemoryLimit = limits.job_memory_bytes
            if not _kernel32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(information),
                ctypes.sizeof(information),
            ):
                error = ctypes.get_last_error()
                self.close()
                raise _win_error("SetInformationJobObject", error)

        def assign(self, process: subprocess.Popen[bytes]) -> None:
            process_handle = wintypes.HANDLE(int(process._handle))  # type: ignore[attr-defined]
            if not _kernel32.AssignProcessToJobObject(self._require_handle(), process_handle):
                raise _win_error("AssignProcessToJobObject")

        def resume(self, process: subprocess.Popen[bytes]) -> None:
            process_handle = wintypes.HANDLE(int(process._handle))  # type: ignore[attr-defined]
            status = int(_ntdll.NtResumeProcess(process_handle))
            if status != 0:
                raise ProcessControlError(
                    f"NtResumeProcess failed with NTSTATUS 0x{status & 0xFFFFFFFF:08X}"
                )

        def terminate(self) -> None:
            handle = self.handle
            if handle is not None and not _kernel32.TerminateJobObject(
                handle, _CONTROLLED_TERMINATION_EXIT_CODE
            ):
                error = ctypes.get_last_error()
                if error:
                    raise _win_error("TerminateJobObject")

        def _require_handle(self) -> wintypes.HANDLE:
            if self.handle is None:
                raise ProcessControlError("Windows Job Object is already closed")
            return self.handle

        def close(self) -> None:
            handle = self.handle
            if handle is not None:
                self.handle = None
                if not _kernel32.CloseHandle(handle):
                    raise _win_error("CloseHandle(JobObject)")


def _validate_args(args: Sequence[str | os.PathLike[str]]) -> tuple[str, ...]:
    if isinstance(args, (str, bytes)) or not args:
        raise ValueError("args must be a non-empty sequence")
    normalized = tuple(os.fspath(argument) for argument in args)
    if any(not isinstance(argument, str) or "\x00" in argument for argument in normalized):
        raise ValueError("process arguments must be NUL-free strings")
    if not os.path.isabs(normalized[0]):
        raise ValueError("the worker executable must use an absolute path")
    return normalized


def _kill_posix_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def _wait_after_termination(process: subprocess.Popen[bytes]) -> None:
    try:
        process.wait(timeout=_TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        try:
            process.wait(timeout=_TERMINATION_GRACE_SECONDS)
        except subprocess.TimeoutExpired as final_exc:
            raise ProcessControlError(
                "Worker did not terminate after a forced tree kill"
            ) from final_exc
        raise ProcessControlError("Worker required a direct kill after tree termination") from exc


def _write_input(stream: BinaryIO, payload: bytes) -> None:
    try:
        stream.write(payload)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            stream.close()


def run_bounded_process(
    args: Sequence[str | os.PathLike[str]],
    *,
    timeout_seconds: float,
    limits: ProcessLimits | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
    max_output_bytes: int = DEFAULT_OUTPUT_LIMIT_BYTES,
    check: bool = False,
    hide_window: bool = True,
) -> BoundedProcessResult:
    """Run an absolute executable with bounded output and a killable process tree.

    Windows never falls back to an uncontained process: the child starts suspended,
    is assigned to a configured Job Object, and is resumed only after assignment.
    On POSIX, a new session permits a timeout (and normal cleanup) to kill the
    complete process group.  ``shell`` is deliberately not exposed and is always
    disabled.
    """

    normalized_args = _validate_args(args)
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")
    if max_output_bytes <= 0:
        raise ValueError("max_output_bytes must be positive")
    if input_bytes is not None and not isinstance(input_bytes, bytes):
        raise TypeError("input_bytes must be bytes or None")
    selected_limits = limits or ProcessLimits()
    normalized_cwd = None if cwd is None else os.fspath(Path(cwd).resolve(strict=True))

    popen_options: dict[str, object] = {
        "cwd": normalized_cwd,
        "env": None if env is None else dict(env),
        "stdin": subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
        "close_fds": True,
        "bufsize": 0,
    }
    job = None
    if os.name == "nt":  # pragma: no branch - platform decision
        job = _WindowsJob(selected_limits)  # type: ignore[name-defined]
        flags = _CREATE_SUSPENDED  # type: ignore[name-defined]
        if hide_window:
            flags |= _CREATE_NO_WINDOW  # type: ignore[name-defined]
        popen_options["creationflags"] = flags
    else:
        popen_options["start_new_session"] = True

    started = time.monotonic()
    try:
        process = subprocess.Popen(normalized_args, **popen_options)  # type: ignore[arg-type]
    except BaseException:
        if job is not None:
            job.close()
        raise

    if process.stdout is None or process.stderr is None:
        process.kill()
        _wait_after_termination(process)
        raise ProcessControlError("Worker pipes were not created")
    stdout = _BoundedCollector(process.stdout, max_output_bytes)
    stderr = _BoundedCollector(process.stderr, max_output_bytes)
    stdout.start()
    stderr.start()
    input_thread: threading.Thread | None = None
    timed_out = False

    try:
        if job is not None:
            try:
                job.assign(process)
                job.resume(process)
            except BaseException:
                try:
                    job.terminate()
                finally:
                    process.kill()
                    _wait_after_termination(process)
                raise

        if input_bytes is not None:
            if process.stdin is None:
                raise ProcessControlError("Worker stdin pipe was not created")
            input_thread = threading.Thread(
                target=_write_input,
                args=(process.stdin, input_bytes),
                daemon=True,
            )
            input_thread.start()

        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            if job is not None:
                job.terminate()
            else:
                _kill_posix_process_group(process)
            _wait_after_termination(process)
        else:
            # A worker is not allowed to leave descendants behind after its root exits.
            if job is not None:
                job.close()
                job = None
            else:
                _kill_posix_process_group(process)
    except BaseException:
        # Ctrl+C and unexpected supervisor failures have the same containment
        # guarantee as an ordinary timeout.
        try:
            if job is not None:
                job.terminate()
            elif os.name != "nt":
                _kill_posix_process_group(process)
        finally:
            if process.poll() is None:
                _wait_after_termination(process)
        raise
    finally:
        if input_thread is not None:
            input_thread.join(_TERMINATION_GRACE_SECONDS)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if job is not None:
            job.close()
        stdout.finish()
        stderr.finish()
        process.stdout.close()
        process.stderr.close()

    result = BoundedProcessResult(
        args=normalized_args,
        returncode=int(process.returncode),
        stdout=bytes(stdout.buffer),
        stderr=bytes(stderr.buffer),
        timed_out=timed_out,
        stdout_truncated=stdout.truncated,
        stderr_truncated=stderr.truncated,
        duration_seconds=time.monotonic() - started,
    )
    if check and result.timed_out:
        raise ProcessTimeoutError(result)
    if check and result.returncode != 0:
        raise ProcessExecutionError(result)
    return result
