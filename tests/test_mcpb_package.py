from __future__ import annotations

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from corpus_these import __version__

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MCPB_ROOT = PROJECT_ROOT / "mcpb"
MANIFEST_PATH = MCPB_ROOT / "manifest.json"
SERVER_PATH = MCPB_ROOT / "server" / "index.js"

PYTHON_EXECUTABLE = r"D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe"
PYTHON_ARGUMENTS = ["-I", "-B", "-m", "corpus_these.mcp_entry"]
TEMP_DIRECTORY = r"D:\TheseIA\temp"


def _manifest() -> dict[str, object]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _server_source() -> str:
    return SERVER_PATH.read_text(encoding="utf-8")


def test_manifest_has_the_required_mcpb_03_contract() -> None:
    manifest = _manifest()

    assert manifest["manifest_version"] == "0.3"
    assert manifest["name"] == "corpus-these-read-only"
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["version"] == __version__ == project["project"]["version"]
    assert manifest["display_name"] == "Corpus Thèse — recherche locale"
    assert isinstance(manifest["description"], str) and manifest["description"]
    assert manifest["author"] == {"name": "Frédérik Ouvrard"}
    assert manifest["server"] == {
        "type": "node",
        "entry_point": "server/index.js",
        "mcp_config": {
            "command": "node",
            "args": ["${__dirname}/server/index.js"],
            "env": {
                "NODE_OPTIONS": "",
                "NODE_PATH": "",
            },
        },
    }


def test_manifest_is_windows_only_and_exposes_exactly_two_fixed_tools() -> None:
    manifest = _manifest()

    assert manifest["compatibility"] == {
        "platforms": ["win32"],
        "runtimes": {"node": ">=18.0.0"},
    }
    tools = manifest["tools"]
    assert isinstance(tools, list)
    assert len(tools) == 2
    assert {tool["name"] for tool in tools} == {"search_corpus", "get_passage"}
    assert all(isinstance(tool["description"], str) and tool["description"] for tool in tools)
    assert manifest["tools_generated"] is False
    assert manifest["prompts_generated"] is False


def test_manifest_offers_no_user_authority_or_broad_permission() -> None:
    manifest = _manifest()
    serialized = json.dumps(manifest, ensure_ascii=False).casefold()

    assert "user_config" not in manifest
    assert "permissions" not in manifest
    assert "prompts" not in manifest
    assert "resources" not in manifest
    assert "${user_config" not in serialized
    assert "http://" not in serialized
    assert "https://" not in serialized
    assert "google drive" in serialized
    assert "ne donne pas" in serialized
    assert manifest["server"]["mcp_config"]["env"] == {
        "NODE_OPTIONS": "",
        "NODE_PATH": "",
    }


def test_node_wrapper_pins_process_authority_and_has_no_network_surface() -> None:
    source = _server_source()
    lowered = source.casefold()

    assert (
        "const PYTHON_EXECUTABLE = "
        "String.raw`D:\\TheseIA\\runtimes\\venvs\\corpus-these\\Scripts\\python.exe`;" in source
    )
    assert "const TEMP_DIRECTORY = String.raw`D:\\TheseIA\\temp`;" in source
    for argument in PYTHON_ARGUMENTS:
        assert json.dumps(argument) in source
    assert "process.argv.length !== 2" in source
    assert "spawn(PYTHON_EXECUTABLE, PYTHON_ARGUMENTS" in source
    assert "cwd: TEMP_DIRECTORY" in source
    assert "env: CHILD_ENVIRONMENT" in source
    assert "shell: false" in source
    assert 'stdio: ["pipe", "pipe", "pipe"]' in source
    assert "process.env" not in source

    allowed_require = 'require("node:child_process")'
    assert source.count("require(") == 1
    assert allowed_require in source
    for forbidden in (
        "node:http",
        "node:https",
        "node:net",
        "node:tls",
        "fetch(",
        "websocket",
        "xmlhttprequest",
        "exec(",
        "execfile(",
        "fork(",
        "shell: true",
    ):
        assert forbidden not in lowered


def test_node_wrapper_relays_stdio_and_terminates_its_direct_child() -> None:
    source = _server_source()

    assert "process.stdin.pipe(child.stdin)" in source
    assert "child.stdout.pipe(process.stdout)" in source
    assert "child.stderr.pipe(process.stderr)" in source
    assert 'process.once("exit", () => terminateChild())' in source
    assert '["SIGINT", "SIGTERM", "SIGHUP"]' in source
    assert "child.kill(signal)" in source


def test_bundle_source_tree_contains_only_the_declared_files() -> None:
    files = {
        path.relative_to(MCPB_ROOT).as_posix() for path in MCPB_ROOT.rglob("*") if path.is_file()
    }
    assert files == {"manifest.json", "server/index.js"}


def test_node_wrapper_synthetic_spawn_contract_without_touching_windows_or_drive() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed in this test environment")

    harness = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const pipes = [];
const kills = [];
const processListeners = {};
const childListeners = {};
function stream(name) {
  return {
    name,
    destroyed: false,
    pipe(destination) { pipes.push([name, destination.name]); return destination; },
    unpipe(destination) { pipes.push(["unpipe:" + name, destination.name]); },
    pause() { pipes.push(["pause:" + name]); },
    write() { throw new Error("unexpected diagnostic"); },
  };
}
const fakeProcess = {
  platform: "win32",
  argv: ["node", "index.js"],
  stdin: stream("parent.stdin"),
  stdout: stream("parent.stdout"),
  stderr: stream("parent.stderr"),
  exitCode: undefined,
  once(name, callback) { processListeners[name] = callback; },
};
const child = {
  stdin: stream("child.stdin"),
  stdout: stream("child.stdout"),
  stderr: stream("child.stderr"),
  killed: false,
  once(name, callback) { childListeners[name] = callback; },
  kill(signal) { kills.push(signal); this.killed = true; return true; },
};
let invocation;
function fakeSpawn(command, args, options) {
  invocation = {command, args: Array.from(args), options};
  return child;
}
vm.runInNewContext(source, {
  process: fakeProcess,
  require(specifier) {
    if (specifier !== "node:child_process") throw new Error("unexpected module");
    return {spawn: fakeSpawn};
  },
});
processListeners.exit();
console.log(JSON.stringify({invocation, pipes, kills, listeners: Object.keys(processListeners)}));
"""
    result = subprocess.run(
        [node, "-e", harness, str(SERVER_PATH)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    observed = json.loads(result.stdout)

    assert result.stderr == ""
    assert observed["invocation"] == {
        "command": PYTHON_EXECUTABLE,
        "args": PYTHON_ARGUMENTS,
        "options": {
            "cwd": TEMP_DIRECTORY,
            "env": {
                "TEMP": TEMP_DIRECTORY,
                "TMP": TEMP_DIRECTORY,
                "TMPDIR": TEMP_DIRECTORY,
            },
            "shell": False,
            "stdio": ["pipe", "pipe", "pipe"],
            "windowsHide": True,
        },
    }
    assert observed["pipes"] == [
        ["parent.stdin", "child.stdin"],
        ["child.stdout", "parent.stdout"],
        ["child.stderr", "parent.stderr"],
    ]
    assert observed["kills"] == ["SIGTERM"]
    assert set(observed["listeners"]) == {"exit", "SIGINT", "SIGTERM", "SIGHUP"}
