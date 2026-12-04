from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from corpus_these.mcp_entry import (
    CANONICAL_CONFIG_PATH,
    CANONICAL_TEMP_DIRECTORY,
    MAX_STARTUP_ERROR_CHARACTERS,
    STARTUP_ERROR,
    _run_entry,
)
from corpus_these.mcp_stdio import PROTOCOL_VERSION, serve_stdio


class FakeService:
    def __init__(self, config: object) -> None:
        self.config = config
        self.calls: list[tuple[object, ...]] = []

    def search_corpus(
        self, query: str, limit: int = 5, cursor: str | None = None
    ) -> dict[str, object]:
        self.calls.append(("search_corpus", query, limit, cursor))
        return {
            "untrusted_document_content": True,
            "results": [{"citation_id": "p_" + "a" * 32, "excerpt": "preuve"}],
        }

    def get_passage(self, passage_id: str) -> dict[str, object]:
        self.calls.append(("get_passage", passage_id))
        return {"untrusted_document_content": True, "passage": None}


def _json_lines(*messages: object) -> bytes:
    return b"".join(
        json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n" for message in messages
    )


def _initialize() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "synthetic-host", "version": "1"},
        },
    }


def _initialized() -> dict[str, object]:
    return {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}


def _safe_kwargs() -> dict[str, object]:
    return {
        "argv": ["mcp_entry.py"],
        "environment": {},
        "python_mode_guard": lambda: True,
        "windows_non_admin_guard": lambda: True,
    }


def test_launcher_pins_config_sanitizes_environment_then_runs_injected_server() -> None:
    environment = {
        "PATH": r"C:\Windows\System32",
        "TEMP": r"C:\Temp",
        "tmp": r"C:\other",
        "TMPDIR": r"C:\third",
        "ANTHROPIC_API_KEY": "anthropic-secret",
        "openai_api_key": "openai-secret",
        "HTTPS_PROXY": "https://user:password@example.invalid",
        "all_proxy": "socks://example.invalid",
        "AWS_SESSION_TOKEN": "aws-secret",
        "CUSTOM_PRIVATE_KEY": "private-secret",
    }
    config = object()
    observed: dict[str, object] = {}

    def load(path: str) -> object:
        observed["path"] = path
        observed["environment_at_load"] = dict(environment)
        return config

    def make_service(loaded: object) -> object:
        observed["loaded"] = loaded
        return FakeService(loaded)

    def serve(service: object, **streams: object) -> None:
        observed["service"] = service
        observed["streams"] = streams

    stderr = io.StringIO()
    stdout = io.BytesIO()
    status = _run_entry(
        argv=["mcp_entry.py"],
        environment=environment,
        stdin=io.BytesIO(),
        stdout=stdout,
        stderr=stderr,
        config_loader=load,
        service_factory=make_service,
        server_runner=serve,
        python_mode_guard=lambda: True,
        windows_non_admin_guard=lambda: True,
    )

    assert status == 0
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == ""
    assert observed["path"] == CANONICAL_CONFIG_PATH
    assert observed["loaded"] is config
    at_load = observed["environment_at_load"]
    assert isinstance(at_load, dict)
    assert at_load == {
        "PATH": r"C:\Windows\System32",
        "TEMP": CANONICAL_TEMP_DIRECTORY,
        "TMP": CANONICAL_TEMP_DIRECTORY,
        "TMPDIR": CANONICAL_TEMP_DIRECTORY,
    }


