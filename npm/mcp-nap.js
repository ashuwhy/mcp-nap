#!/usr/bin/env node
"use strict";

const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const system = `${process.platform}-${process.arch}`;
const program = path.join(__dirname, "bin", system, process.platform === "win32" ? "mcp-nap.exe" : "mcp-nap");
const args = process.argv.slice(2);

if (!fs.existsSync(program)) {
  console.error(`mcp-nap: the npm package has no program for ${system}`);
  process.exit(1);
}

// A node that waits next to a sleeping server would cost more memory than mcp-nap does.
if (process.execve && process.platform !== "win32") {
  process.execve(program, [program, ...args], process.env);
}

const nap = spawn(program, args, { stdio: "inherit" });
for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(signal, () => nap.kill(signal));
}
nap.on("error", (err) => {
  console.error(`mcp-nap: could not run ${program}: ${err.message}`);
  process.exit(1);
});
nap.on("exit", (code, signal) => process.exit(signal ? 128 + os.constants.signals[signal] : code));
