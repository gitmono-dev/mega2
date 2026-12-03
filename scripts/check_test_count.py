#!/usr/bin/env python3
"""Run one test command and accept only a single matching passed-count line."""

import argparse
import re
import subprocess
import sys
from pathlib import Path

CARGO_RESULT = re.compile(
    r"^test result: ok\. (\d+) passed; (\d+) failed; (\d+) ignored; "
    r"(\d+) measured; (\d+) filtered out; finished in .+$"
)
CARGO_ANY = re.compile(r"^test result:")
UNIT_RAN = re.compile(r"^Ran (\d+) tests? in .+$")
UNIT_OK = re.compile(r"^OK(?: \((.+)\))?$")


def judge(text, fmt, expected, returncode):
    """Return (ok, reason) for one captured test log."""
    if returncode != 0:
        return False, "child exit nonzero"
    lines = text.splitlines()
    if fmt == "cargo":
        result_lines = [line for line in lines if CARGO_ANY.match(line)]
        if not result_lines:
            return False, "no result line"
        if len(result_lines) != 1:
            return False, "multiple result lines"
        matched = CARGO_RESULT.match(result_lines[0])
        if matched is None:
            return False, "result line rejected"
        passed = int(matched.group(1))
        failed = int(matched.group(2))
        ignored = int(matched.group(3))
        if any(line.strip() == "running 0 tests" for line in lines) or passed == 0:
            return False, "zero tests"
        if failed != 0:
            return False, "nonzero failed"
        if ignored != 0:
            return False, "nonzero ignored"
        if passed != expected:
            return False, "passed count mismatch"
        return True, "ok"
    if fmt == "unittest":
        ran_lines = [line for line in lines if UNIT_RAN.match(line)]
        if not ran_lines:
            return False, "no result line"
        if len(ran_lines) != 1:
            return False, "multiple result lines"
        passed = int(UNIT_RAN.match(ran_lines[0]).group(1))
        ok_lines = [line for line in lines if line == "OK" or line.startswith("OK ") or line.startswith("FAILED")]
        if len(ok_lines) != 1:
            return False, "no result line" if not ok_lines else "multiple result lines"
        status = UNIT_OK.match(ok_lines[0])
        if status is None:
            return False, "result line rejected"
        detail = status.group(1) or ""
        ignored = 0
        for part in detail.split(", "):
            if part.startswith("skipped=") or part.startswith("ignored="):
                ignored += int(part.split("=", 1)[1])
        if passed == 0:
            return False, "zero tests"
        if ignored != 0:
            return False, "nonzero ignored"
        if passed != expected:
            return False, "passed count mismatch"
        return True, "ok"
    return False, "unknown format"


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Assert one test result line.")
    parser.add_argument("--format", required=True, choices=("cargo", "unittest"))
    parser.add_argument("--expected", required=True, type=int)
    parser.add_argument("--log", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("missing command")
    if args.expected < 0:
        parser.error("expected must be >= 0")
    return args, command


def main(argv=None):
    args, command = parse_args(sys.argv[1:] if argv is None else argv)
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log_path.write_bytes(completed.stdout)
    text = completed.stdout.decode("utf-8", errors="replace")
    ok, reason = judge(text, args.format, args.expected, completed.returncode)
    if not ok:
        print(reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