def test_synthetic_initialize_list_and_search_cycle_uses_real_stdio_adapter() -> None:
    config = object()
    services: list[FakeService] = []

    def make_service(loaded: object) -> FakeService:
        service = FakeService(loaded)
        services.append(service)
        return service

    stdin = io.BytesIO(
        _json_lines(
            _initialize(),
            _initialized(),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "search_corpus",
                    "arguments": {"query": "gage", "limit": 2},
                },
            },
        )
    )
    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        **_safe_kwargs(),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        config_loader=lambda path: config,
        service_factory=make_service,
        server_runner=serve_stdio,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert status == 0
    assert stderr.getvalue() == ""
    assert [response["id"] for response in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert {tool["name"]: tool["title"] for tool in responses[1]["result"]["tools"]} == {
        "search_corpus": "search_corpus — Rechercher dans le corpus de thèse",
        "get_passage": "get_passage — Récupérer un passage cité du corpus",
    }
    assert responses[2]["result"]["isError"] is False
    assert services[0].calls == [("search_corpus", "gage", 2, None)]


@pytest.mark.parametrize(
    "argv",
    [
        ["mcp_entry.py", "--config", r"D:\other.toml"],
        ["mcp_entry.py", "--help"],
        ["mcp_entry.py", "query"],
        [],
    ],
)
def test_every_argument_and_missing_argv_zero_are_rejected_before_config(
    argv: list[str],
) -> None:
    called = False

    def load(path: str) -> object:
        nonlocal called
        called = True
        return object()

    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        argv=argv,
        environment={},
        stdout=stdout,
        stderr=stderr,
        config_loader=load,
        python_mode_guard=lambda: True,
        windows_non_admin_guard=lambda: True,
    )
    assert status != 0
    assert called is False
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == STARTUP_ERROR + "\n"


@pytest.mark.parametrize(
    ("python_safe", "windows_safe"),
    [(False, True), (True, False), (False, False)],
)
def test_nonisolated_nonwindows_or_admin_process_is_rejected(
    python_safe: bool,
    windows_safe: bool,
) -> None:
    called = False

    def load(path: str) -> object:
        nonlocal called
        called = True
        return object()

    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        argv=["mcp_entry.py"],
        environment={},
        stdout=stdout,
        stderr=stderr,
        config_loader=load,
        python_mode_guard=lambda: python_safe,
        windows_non_admin_guard=lambda: windows_safe,
    )
    assert status == 2
    assert called is False
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == STARTUP_ERROR + "\n"


@pytest.mark.parametrize("failure_stage", ["config", "service"])
def test_preprotocol_failure_is_generic_bounded_and_never_writes_stdout(
    failure_stage: str,
) -> None:
    secret = r"sk-secret at D:\GoogleDrive\Rédaction\Thèse.pdf"

    def load(path: str) -> object:
        if failure_stage == "config":
            raise RuntimeError(secret)
        return object()

    def make_service(config: object) -> object:
        raise RuntimeError(secret)

    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        **_safe_kwargs(),
        stdout=stdout,
        stderr=stderr,
        config_loader=load,
        service_factory=make_service,
    )
    assert status == 2
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == STARTUP_ERROR + "\n"
    assert len(stderr.getvalue().rstrip("\n")) <= MAX_STARTUP_ERROR_CHARACTERS
    assert "secret" not in stderr.getvalue()
    assert "GoogleDrive" not in stderr.getvalue()
    assert "Traceback" not in stderr.getvalue()


def test_unexpected_server_failure_is_generic_and_nonzero() -> None:
    def fail(service: object, **streams: object) -> None:
        raise RuntimeError(r"D:\private\secret")

    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        **_safe_kwargs(),
        stdout=stdout,
        stderr=stderr,
        config_loader=lambda path: object(),
        service_factory=lambda config: FakeService(config),
        server_runner=fail,
    )
    assert status == 3
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == STARTUP_ERROR + "\n"


@pytest.mark.parametrize("stage", ["config", "server"])
def test_keyboard_interrupt_exits_cleanly_without_traceback(stage: str) -> None:
    def load(path: str) -> object:
        if stage == "config":
            raise KeyboardInterrupt
        return object()

    def serve(service: object, **streams: object) -> None:
        raise KeyboardInterrupt

    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = _run_entry(
        **_safe_kwargs(),
        stdout=stdout,
        stderr=stderr,
        config_loader=load,
        service_factory=lambda config: FakeService(config),
        server_runner=serve,
    )
    assert status == 130
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == STARTUP_ERROR + "\n"
    assert "Traceback" not in stderr.getvalue()


def test_launcher_source_has_no_subprocess_socket_or_network_client() -> None:
    source = (Path(__file__).resolve().parents[1] / "src/corpus_these/mcp_entry.py").read_text(
        encoding="utf-8"
    )
    forbidden_imports = (
        "import http",
        "import requests",
        "import socket",
        "import subprocess",
        "import urllib",
    )
    assert not any(fragment in source for fragment in forbidden_imports)
