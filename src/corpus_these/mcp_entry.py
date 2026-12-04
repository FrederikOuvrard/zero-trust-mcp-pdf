"""Production-only entry point for the bounded local MCP stdio server.

Invoke only as ``python.exe -I -B -m corpus_these.mcp_entry``.  The launcher accepts no
arguments, pins the configuration path, removes common credential/proxy variables, and refuses
anything other than a non-elevated Windows process.  It deliberately imports the application
facade only after those preflight checks have succeeded.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, MutableMapping, Sequence
from typing import BinaryIO, TextIO

CANONICAL_CONFIG_PATH = r"D:\TheseIA\app\corpus-these\config\config.toml"
CANONICAL_TEMP_DIRECTORY = r"D:\TheseIA\temp"
STARTUP_ERROR = "Corpus These MCP could not start safely."
MAX_STARTUP_ERROR_CHARACTERS = 96

_TEMPORARY_VARIABLES = frozenset({"temp", "tmp", "tmpdir"})
_PROXY_VARIABLES = frozenset(
    {
        "all_proxy",
        "ftp_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
_SECRET_VARIABLES = frozenset(
    {
        "anthropic_api_key",
        "aws_access_key_id",
        "aws_config_file",
        "aws_secret_access_key",
        "aws_session_token",
        "aws_shared_credentials_file",
        "azure_client_id",
        "azure_client_secret",
        "azure_openai_api_key",
        "azure_tenant_id",
        "cohere_api_key",
        "database_url",
        "gh_token",
        "github_token",
        "google_api_key",
        "google_application_credentials",
        "groq_api_key",
        "hf_token",
        "huggingface_hub_token",
        "mistral_api_key",
        "netrc",
        "openai_api_key",
        "sslkeylogfile",
    }
)
_SECRET_SUFFIXES = (
    "_access_key",
    "_access_token",
    "_api_key",
    "_auth_token",
    "_client_secret",
    "_password",
    "_private_key",
    "_secret_key",
)

ConfigLoader = Callable[[str], object]
ServiceFactory = Callable[[object], object]
ServerRunner = Callable[..., None]
BooleanGuard = Callable[[], bool]


def _sanitize_environment(environment: MutableMapping[str, str]) -> None:
    """Remove ambient authority before application modules or configuration are loaded."""

    for key in tuple(environment):
        folded = key.casefold()
        if (
            folded in _TEMPORARY_VARIABLES
            or folded in _PROXY_VARIABLES
            or folded in _SECRET_VARIABLES
            or folded.endswith(_SECRET_SUFFIXES)
        ):
            environment.pop(key, None)
    environment["TEMP"] = CANONICAL_TEMP_DIRECTORY
    environment["TMP"] = CANONICAL_TEMP_DIRECTORY
    environment["TMPDIR"] = CANONICAL_TEMP_DIRECTORY


def _safe_python_mode() -> bool:
    """Require the isolated/no-bytecode flags promised by the production command."""

    return bool(sys.flags.isolated and sys.dont_write_bytecode)


def _windows_non_admin() -> bool:
    """Return false on non-Windows, elevation, or an indeterminate access token."""

    if os.name != "nt":
        return False
    try:
        import ctypes

        checker = ctypes.windll.shell32.IsUserAnAdmin
        checker.restype = ctypes.c_int
        return int(checker()) == 0
    except Exception:
        return False


def _default_config_loader(path: str) -> object:
    from corpus_these.config import load_config

    return load_config(path)


def _default_service_factory(config: object) -> object:
    from corpus_these.agent_service import AgentSearchService

    return AgentSearchService(config)


def _default_server_runner(
    service: object,
    *,
    stdin: BinaryIO | None,
    stdout: BinaryIO | None,
    stderr: TextIO | None,
) -> None:
    from corpus_these.mcp_stdio import serve_stdio

    serve_stdio(service, stdin=stdin, stdout=stdout, stderr=stderr)  # type: ignore[arg-type]


def _write_startup_error(stderr: TextIO) -> None:
    message = STARTUP_ERROR[:MAX_STARTUP_ERROR_CHARACTERS]
    try:
        stderr.write(message + "\n")
        stderr.flush()
    except Exception:
        pass


def _run_entry(
    *,
    argv: Sequence[str] | None = None,
    environment: MutableMapping[str, str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    stderr: TextIO | None = None,
    config_loader: ConfigLoader | None = None,
    service_factory: ServiceFactory | None = None,
    server_runner: ServerRunner | None = None,
    python_mode_guard: BooleanGuard | None = None,
    windows_non_admin_guard: BooleanGuard | None = None,
) -> int:
    """Injectable test seam around the fixed-authority production launcher."""

    actual_argv = tuple(sys.argv if argv is None else argv)
    actual_environment = os.environ if environment is None else environment
    error_stream = sys.stderr if stderr is None else stderr
    load = _default_config_loader if config_loader is None else config_loader
    make_service = _default_service_factory if service_factory is None else service_factory
    serve = _default_server_runner if server_runner is None else server_runner
    safe_python = _safe_python_mode if python_mode_guard is None else python_mode_guard
    safe_windows = (
        _windows_non_admin if windows_non_admin_guard is None else windows_non_admin_guard
    )

    try:
        _sanitize_environment(actual_environment)
        if len(actual_argv) != 1 or not safe_python() or not safe_windows():
            raise RuntimeError
        config = load(CANONICAL_CONFIG_PATH)
        service = make_service(config)
    except KeyboardInterrupt:
        _write_startup_error(error_stream)
        return 130
    except Exception:
        _write_startup_error(error_stream)
        return 2

    try:
        serve(
            service,
            stdin=stdin,
            stdout=stdout,
            stderr=error_stream,
        )
    except KeyboardInterrupt:
        _write_startup_error(error_stream)
        return 130
    except Exception:
        _write_startup_error(error_stream)
        return 3
    return 0


def main() -> int:
    """Run the fixed production entry point and return a process exit status."""

    return _run_entry()


if __name__ == "__main__":
    raise SystemExit(main())
