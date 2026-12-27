import { spawn } from "node:child_process";
import { closeSync, existsSync, openSync, readFileSync, readSync } from "node:fs";
import path from "node:path";
import project from "../package.json" with { type: "json" };

const frontend = path.resolve(import.meta.dirname, "..");
const modules = path.join(frontend, "node_modules");
const version = project.devDependencies.bun;

export function nativeBunPackage(platform = process.platform, arch = process.arch, libc) {
  const os = { win32: "windows", android: "linux" }[platform] ?? platform;
  const cpu = arch === "arm64" ? "aarch64" : arch;
  const musl =
    platform === "linux" && (libc ? libc === "musl" : !process.report.getReport().header.glibcVersionRuntime);
  const suffix = platform === "android" ? "-android" : musl ? "-musl" : "";
  return `@oven/bun-${os}-${cpu}${suffix}`;
}

function pinnedPackage(dir, name) {
  const pkg = JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8"));
  if (pkg.name !== name || pkg.version !== version) throw new Error(`Expected local ${name}@${version}.`);
  return pkg;
}

// Before postinstall, bun/bin/bun.exe is a shell error message even on Windows.
// Check the native header without executing the placeholder or reading the whole binary.
function isNative(file) {
  if (!existsSync(file)) return false;
  const fd = openSync(file, "r");
  try {
    const header = Buffer.alloc(4);
    readSync(fd, header);
    if (process.platform === "win32") return header.toString("latin1", 0, 2) === "MZ";
    if (process.platform === "darwin") return ["cffaedfe", "cafebabe", "cafebabf"].includes(header.toString("hex"));
    return header.toString("latin1") === "\x7fELF";
  } finally {
    closeSync(fd);
  }
}

export function resolveBun() {
  const dir = path.join(modules, "bun");
  const bun = pinnedPackage(dir, "bun");
  // Bun's postinstall moves the native executable here on every platform.
  const installed = path.join(dir, "bin/bun.exe");
  if (isNative(installed)) return installed;

  const name = nativeBunPackage();
  if (bun.optionalDependencies?.[name] !== version) throw new Error(`Expected bun to depend on ${name}@${version}.`);
  const nested = path.join(dir, "node_modules", name);
  const native = existsSync(nested) ? nested : path.join(modules, name);
  pinnedPackage(native, name);
  const binary = path.join(native, "bin", process.platform === "win32" ? "bun.exe" : "bun");
  if (!isNative(binary)) throw new Error(`Missing native executable for ${name}@${version}.`);
  return binary;
}

export function runBun(args) {
  const label = args[0] === "test" ? "test runner" : "checker";
  let child;
  let launchFailed = false;
  let cancelled = false;
  const fail = (error) => {
    launchFailed = true;
    console.error(`Unable to start the local Bun ${label}: ${error.message}`);
    process.exitCode = 1;
  };
  const forwardSignal = (signal) => {
    cancelled = true;
    // Keep supervising Bun until it closes. Cancellation remains a failure
    // even if the child handles the signal and exits successfully.
    if (child && child.exitCode === null && child.signalCode === null) child.kill(signal);
  };
  const cleanup = () => {
    process.off("SIGINT", forwardSignal);
    process.off("SIGTERM", forwardSignal);
  };
  process.on("SIGINT", forwardSignal);
  process.on("SIGTERM", forwardSignal);

  try {
    child = spawn(resolveBun(), args, { cwd: frontend, stdio: "inherit" });
  } catch (error) {
    cleanup();
    fail(error);
    return;
  }
  child.once("error", fail);
  child.once("close", (code, signal) => {
    cleanup();
    if (signal) console.error(`The Bun ${label} terminated with ${signal}.`);
    process.exitCode = launchFailed || cancelled || signal ? 1 : (code ?? 1);
  });
}

if (import.meta.main) runBun(process.argv.slice(2));
