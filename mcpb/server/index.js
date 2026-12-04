"use strict";

const { spawn } = require("node:child_process");

const PYTHON_EXECUTABLE = String.raw`D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe`;
const PYTHON_ARGUMENTS = Object.freeze([
  "-I",
  "-B",
  "-m",
  "corpus_these.mcp_entry",
]);
const TEMP_DIRECTORY = String.raw`D:\TheseIA\temp`;
const CHILD_ENVIRONMENT = Object.freeze({
  TEMP: TEMP_DIRECTORY,
  TMP: TEMP_DIRECTORY,
  TMPDIR: TEMP_DIRECTORY,
});
const STARTUP_ERROR = "Corpus These MCP extension could not start safely.\n";

function writeStartupError() {
  try {
    process.stderr.write(STARTUP_ERROR);
  } catch {
    // A closed host stderr is not recoverable and must not reveal additional details.
  }
}

if (process.platform !== "win32" || process.argv.length !== 2) {
  writeStartupError();
  process.exitCode = 2;
} else {
  const child = spawn(PYTHON_EXECUTABLE, PYTHON_ARGUMENTS, {
    cwd: TEMP_DIRECTORY,
    env: CHILD_ENVIRONMENT,
    shell: false,
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  });
  let childClosed = false;

  function terminateChild(signal = "SIGTERM") {
    if (childClosed || child.killed) {
      return;
    }
    try {
      child.kill(signal);
    } catch {
      // The direct child may already have terminated between the checks and kill().
    }
  }

  process.stdin.pipe(child.stdin);
  child.stdout.pipe(process.stdout);
  child.stderr.pipe(process.stderr);

  child.once("error", () => {
    writeStartupError();
    process.exitCode = 2;
    terminateChild();
  });

  child.once("close", (code, signal) => {
    childClosed = true;
    process.stdin.unpipe(child.stdin);
    process.stdin.pause();
    process.exitCode = Number.isInteger(code) ? code : signal === null ? 0 : 1;
  });

  process.once("exit", () => terminateChild());
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.once(signal, () => terminateChild(signal));
  }
}
