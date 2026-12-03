"""Drive scripts/check_test_count.py through its real command entry."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_test_count.py"
CARGO_OK = (
    "test result: ok. {n} passed; 0 failed; 0 ignored; "
    "0 measured; 0 filtered out; finished in 0.01s\n"
)


def run_checker(fmt, expected, payload, returncode=0):
    program = (
        "import sys; sys.stdout.write(sys.argv[1]); "
        "raise SystemExit(int(sys.argv[2]))"
    )
    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "nested" / "run.log"
        completed = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--format",
                fmt,
                "--expected",
                str(expected),
                "--log",
                str(log_path),
                "--",
                sys.executable,
                "-c",
                program,
                payload,
                str(returncode),
            ],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        logged = log_path.read_text() if log_path.exists() else ""
    return completed.returncode, completed.stderr, logged


class CheckTestCountTests(unittest.TestCase):
    def test_unique_passed_equals_expected_exits_zero(self):
        code, err, logged = run_checker("cargo", 1, CARGO_OK.format(n=1))
        self.assertEqual(code, 0, err)
        self.assertIn("1 passed", logged)

    def test_zero_tests_and_missing_result_line_fail(self):
        zero = (
            "running 0 tests\n"
            "test result: ok. 0 passed; 0 failed; 0 ignored; "
            "0 measured; 0 filtered out; finished in 0.00s\n"
        )
        code, err, _logged = run_checker("cargo", 0, zero)
        self.assertNotEqual(code, 0)
        self.assertIn("zero tests", err)
        code, err, _logged = run_checker("cargo", 1, "running 1 test\n")
        self.assertNotEqual(code, 0)
        self.assertIn("no result line", err)

    def test_multiple_result_lines_fail(self):
        payload = CARGO_OK.format(n=1) + CARGO_OK.format(n=1)
        code, err, _logged = run_checker("cargo", 1, payload)
        self.assertNotEqual(code, 0)
        self.assertIn("multiple result lines", err)

    def test_passed_count_mismatch_fails(self):
        code, err, _logged = run_checker("cargo", 2, CARGO_OK.format(n=1))
        self.assertNotEqual(code, 0)
        self.assertIn("passed count mismatch", err)

    def test_nonzero_ignored_fails(self):
        payload = (
            "test result: ok. 1 passed; 0 failed; 2 ignored; "
            "0 measured; 0 filtered out; finished in 0.01s\n"
        )
        code, err, _logged = run_checker("cargo", 1, payload)
        self.assertNotEqual(code, 0)
        self.assertIn("nonzero ignored", err)

    def test_unittest_output_uses_same_strict_rule(self):
        good = "Ran 3 tests in 0.001s\n\nOK\n"
        code, err, _logged = run_checker("unittest", 3, good)
        self.assertEqual(code, 0, err)
        skipped = "Ran 3 tests in 0.001s\n\nOK (skipped=1)\n"
        code, err, _logged = run_checker("unittest", 3, skipped)
        self.assertNotEqual(code, 0)
        self.assertIn("nonzero ignored", err)
        mismatch = "Ran 3 tests in 0.001s\n\nOK\n"
        code, err, _logged = run_checker("unittest", 4, mismatch)
        self.assertNotEqual(code, 0)
        self.assertIn("passed count mismatch", err)


if __name__ == "__main__":
    unittest.main()
