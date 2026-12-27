import { globSync } from "node:fs";
import path from "node:path";
import { runBun } from "./run-bun.mjs";

const frontend = path.resolve(import.meta.dirname, "..");
const testFiles = globSync("client/src/**/*.test.ts", { cwd: frontend })
  .map((file) => `./${file.replaceAll("\\", "/")}`)
  .sort();

if (testFiles.length === 0) {
  console.error("No logic test files matched client/src/**/*.test.ts.");
  process.exitCode = 1;
} else {
  runBun(["test", "--isolate", "--parallel=4", ...process.argv.slice(2), ...testFiles]);
}
