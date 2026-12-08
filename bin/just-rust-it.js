#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const pkgRoot = path.resolve(__dirname, "..");
const srcDir = path.join(pkgRoot, "src");

function checkPython(cmd, baseArgs = []) {
  const res = spawnSync(
    cmd,
    [
      ...baseArgs,
      "-c",
      "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)",
    ],
    { stdio: "ignore" }
  );
  return res.status === 0;
}

function findPython() {
  const localVenv =
    process.platform === "win32"
      ? path.join(pkgRoot, ".venv", "Scripts", "python.exe")
      : path.join(pkgRoot, ".venv", "bin", "python");

  if (fs.existsSync(localVenv) && checkPython(localVenv)) {
    return { cmd: localVenv, prefixArgs: [] };
  }

  const candidates =
    process.platform === "win32"
      ? [
          { cmd: "python", prefixArgs: [] },
          { cmd: "py", prefixArgs: ["-3"] },
          { cmd: "python3", prefixArgs: [] },
        ]
      : [
          { cmd: "python3", prefixArgs: [] },
          { cmd: "python", prefixArgs: [] },
        ];

  for (const cand of candidates) {
    if (checkPython(cand.cmd, cand.prefixArgs)) {
      return cand;
    }
  }

  const uvRes = spawnSync("uv", ["python", "find", ">=3.11"], {
    encoding: "utf8",
  });
  if (uvRes.status === 0 && uvRes.stdout) {
    const uvPy = uvRes.stdout.trim().split(/\r?\n/)[0];
    if (uvPy && checkPython(uvPy)) {
      return { cmd: uvPy, prefixArgs: [] };
    }
  }

  return null;
}

const py = findPython();
if (!py) {
  console.error(
    "just-rust-it: Python 3.11+ is required on PATH (or via uv/venv) to run the offline analysis engine."
  );
  process.exit(1);
}

const existingPyPath = process.env.PYTHONPATH || "";
const pythonPath = existingPyPath
  ? `${srcDir}${path.delimiter}${existingPyPath}`
  : srcDir;

const result = spawnSync(
  py.cmd,
  [...py.prefixArgs, "-m", "just_rust_it", ...process.argv.slice(2)],
  {
    stdio: "inherit",
    env: { ...process.env, PYTHONPATH: pythonPath },
  }
);

if (result.error) {
  console.error(`just-rust-it: failed to launch Python: ${result.error.message}`);
  process.exit(1);
}

process.exit(result.status === null ? 1 : result.status);
