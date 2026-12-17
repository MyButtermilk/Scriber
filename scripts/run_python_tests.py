"""Local suite entry point. Workers run plain pytest, never this launcher."""

from __future__ import annotations

import argparse
import os
from importlib.util import find_spec

import pytest

SERIAL_PROBES = (
    "SCRIBER_RUN_HOST_PROFILE_SMOKE",
    "SCRIBER_RUN_WINDOWS_CLIPBOARD_SMOKE",
    "SCRIBER_RUN_WINDOWS_OFFICE_SMOKE",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="Test files, or omit to run the full suite")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("--junitxml")
    parser.add_argument("--serial", action="store_true", help="Run tests in one process")
    options = parser.parse_args(argv)
    if "PYTEST_XDIST_WORKER" in os.environ:
        parser.error("Do not start a nested suite inside a pytest worker")

    args = ["-q"] if options.quiet else ["-ra"]
    if options.junitxml:
        args.append(f"--junitxml={options.junitxml}")
    bulk = not options.paths or options.paths == ["tests"] or len(options.paths) >= 4
    serial = options.serial or any(os.getenv(flag) == "1" for flag in SERIAL_PROBES)
    if not os.getenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD") and find_spec("xdist") is not None:
        if serial:
            args.extend(["-n", "0"])
        elif bulk and not os.getenv("PYTEST_ADDOPTS"):
            args.extend(["-n", "4", "--dist", "loadfile"])
    return pytest.main([*args, *options.paths])


if __name__ == "__main__":
    raise SystemExit(main())
