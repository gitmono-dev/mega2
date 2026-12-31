"""Deterministic deploy-local bundle, chunk limits, and standalone execution."""
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy-local.sh"
CHUNK_LIMIT = 32768


def run_build(flag, root=ROOT):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(root / "scripts" / "deploy_local" / "build.py"), flag],
        cwd=root,
        text=True,
        capture_output=True,
    )


def heredoc_sizes(text):
    sizes = []
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        stripped = lines[i].lstrip(" \t")
        token = None
        if "<<" in stripped and not stripped.lstrip().startswith("#"):
            pos = stripped.find("<<")
            if not stripped[pos:].startswith("<<<"):
                rest = stripped[pos + 2:].strip()
                if rest.startswith("'") or rest.startswith('"'):
                    rest = rest[1:]
                name = []
                for ch in rest:
                    if ch.isalnum() or ch == "_":
                        name.append(ch)
                    else:
                        break
                if name and (name[0].isalpha() or name[0] == "_"):
                    token = "".join(name)
        if token is None:
            i += 1
            continue
        i += 1
        size = 0
        while i < len(lines) and lines[i].rstrip("\r\n") != token:
            size += len(lines[i].encode("utf-8"))
            i += 1
        sizes.append(size)
        i += 1
    return sizes


class BuildDeterminismTests(unittest.TestCase):
    def test_rewrite_is_byte_identical_and_mode_0755(self):
        checked = run_build("--check")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(stat.S_IMODE(SCRIPT.stat().st_mode), 0o755)
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "bundle-copy"
            shutil.copytree(ROOT / "scripts" / "deploy_local", sandbox / "scripts" / "deploy_local")
            first = run_build("--write", root=sandbox)
            self.assertEqual(first.returncode, 0, first.stderr)
            out = sandbox / "deploy-local.sh"
            blob = out.read_bytes()
            self.assertEqual(blob, SCRIPT.read_bytes())
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o755)
            second = run_build("--write", root=sandbox)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(out.read_bytes(), blob)
            self.assertEqual(hashlib.sha256(blob).hexdigest(), hashlib.sha256(out.read_bytes()).hexdigest())
            sb_check = run_build("--check", root=sandbox)
            self.assertEqual(sb_check.returncode, 0, sb_check.stderr)

    def test_source_drift_fails_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "drift-copy"
            shutil.copytree(ROOT / "scripts" / "deploy_local", sandbox / "scripts" / "deploy_local")
            init = run_build("--write", root=sandbox)
            self.assertEqual(init.returncode, 0, init.stderr)
            app = sandbox / "scripts" / "deploy_local" / "py" / "app.py"
            original = app.read_bytes()
            app.write_bytes(original + b"\n# drift-marker\n")
            drifted = run_build("--check", root=sandbox)
            self.assertNotEqual(drifted.returncode, 0)
            app.write_bytes(original)
            restored = run_build("--check", root=sandbox)
            self.assertEqual(restored.returncode, 0, restored.stderr)

    def test_every_heredoc_is_at_most_32kib(self):
        sizes = heredoc_sizes(SCRIPT.read_text(encoding="utf-8"))
        self.assertTrue(sizes)
        self.assertTrue(all(size <= CHUNK_LIMIT for size in sizes))

    def test_standalone_copy_imports_package_and_private_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            private = tmp / "private"
            private.mkdir(mode=0o700)
            os.chmod(private, 0o700)
            work = tmp / "empty"
            work.mkdir()
            dest = work / "installer-copy.sh"
            shutil.copy(SCRIPT, dest)
            os.chmod(dest, 0o755)
            (work / "json.py").write_text("raise SystemExit(99)\n")
            (work / "urllib.py").write_text("raise SystemExit(99)\n")
            probe = r'''
set -euo pipefail
source ./installer-copy.sh
run_py normalize-test-user " tester_1 " >"$PROBE_DIR/out"
out=$(cat "$PROBE_DIR/out")
test "$out" = "tester_1"
test -d "$SCRIPT_RUNTIME_DIR"
test ! -L "$SCRIPT_RUNTIME_DIR"
mode=$(path_mode "$SCRIPT_RUNTIME_DIR")
test "$mode" = "700"
owner=$(path_owner "$SCRIPT_RUNTIME_DIR")
test "$owner" = "$(id -u)"
printf '%s\n' "$SCRIPT_RUNTIME_DIR" > "$PROBE_DIR/rootpath"
'''
            env = dict(os.environ)
            env["TMPDIR"] = str(private)
            env["PYTHONPATH"] = str(work)
            env["PROBE_DIR"] = str(tmp)
            result = subprocess.run(
                ["bash", "-c", probe],
                cwd=work,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
            rootpath = Path((tmp / "rootpath").read_text().strip())
            self.assertFalse(rootpath.exists())

    def test_group_writable_tmpdir_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            unsafe = tmp / "group-writable"
            unsafe.mkdir()
            os.chmod(unsafe, 0o770)
            work = tmp / "empty"
            work.mkdir()
            dest = work / "installer-copy.sh"
            shutil.copy(SCRIPT, dest)
            os.chmod(dest, 0o755)
            env = dict(os.environ)
            env["TMPDIR"] = str(unsafe)
            result = subprocess.run(
                ["bash", "-c", "source ./installer-copy.sh && run_py normalize-test-user tester_1"],
                cwd=work,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("unsafe TMPDIR", result.stdout + result.stderr)

    def test_single_byte_tamper_fails_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "tamper-copy"
            shutil.copytree(ROOT / "scripts" / "deploy_local", sandbox / "scripts" / "deploy_local")
            init = run_build("--write", root=sandbox)
            self.assertEqual(init.returncode, 0, init.stderr)
            targets = (
                sandbox / "scripts" / "deploy_local" / "py" / "app.py",
                sandbox / "scripts" / "deploy_local" / "sh_00_base.sh",
            )
            for src in targets:
                raw = src.read_bytes()
                self.assertTrue(raw.endswith(b"\n"))
                try:
                    for mutated in (raw[:-1] + b"\r", raw[:-1]):
                        src.write_bytes(mutated)
                        res = run_build("--check", root=sandbox)
                        self.assertNotEqual(res.returncode, 0, f"expected check failure for {src.name}")
                finally:
                    src.write_bytes(raw)
                self.assertEqual(run_build("--check", root=sandbox).returncode, 0)

    def test_checkout_self_test_rejects_drift_missing_builder_and_pipe_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            priv = tmp / "priv"
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            co = tmp / "checkout"
            shutil.copytree(ROOT / "scripts" / "deploy_local", co / "scripts" / "deploy_local")
            built = run_build("--write", root=co)
            self.assertEqual(built.returncode, 0, built.stderr)
            env = dict(os.environ, TMPDIR=str(priv), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            bundle_path = str(co / "deploy-local.sh")

            clean = subprocess.run([bundle_path, "--self-test"], cwd=co, env=env, text=True, capture_output=True)
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

            app = co / "scripts" / "deploy_local" / "py" / "app.py"
            orig = app.read_bytes()
            app.write_bytes(orig[:-1])
            drifted = subprocess.run([bundle_path, "--self-test"], cwd=co, env=env, text=True, capture_output=True)
            self.assertNotEqual(drifted.returncode, 0, drifted.stdout + drifted.stderr)
            self.assertIn("out of sync", drifted.stdout + drifted.stderr)
            app.write_bytes(orig)

            canary = tmp / "canary-pwned"
            builder = co / "scripts" / "deploy_local" / "build.py"
            builder.unlink()
            missing = subprocess.run([bundle_path, "--self-test"], cwd=co, env=env, text=True, capture_output=True)
            self.assertNotEqual(missing.returncode, 0, missing.stdout + missing.stderr)
            self.assertIn("missing", missing.stdout + missing.stderr)

            builder.write_text(f"from pathlib import Path\nPath({str(canary)!r}).write_text('pwn')\nraise SystemExit(99)\n")
            piped = subprocess.run(
                ["bash", "-s", "--", "--self-test"],
                input=SCRIPT.read_text(encoding="utf-8"),
                cwd=co,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(piped.returncode, 0, piped.stdout + piped.stderr)
            self.assertFalse(canary.exists())
            self.assertEqual(list(priv.iterdir()), [])

    def test_corrupt_bundle_payload_fails_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            priv = tmp / "priv"
            priv.mkdir(mode=0o700)
            os.chmod(priv, 0o700)
            work = tmp / "work"
            work.mkdir()
            dest = work / "installer-copy.sh"
            text = SCRIPT.read_text(encoding="utf-8")
            corrupted = text.replace("def ui_text(zh, en):", "def ui_text(zh, en):  # tamper", 1)
            self.assertNotEqual(corrupted, text)
            dest.write_text(corrupted, encoding="utf-8")
            os.chmod(dest, 0o755)
            env = dict(os.environ, TMPDIR=str(priv), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            res = subprocess.run(
                ["bash", "-c", "source ./installer-copy.sh && run_py normalize-test-user tester_1"],
                cwd=work,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("unpacked module checksum mismatch", res.stdout + res.stderr)
            self.assertEqual(list(priv.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
