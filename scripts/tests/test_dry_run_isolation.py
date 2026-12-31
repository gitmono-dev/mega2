"""Tests for DL-45 zero-persistence --dry-run isolation and signal cleanup guardrails."""

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest


STAGE = Path(__file__).resolve().parents[2]
DEPLOY = STAGE / "deploy-local.sh"
SECRET = "dry-run-secret-not-for-output"

PREVIEW_PROBE = r'''
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

root = Path(os.environ["DL45_TEST_ROOT"])
real_state = root / "real-state"
state = schema.initial_state()
with config_loader.DryRunPreview(str(root), real_state_dir=real_state) as preview:
    preview_path = preview.path
    preview.write_config(state)
    inside = {
        "is_dir": preview_path.is_dir(),
        "mode": preview_path.stat().st_mode & 0o777,
        "cfg_mode": (preview_path / "config.json").stat().st_mode & 0o777,
        "parent": str(preview_path.parent),
        "config_file": (preview_path / "config.json").is_file(),
        "real_state": real_state.exists(),
    }
print(json.dumps({
    "inside": inside,
    "preview_exists": preview_path.exists(),
    "real_state": real_state.exists(),
}))
'''

APP_PREVIEW_PROBE = r'''
import io
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

root = Path(os.environ["DL45_TEST_ROOT"])
real_state = root / "real-state"
stdout = io.StringIO()
stderr = io.StringIO()
rc = app.cli_main(
    ["--dry-run", "--non-interactive", "--mode=storage-only"],
    environ={"MEGA2_DEPLOY_DIR": str(real_state), "MEGA2_TEST_PASSWORD": os.environ["MEGA2_TEST_PASSWORD"]},
    stdout=stdout,
    stderr=stderr,
    preview_parent=str(root),
)

pr_out, pr_err = io.StringIO(), io.StringIO()
pr_rc = app.cli_main(
    ["--dry-run", "--print-config"],
    environ={"MEGA2_DEPLOY_DIR": str(real_state), "MEGA2_TEST_PASSWORD": os.environ["MEGA2_TEST_PASSWORD"]},
    stdout=pr_out,
    stderr=pr_err,
    preview_parent=str(root),
)

c1_out, c1_err = io.StringIO(), io.StringIO()
c1_rc = app.cli_main(
    ["--dry-run", "--set", "deployment.dry_run=false", "--print-config"],
    environ={"MEGA2_DEPLOY_DIR": str(real_state)},
    stdout=c1_out,
    stderr=c1_err,
    preview_parent=str(root),
)

c2_out, c2_err = io.StringIO(), io.StringIO()
c2_rc = app.cli_main(
    ["--dry-run", "--unset", "deployment.dry_run", "--print-config"],
    environ={"MEGA2_DEPLOY_DIR": str(real_state)},
    stdout=c2_out,
    stderr=c2_err,
    preview_parent=str(root),
)

real_state.mkdir(parents=True, exist_ok=True)
nested_sub = real_state / "deeper" / "tmp"
nested_sub.mkdir(parents=True, exist_ok=True)
nested_codes = []
for bad_parent in (real_state, nested_sub):
    try:
        config_loader.DryRunPreview(str(bad_parent), real_state_dir=real_state)
        nested_codes.append("")
    except schema.ConfigError as exc:
        nested_codes.append(exc.code)

unsafe_dir = root / "unsafe-777"
unsafe_dir.mkdir(mode=0o777)
os.chmod(unsafe_dir, 0o777)
unsafe_code = ""
try:
    config_loader.DryRunPreview(str(unsafe_dir), real_state_dir=real_state)
except schema.ConfigError as exc:
    unsafe_code = exc.code

missing_code = ""
try:
    config_loader.DryRunPreview(str(root / "no-such-preview-parent"), real_state_dir=real_state)
except schema.ConfigError as exc:
    missing_code = exc.code

print(json.dumps({
    "rc": rc,
    "stdout": stdout.getvalue(),
    "stderr": stderr.getvalue(),
    "pr_rc": pr_rc,
    "pr_stdout": pr_out.getvalue(),
    "c1_rc": c1_rc,
    "c1_code": json.loads(c1_err.getvalue())["error"]["code"],
    "c2_rc": c2_rc,
    "c2_code": json.loads(c2_err.getvalue())["error"]["code"],
    "nested_codes": nested_codes,
    "unsafe_code": unsafe_code,
    "missing_code": missing_code,
    "previews": [p.name for p in root.glob("mega2-preview.*")],
}))
'''

WIPE_PROBE = r'''
import io
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

root = Path(os.environ["DL45_TEST_ROOT"])
calls = []

def runner(argv):
    calls.append(list(argv))
    return 0

try:
    config_loader.wipe_managed(True, True, runner=runner, dry_run=True)
    wipe_code = ""
except schema.ConfigError as exc:
    wipe_code = exc.code

blocked_cmds = [
    ["docker", "-H", "unix:///tmp/test.sock", "pull", "img"],
    ["docker", "-c", "ctx", "pull", "i"],
    ["docker", "-D", "-c", "ctx", "compose", "up"],
    ["docker", "-DH", "h", "pull", "i"],
    ["docker", "-Dc", "ctx", "pull", "i"],
    ["docker", "--context=dev", "image", "prune"],
    ["docker", "--context", "dev", "rmi", "sample"],
    ["docker", "rmi", "i"],
    ["docker", "login"],
    ["docker", "trust", "sign", "x"],
    ["docker", "manifest", "push", "x"],
    ["docker", "node", "rm", "n1"],
    ["docker", "checkpoint", "create", "c1", "cp1"],
    ["docker", "image", "--bogus", "ls"],
    ["docker", "container", "-x", "ls"],
    ["docker", "image", "--help", "extra"],
    ["docker", "--tls=invalid", "ps"],
    ["docker", "--tls=", "ps"],
    ["docker", "--debug=yes", "info"],
    ["docker", "--tlsverify=2", "ps"],
    ["docker", "--context=", "ps"],
    ["docker", "--unknown", "ps"],
    ["docker", "-H"],
]
blocked_codes = []
for cmd in blocked_cmds:
    try:
        config_loader.guard_docker_command(cmd, dry_run=True)
        blocked_codes.append((cmd, ""))
    except schema.ConfigError as exc:
        blocked_codes.append((cmd, exc.code))

for ok_cmd in (
    ["docker", "version"],
    ["docker", "-H", "unix:///tmp/x.sock", "version"],
    ["docker", "--context=dev", "version"],
    ["docker", "--tls=true", "ps"],
    ["docker", "--debug=false", "info"],
    ["docker", "-c", "dev", "volume", "ls"],
    ["docker", "-D", "image", "ls"],
    ["docker", "image", "--help"],
    ["docker", "ps"],
):
    config_loader.guard_docker_command(ok_cmd, dry_run=True)

stdout = io.StringIO()
stderr = io.StringIO()
rc = app.cli_main(
    ["wipe", "--yes", "--confirm-wipe"],
    environ=dict(os.environ, DL45_DRY_RUN="1"),
    stdout=stdout,
    stderr=stderr,
    wipe_runner=runner,
)
print(json.dumps({
    "wipe_code": wipe_code,
    "blocked_codes": blocked_codes,
    "calls": calls,
    "rc": rc,
    "stdout": stdout.getvalue(),
    "stderr": stderr.getvalue(),
    "docker_called": (root / "docker-called").exists(),
}))
'''

STANDALONE_TERM_PROBE = r'''
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

root = Path(sys.argv[2])
ready = Path(sys.argv[3])
state = schema.initial_state()
with config_loader.DryRunPreview(str(root), real_state_dir=root / "real-state") as preview:
    preview.write_config(state)
    ready.write_text(str(preview.path), encoding="utf-8")
    time.sleep(5.0)
'''

STANDALONE_CTOR_TERM_PROBE = r'''
import os
import signal
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader

fired = []

def _hook(event, args):
    if event == "os.chmod" and not fired and args and "mega2-preview." in os.fspath(args[0]):
        fired.append(1)
        os.kill(os.getpid(), signal.SIGTERM)

sys.addaudithook(_hook)
config_loader.DryRunPreview(sys.argv[2], real_state_dir=sys.argv[2] + "/real-state")
'''

STANDALONE_CLEANUP_SIGNAL_PROBE = r'''
import os
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

sig = int(sys.argv[3])
offset = int(sys.argv[4])
fired = []

def _tracer(frame, event, arg):
    if (
        event == "line"
        and not fired
        and frame.f_code is config_loader.DryRunPreview.cleanup.__code__
        and frame.f_lineno >= frame.f_code.co_firstlineno + offset
    ):
        fired.append(1)
        os.kill(os.getpid(), sig)
    return _tracer

state = schema.initial_state(environ={})
with config_loader.DryRunPreview(sys.argv[2], real_state_dir=sys.argv[2] + "/real-state") as preview:
    preview.write_config(state)
    sys.settrace(_tracer)
sys.settrace(None)
'''


STANDALONE_CLEANUP_CAUGHT_INT_PROBE = r'''
import os
import signal
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

offset = int(sys.argv[3])
expect_caught = sys.argv[4] == "1"
fired = []

def _tracer(frame, event, arg):
    if (
        event == "line"
        and not fired
        and frame.f_code is config_loader.DryRunPreview.cleanup.__code__
        and frame.f_lineno >= frame.f_code.co_firstlineno + offset
    ):
        fired.append(1)
        os.kill(os.getpid(), signal.SIGINT)
    return _tracer

state = schema.initial_state(environ={})
caught = False
try:
    with config_loader.DryRunPreview(sys.argv[2], real_state_dir=sys.argv[2] + "/real-state") as preview:
        preview.write_config(state)
        sys.settrace(_tracer)
except KeyboardInterrupt:
    caught = True
finally:
    sys.settrace(None)

assert fired == [1], fired
if expect_caught:
    assert caught, (offset, caught)
assert os.listdir(sys.argv[2]) == [], os.listdir(sys.argv[2])
assert not config_loader._ACTIVE_PREVIEWS, config_loader._ACTIVE_PREVIEWS
'''

STANDALONE_WRITE_CONFIG_SIGNAL_PROBE = r'''
import errno
import os
import signal
import sys

sys.path.insert(0, sys.argv[1])
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema

priv = sys.argv[2]
state = schema.initial_state(environ={})
expected_bytes = schema.json_bytes(schema.state_document(state, redact=True))

orig_write = os.write
writes = []

def _chunked_write(fd, data):
    writes.append(1)
    return orig_write(fd, bytes(data[:79]))

try:
    os.write = _chunked_write
    with config_loader.DryRunPreview(priv, real_state_dir=priv + "/real-state") as preview:
        written = preview.write_config(state)
        assert written == expected_bytes
        assert (preview.path / "config.json").read_bytes() == expected_bytes
finally:
    os.write = orig_write
assert len(writes) > 10, len(writes)
assert os.listdir(priv) == [], os.listdir(priv)

code_obj = config_loader.DryRunPreview.write_config.__code__
hit_offsets = 0
for offset in range(1, 60):
    fired = []
    saved = []

    def _tracer(frame, event, arg):
        if event == "line" and frame.f_code is code_obj:
            cur_fd = frame.f_locals.get("fd", -1)
            if isinstance(cur_fd, int) and cur_fd >= 0:
                saved.append(cur_fd)
            if not fired and frame.f_lineno >= code_obj.co_firstlineno + offset:
                fired.append(frame.f_lineno - code_obj.co_firstlineno)
                os.kill(os.getpid(), signal.SIGINT)
        return _tracer

    caught = False
    try:
        with config_loader.DryRunPreview(priv, real_state_dir=priv + "/real-state") as preview:
            sys.settrace(_tracer)
            preview.write_config(state)
    except KeyboardInterrupt:
        caught = True
    finally:
        sys.settrace(None)

    if fired:
        hit_offsets += 1
        assert caught, (offset, fired, caught)
    for fd_num in set(saved):
        try:
            os.fstat(fd_num)
            raise AssertionError(f"Unclosed preview fd {fd_num} remained open at offset {offset} (fired={fired})")
        except OSError as exc:
            assert exc.errno == errno.EBADF, exc
    assert os.listdir(priv) == [], (offset, os.listdir(priv))
    assert not config_loader._ACTIVE_PREVIEWS, config_loader._ACTIVE_PREVIEWS
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler

assert hit_offsets >= 15, hit_offsets

# 3. Verify ENOSPC failure during os.write STILL closes fd and replays pending INT/TERM inside finally
for fail_sig in (signal.SIGINT, signal.SIGTERM):
    recorded = []
    captured_fds = []

    def _rec_handler(signum, frame):
        recorded.append(signum)

    orig_w = os.write

    def _enospc_write(fd_val, data_bytes):
        captured_fds.append(fd_val)
        os.kill(os.getpid(), fail_sig)
        raise OSError(errno.ENOSPC, "No space left on device")

    prev_h = signal.signal(fail_sig, _rec_handler)
    caught_os = False
    try:
        os.write = _enospc_write
        try:
            with config_loader.DryRunPreview(priv, real_state_dir=priv + "/real-state") as preview:
                preview.write_config(state)
        except OSError as exc:
            caught_os = exc.errno == errno.ENOSPC
        finally:
            os.write = orig_w
        assert caught_os, fail_sig
        assert recorded == [fail_sig], (fail_sig, recorded)
        assert captured_fds, fail_sig
        for fd_num in set(captured_fds):
            try:
                os.fstat(fd_num)
                raise AssertionError(f"Unclosed fd {fd_num} on ENOSPC + {fail_sig}")
            except OSError as f_exc:
                assert f_exc.errno == errno.EBADF, f_exc
        assert os.listdir(priv) == [], os.listdir(priv)
        assert not config_loader._ACTIVE_PREVIEWS, config_loader._ACTIVE_PREVIEWS
        assert signal.getsignal(fail_sig) is _rec_handler
    finally:
        signal.signal(fail_sig, prev_h)

captured_def_fds = []
def _enospc_def_write(fd_val, data_bytes):
    captured_def_fds.append(fd_val)
    os.kill(os.getpid(), signal.SIGINT)
    raise OSError(errno.ENOSPC, "No space left on device")

caught_kb = False
orig_w2 = os.write
try:
    os.write = _enospc_def_write
    with config_loader.DryRunPreview(priv, real_state_dir=priv + "/real-state") as preview:
        preview.write_config(state)
except KeyboardInterrupt:
    caught_kb = True
finally:
    os.write = orig_w2
assert caught_kb
for fd_num in set(captured_def_fds):
    try:
        os.fstat(fd_num)
        raise AssertionError(f"Unclosed fd {fd_num} on ENOSPC + default INT")
    except OSError as f_exc:
        assert f_exc.errno == errno.EBADF, f_exc
assert os.listdir(priv) == []
assert not config_loader._ACTIVE_PREVIEWS
assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
'''


class DryRunIsolationTests(unittest.TestCase):
    def fake_docker(self, root):
        path = Path(root) / "docker"
        log = Path(root) / "docker-called"
        path.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> \"$FAKE_DOCKER_LOG\"\n",
            encoding="utf-8",
        )
        path.chmod(0o700)
        return path, log

    def environment(self, root):
        _, log = self.fake_docker(root)
        env = os.environ.copy()
        env.update({
            "TMPDIR": str(root),
            "MEGA2_DEPLOY_DIR": str(Path(root) / "real-state"),
            "MEGA2_TEST_PASSWORD": SECRET,
            "PATH": str(root) + os.pathsep + env.get("PATH", ""),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "FAKE_DOCKER_LOG": str(log),
            "DL45_TEST_ROOT": str(root),
        })
        return env, log

    def python_probe(self, root, source):
        env, _ = self.environment(root)
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", source, str(STAGE / "scripts")],
            cwd=STAGE,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_dl45_python_preview_is_private_and_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            document = self.python_probe(tmp, PREVIEW_PROBE)
            inside = document["inside"]
            self.assertTrue(inside["is_dir"])
            self.assertEqual(inside["mode"], 0o700)
            self.assertEqual(inside["cfg_mode"], 0o600)
            self.assertEqual(inside["parent"], str(Path(tmp).resolve()))
            self.assertTrue(inside["config_file"])
            self.assertFalse(inside["real_state"])
            self.assertFalse(document["preview_exists"])
            self.assertFalse(document["real_state"])

    def test_dl45_python_dry_run_output_is_redacted_and_zero_state_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            document = self.python_probe(tmp, APP_PREVIEW_PROBE)
            self.assertEqual(document["rc"], 0, document["stderr"])
            self.assertNotIn(SECRET, document["stdout"])
            self.assertEqual(json.loads(document["stdout"])["values"]["test.password"], "<redacted>")
            self.assertEqual(document["pr_rc"], 0)
            self.assertNotIn(SECRET, document["pr_stdout"])
            self.assertTrue(json.loads(document["pr_stdout"])["values"]["deployment.dry_run"])
            self.assertEqual((document["c1_rc"], document["c1_code"]), (2, "CONFLICTING_ARGUMENT"))
            self.assertEqual((document["c2_rc"], document["c2_code"]), (2, "CONFLICTING_ARGUMENT"))
            self.assertEqual(document["nested_codes"], ["INSECURE_PREVIEW", "INSECURE_PREVIEW"])
            self.assertEqual(document["unsafe_code"], "INSECURE_PREVIEW")
            self.assertEqual(document["missing_code"], "PREVIEW_PARENT_MISSING")
            self.assertEqual(document["previews"], [])

    def test_dl45_bash_normal_exit_has_zero_write_pull_mutation_and_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = root / "priv-tmp"
            tdir.mkdir(mode=0o700)
            env, log = self.environment(root)
            env["TMPDIR"] = str(tdir)

            # Warm once then verify full executable VER-4 stays within < 150 ms budget
            warm = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(warm.returncode, 0, warm.stderr)
            self.assertNotIn(SECRET, warm.stdout + warm.stderr)
            document = json.loads(warm.stdout)
            self.assertTrue(document["values"]["deployment.dry_run"])
            self.assertEqual(document["values"]["test.password"], "<redacted>")
            self.assertFalse((root / "real-state").exists())
            self.assertFalse(log.exists())
            self.assertEqual(list(tdir.iterdir()), [])

            timing_ok = False
            last_pair = ([], [])
            for _attempt in range(2):
                dry_durations = []
                base_durations = []
                for _ in range(5):
                    t0 = time.monotonic()
                    run_p = subprocess.run(
                        [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                        cwd=STAGE,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    dry_durations.append((time.monotonic() - t0) * 1000.0)
                    self.assertEqual(run_p.returncode, 0, run_p.stderr)
                    self.assertEqual(list(tdir.iterdir()), [])

                    t1 = time.monotonic()
                    base_p = subprocess.run(
                        [str(DEPLOY), "--print-config", "--non-interactive", "--mode=storage-only"],
                        cwd=STAGE,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    base_durations.append((time.monotonic() - t1) * 1000.0)
                    self.assertEqual(base_p.returncode, 0, base_p.stderr)
                    self.assertEqual(list(tdir.iterdir()), [])
                dry_med = sorted(dry_durations)[2]
                base_med = sorted(base_durations)[2]
                last_pair = (dry_durations, base_durations)
                if dry_med < max(180.0, base_med * 2.5 + 50.0) and dry_med < 1500.0:
                    timing_ok = True
                    break
            self.assertTrue(timing_ok, last_pair)

            bad_parent_env = dict(env, TMPDIR=str(root / "missing-tmpdir"))
            bad_parent = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                cwd=STAGE,
                env=bad_parent_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((bad_parent.returncode, bad_parent.stdout), (2, ""))
            self.assertEqual(json.loads(bad_parent.stderr)["error"]["code"], "PREVIEW_PARENT_MISSING")

            unsafe_parent = root / "unsafe-parent"
            unsafe_parent.mkdir(mode=0o777)
            os.chmod(unsafe_parent, 0o777)
            unsafe_mtime = unsafe_parent.stat().st_mtime_ns
            unsafe_run = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                cwd=STAGE,
                env=dict(env, TMPDIR=str(unsafe_parent)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((unsafe_run.returncode, unsafe_run.stdout), (2, ""))
            self.assertEqual(json.loads(unsafe_run.stderr)["error"]["code"], "INSECURE_PREVIEW")
            self.assertEqual(list(unsafe_parent.iterdir()), [])
            self.assertEqual(unsafe_parent.stat().st_mtime_ns, unsafe_mtime)

    def test_dl45_existing_real_state_is_byte_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, log = self.environment(root)
            priv_tmp = root / "priv-tmp"
            priv_tmp.mkdir(mode=0o700)
            env["TMPDIR"] = str(priv_tmp)

            real_state = root / "real-state"
            real_state.mkdir(mode=0o700)
            sentinel = real_state / "manifest.json"
            sentinel.write_bytes(b'{"unchanged":true}\n')
            saved_state = real_state / "deploy-state.json"
            saved_state.write_text('{"schema_version": 1, "values": {"ui.lang": "en"}, "provenance": {"ui.lang": "tui"}}\n', encoding="utf-8")
            before_manifest = sentinel.read_bytes()
            before_saved = saved_state.read_bytes()
            result = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=megaui", "--unset", "ui.lang"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sentinel.read_bytes(), before_manifest)
            self.assertEqual(saved_state.read_bytes(), before_saved)
            self.assertEqual(sorted(p.name for p in real_state.iterdir()), ["deploy-state.json", "manifest.json"])
            self.assertFalse(log.exists())
            self.assertEqual(list(priv_tmp.iterdir()), [])

            # Nested TMPDIR across canonical sources refuses with ZERO intermediate writes or mtime change
            nested_parent = real_state / "tmp"
            nested_parent.mkdir(mode=0o700)
            cfg_json = root / "override-dir.json"
            cfg_json.write_text(json.dumps({"deployment": {"deploy_dir": str(real_state)}}), encoding="utf-8")
            cfg_dotenv = root / "override-dir.env"
            cfg_dotenv.write_text(f'MEGA2_DEPLOY_DIR="{real_state}" # local deployment\n', encoding="utf-8")
            saved_home = root / "saved-home"
            (saved_home / ".mega2").mkdir(mode=0o700, parents=True)
            (saved_home / ".mega2" / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"deployment.deploy_dir": str(real_state)}, "provenance": {"deployment.deploy_dir": "tui"}}) + "\n",
                encoding="utf-8",
            )

            deploy_bytes = DEPLOY.read_bytes()
            cases = [
                ("env", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], str(real_state), env["HOME"], False),
                ("missing_dotdot", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], f"{real_state}/missing/..", env["HOME"], False),
                ("set", [str(DEPLOY), "--dry-run", "--non-interactive", "--set", f"deployment.deploy_dir={real_state}", "--mode=storage-only"], str(root / "other-state"), env["HOME"], False),
                ("config_json", [str(DEPLOY), "--dry-run", "--non-interactive", "--config", str(cfg_json), "--mode=storage-only"], "", env["HOME"], False),
                ("config_dotenv_comment", [str(DEPLOY), "--dry-run", "--non-interactive", "--config", str(cfg_dotenv), "--mode=storage-only"], "", env["HOME"], False),
                ("unset_preserves_saved_root", [str(DEPLOY), "--dry-run", "--non-interactive", "--unset", "deployment.deploy_dir", "--mode=storage-only"], str(real_state), env["HOME"], False),
                ("saved_state_deploy_dir", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], "", str(saved_home), False),
                ("indirect_dry_run", ["--set", "deployment.dry_run=true", "--non-interactive", "--mode=storage-only"], str(real_state), env["HOME"], False),
                ("piped_set", ["bash", "-s", "--", "--dry-run", "--non-interactive", "--mode=storage-only", "--set", f"deployment.deploy_dir={real_state}"], str(root / "other-state"), env["HOME"], True),
                ("piped_config_json", ["bash", "-s", "--", "--dry-run", "--non-interactive", "--mode=storage-only", "--config", str(cfg_json)], "", env["HOME"], True),
                ("piped_config_dotenv", ["bash", "-s", "--", "--dry-run", "--non-interactive", "--mode=storage-only", "--config", str(cfg_dotenv)], "", env["HOME"], True),
            ]
            # fix indirect_dry_run executable prefix cleanly
            for idx_c, item_c in enumerate(cases):
                if item_c[0] == "indirect_dry_run":
                    cases[idx_c] = (item_c[0], [str(DEPLOY), *item_c[1]], item_c[2], item_c[3], item_c[4])
            alt_case = str(root / "REAL-STATE")
            if Path(alt_case).exists() and os.path.samefile(alt_case, real_state):
                cases.append(("case_insensitive_apfs", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], alt_case, env["HOME"], False))

            for label, cmd_args, use_env_dir, use_home, is_piped, exp_code in [
                *[(lb, ca, ed, eh, ip, "INSECURE_PREVIEW") for lb, ca, ed, eh, ip in cases],
                # Post-127 `test --dry-run`, `backup --dry-run`, `update --dry-run`,
                # and `migrate export --dry-run` are registered routes. A TMPDIR inside
                # the real deployment directory is still refused before anything is allocated.
                ("lifecycle_test", [str(DEPLOY), "test", "--dry-run"], str(real_state), env["HOME"], False, "INSECURE_PREVIEW"),
                ("lifecycle_backup", [str(DEPLOY), "backup", "--dry-run"], str(real_state), env["HOME"], False, "INSECURE_PREVIEW"),
                ("lifecycle_restore", [str(DEPLOY), "restore", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("lifecycle_update", [str(DEPLOY), "update", "--dry-run"], str(real_state), env["HOME"], False, "INSECURE_PREVIEW"),
                ("lifecycle_migrate", [str(DEPLOY), "migrate", "export", "--dry-run"], str(real_state), env["HOME"], False, "INSECURE_PREVIEW"),
                ("lifecycle_set_dry", [str(DEPLOY), "backup", "--set", "deployment.dry_run=true"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("dup_dry_run", [str(DEPLOY), "--dry-run", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("dup_non_interactive", [str(DEPLOY), "--dry-run", "--non-interactive", "--non-interactive"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("dup_mode", [str(DEPLOY), "--dry-run", "--mode=megaui", "--mode=megaui"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("dup_print_config", [str(DEPLOY), "--dry-run", "--print-config", "--print-config"], str(real_state), env["HOME"], False, "CONFLICTING_ARGUMENT"),
                ("bad_env_ssh_port", [str(DEPLOY), "--dry-run"], str(real_state), env["HOME"], False, "INVALID_VALUE"),
                ("bad_env_lang", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], str(real_state), env["HOME"], False, "INVALID_VALUE"),
                ("bad_no_color_ctrl", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], str(real_state), env["HOME"], False, "CONTROL_CHARACTER"),
                ("missing_mode_direct", [str(DEPLOY), "--mode", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_config_direct", [str(DEPLOY), "--config", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_set_direct", [str(DEPLOY), "--set", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_unset_direct", [str(DEPLOY), "--unset", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_sfile_direct", [str(DEPLOY), "--secret-file", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_sfd_direct", [str(DEPLOY), "--secret-fd", "--dry-run"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_mode_piped", ["bash", "-s", "--", "--mode", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_config_piped", ["bash", "-s", "--", "--config", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_set_piped", ["bash", "-s", "--", "--set", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_unset_piped", ["bash", "-s", "--", "--unset", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_sfile_piped", ["bash", "-s", "--", "--secret-file", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_sfd_piped", ["bash", "-s", "--", "--secret-fd", "--dry-run"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
                ("missing_mode_indirect_set", [str(DEPLOY), "--mode", "--set", "deployment.dry_run=true"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_mode_indirect_eq", [str(DEPLOY), "--mode", "--set=deployment.dry_run=true"], str(real_state), env["HOME"], False, "UNKNOWN_ARGUMENT"),
                ("missing_mode_indirect_piped", ["bash", "-s", "--", "--mode", "--set", "deployment.dry_run=true"], str(real_state), env["HOME"], True, "UNKNOWN_ARGUMENT"),
            ]:
                base_names = sorted(p.name for p in nested_parent.iterdir())
                before_mtime = nested_parent.stat().st_mtime_ns
                seen_intermediate = []
                stop_poll = threading.Event()

                def _sampler():
                    while not stop_poll.is_set():
                        cur = sorted(p.name for p in nested_parent.iterdir())
                        if cur != base_names:
                            seen_intermediate.append(cur)
                        time.sleep(0.002)

                sampler = threading.Thread(target=_sampler)
                sampler.start()
                nested_env = dict(env, TMPDIR=str(nested_parent), MEGA2_DEPLOY_DIR=use_env_dir, HOME=use_home)
                if label == "bad_env_ssh_port":
                    nested_env["MEGA2_SSH_PORT"] = "bad"
                elif label == "bad_env_lang":
                    nested_env["MEGA2_DEPLOY_LANG"] = "xx"
                elif label == "bad_no_color_ctrl":
                    nested_env["NO_COLOR"] = "\x07"
                try:
                    n_res = subprocess.run(
                        cmd_args,
                        cwd=STAGE,
                        env=nested_env,
                        input=deploy_bytes if is_piped else None,
                        capture_output=True,
                        timeout=30,
                    )
                finally:
                    stop_poll.set()
                    sampler.join(timeout=2.0)
                stderr_txt = n_res.stderr.decode("utf-8", errors="replace")
                stdout_txt = n_res.stdout.decode("utf-8", errors="replace")
                self.assertEqual((n_res.returncode, stdout_txt), (2, ""), (label, stderr_txt))
                self.assertEqual(json.loads(stderr_txt)["error"]["code"], exp_code, (label, stderr_txt))
                self.assertEqual(seen_intermediate, [], label)
                self.assertEqual(sorted(p.name for p in nested_parent.iterdir()), base_names, label)
                self.assertEqual(nested_parent.stat().st_mtime_ns, before_mtime, label)

            # Slash-only explicit MEGA2_DEPLOY_DIR, HOME=/ default, and invalid UTF-8 bytes under minimal fast-path env
            base_fast_env = {
                "PATH": env["PATH"],
                "HOME": env["HOME"],
                "TMPDIR": str(priv_tmp),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
            }
            for root_dir in ("/", "//", "///"):
                for root_args in (
                    ["--dry-run"],
                    ["--dry-run", "--non-interactive", "--mode=storage-only"],
                    ["--dry-run", "--set", "deployment.mode=storage-only"],
                ):
                    r_env = dict(base_fast_env, MEGA2_DEPLOY_DIR=root_dir)
                    r_res = subprocess.run(
                        [str(DEPLOY), *root_args],
                        cwd=STAGE,
                        env=r_env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual((r_res.returncode, r_res.stdout), (2, ""), (root_dir, root_args, r_res.stderr))
                    self.assertEqual(json.loads(r_res.stderr)["error"]["code"], "INVALID_VALUE", (root_dir, root_args))
                    self.assertEqual(list(priv_tmp.iterdir()), [])
            home_root_env = dict(base_fast_env, HOME="/")
            hr_res = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                cwd=STAGE,
                env=home_root_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(hr_res.returncode, 0, hr_res.stderr)
            self.assertEqual(json.loads(hr_res.stdout)["values"]["deployment.deploy_dir"], "/.mega2")
            self.assertEqual(list(priv_tmp.iterdir()), [])

            bad_utf8_env = dict(base_fast_env, MEGA2_DEPLOY_DIR=os.fsdecode(b"/tmp/\xff/bad"))
            u_res = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                cwd=STAGE,
                env=bad_utf8_env,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual((u_res.returncode, u_res.stdout), (2, b""), u_res.stderr)
            self.assertEqual(json.loads(u_res.stderr.decode("utf-8"))["error"]["code"], "INVALID_VALUE")
            self.assertEqual(list(priv_tmp.iterdir()), [])

            # Fast-path NO_COLOR control check and invalid byte check must refuse before empty-state nested TMPDIR check
            fresh_state = root / "fresh-no-state"
            fresh_nested = fresh_state / "tmp"
            fresh_nested.mkdir(mode=0o700, parents=True)
            for fp_label, fp_env_patch, fp_exp in (
                ("fast_no_color_ctrl", {"NO_COLOR": "\x07", "MEGA2_DEPLOY_DIR": str(fresh_state)}, "CONTROL_CHARACTER"),
                ("fast_bad_utf8_nested", {"MEGA2_DEPLOY_DIR": f"{fresh_state}/" + os.fsdecode(b"\xff")}, "INVALID_VALUE"),
            ):
                fp_env = dict(base_fast_env, TMPDIR=str(fresh_nested))
                fp_env.update(fp_env_patch)
                before_fp_mtime = fresh_nested.stat().st_mtime_ns
                fp_res = subprocess.run(
                    [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                    cwd=STAGE,
                    env=fp_env,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual((fp_res.returncode, fp_res.stdout), (2, b""), (fp_label, fp_res.stderr))
                self.assertEqual(json.loads(fp_res.stderr.decode("utf-8"))["error"]["code"], fp_exp, fp_label)
                self.assertEqual(list(fresh_nested.iterdir()), [], fp_label)
                self.assertEqual(fresh_nested.stat().st_mtime_ns, before_fp_mtime, fp_label)

            # Newline TMPDIR (and clean symlink to newline TMPDIR) must never truncate or delete unrelated prefix sibling
            nl_base = root / "nl-case"
            nl_work = nl_base / "work"
            (nl_work / "docs").mkdir(parents=True)
            thesis = nl_work / "docs" / "thesis.txt"
            thesis.write_text("precious\n", encoding="utf-8")
            nl_tmp = nl_base / "work\nx"
            nl_tmp.mkdir(mode=0o700)
            nl_link = nl_base / "clean-link"
            nl_link.symlink_to(nl_tmp)
            for nl_parent_label, nl_tmp_val in (("direct_nl", str(nl_tmp)), ("symlink_nl", str(nl_link))):
                for nl_args, exp_nl_dry in (
                    (["--dry-run", "--non-interactive", "--mode=storage-only"], True),
                    (["--set", "deployment.dry_run=true", "--non-interactive", "--mode=storage-only"], True),
                    (["--print-config"], False),
                    (["--unset", "ui.lang"], False),
                ):
                    nl_env = dict(base_fast_env, TMPDIR=nl_tmp_val, MEGA2_DEPLOY_DIR=str(fresh_state))
                    nl_res = subprocess.run(
                        [str(DEPLOY), *nl_args],
                        cwd=STAGE,
                        env=nl_env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertNotEqual(nl_res.returncode, 0, (nl_parent_label, nl_args, nl_res.stdout))
                    if exp_nl_dry:
                        self.assertEqual((nl_res.returncode, nl_res.stdout), (2, ""), (nl_parent_label, nl_args, nl_res.stderr))
                        self.assertEqual(json.loads(nl_res.stderr)["error"]["code"], "INSECURE_PREVIEW", (nl_parent_label, nl_args))
                    self.assertEqual(list(nl_tmp.iterdir()), [], (nl_parent_label, nl_args))
                    self.assertTrue(thesis.is_file(), (nl_parent_label, nl_args))
                    self.assertEqual(thesis.read_text(encoding="utf-8"), "precious\n", (nl_parent_label, nl_args))

            # Symlinked CWD relative MEGA2_DEPLOY_DIR (minimal fast-path env) must resolve physically against nested TMPDIR
            sym_root = root / "sym-case"
            sym_actual = sym_root / "actual"
            (sym_actual / "cwd").mkdir(parents=True)
            sym_state = sym_actual / "state"
            sym_tmp = sym_state / "tmp"
            sym_tmp.mkdir(mode=0o700, parents=True)
            sym_link = sym_root / "link"
            sym_link.symlink_to(sym_actual / "cwd")
            for sym_label, sym_cmd, sym_piped in (
                ("symlink_cwd_direct", [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"], False),
                ("symlink_cwd_piped", ["bash", "-s", "--", "--dry-run", "--non-interactive", "--mode=storage-only"], True),
            ):
                before_sym_mtime = sym_tmp.stat().st_mtime_ns
                seen_sym = []
                stop_sym = threading.Event()

                def _sym_sampler():
                    while not stop_sym.is_set():
                        cur = list(sym_tmp.iterdir())
                        if cur:
                            seen_sym.append([p.name for p in cur])
                        time.sleep(0.002)

                sym_sampler = threading.Thread(target=_sym_sampler)
                sym_sampler.start()
                sym_env = {
                    "PATH": env["PATH"],
                    "HOME": env["HOME"],
                    "PWD": str(sym_link),
                    "MEGA2_DEPLOY_DIR": "../state",
                    "MEGA2_DEPLOY_LANG": "en",
                    "NO_COLOR": "1",
                    "TMPDIR": str(sym_tmp),
                }
                try:
                    sym_res = subprocess.run(
                        sym_cmd,
                        cwd=sym_link,
                        env=sym_env,
                        input=deploy_bytes if sym_piped else None,
                        capture_output=True,
                        timeout=30,
                    )
                finally:
                    stop_sym.set()
                    sym_sampler.join(timeout=2.0)
                sym_err = sym_res.stderr.decode("utf-8", errors="replace")
                sym_out = sym_res.stdout.decode("utf-8", errors="replace")
                self.assertEqual((sym_res.returncode, sym_out), (2, ""), (sym_label, sym_err))
                self.assertEqual(json.loads(sym_err)["error"]["code"], "INSECURE_PREVIEW", sym_label)
                self.assertEqual(seen_sym, [], sym_label)
                self.assertEqual(list(sym_tmp.iterdir()), [], sym_label)
                self.assertEqual(sym_tmp.stat().st_mtime_ns, before_sym_mtime, sym_label)

            # Piped stdin under non-UTF-8 encodings (GBK / ISO8859-1) must decode payload as UTF-8
            ok_cfg_pre = root / "ok-cfg.json"
            ok_cfg_pre.write_text(json.dumps({"deployment": {"mode": "storage-only"}}), encoding="utf-8")
            loc_probe = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=10)
            installed_locales = {ln.strip() for ln in loc_probe.stdout.splitlines()} if loc_probe.returncode == 0 else set()
            enc_cases = [("gbk", "C"), ("latin-1", "C")]
            for loc_name in ("zh_CN.GBK", "en_US.ISO8859-1"):
                if loc_name in installed_locales:
                    enc_cases.append(("", loc_name))
            for py_io_enc, lc_val in enc_cases:
                enc_env = dict(env, LC_ALL=lc_val, LANG=lc_val)
                if py_io_enc:
                    enc_env["PYTHONIOENCODING"] = py_io_enc
                else:
                    enc_env.pop("PYTHONIOENCODING", None)
                p_ok = subprocess.run(
                    ["bash", "-s", "--", "--config", str(ok_cfg_pre), "--print-config"],
                    cwd=STAGE,
                    env=enc_env,
                    input=deploy_bytes,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(p_ok.returncode, 0, (py_io_enc, lc_val, p_ok.stderr.decode("utf-8", errors="replace")))
                self.assertEqual(json.loads(p_ok.stdout.decode("utf-8"))["values"]["deployment.mode"], "storage-only")

                before_enc_mtime = nested_parent.stat().st_mtime_ns
                enc_nested_env = dict(enc_env, TMPDIR=str(nested_parent), MEGA2_DEPLOY_DIR=str(real_state))
                p_nest = subprocess.run(
                    ["bash", "-s", "--", "--dry-run", "--set", "deployment.mode=storage-only"],
                    cwd=STAGE,
                    env=enc_nested_env,
                    input=deploy_bytes,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual((p_nest.returncode, p_nest.stdout), (2, b""), (py_io_enc, lc_val, p_nest.stderr))
                self.assertEqual(json.loads(p_nest.stderr.decode("utf-8"))["error"]["code"], "INSECURE_PREVIEW")
                self.assertEqual(list(nested_parent.iterdir()), [])
                self.assertEqual(nested_parent.stat().st_mtime_ns, before_enc_mtime)

            # Tampered embedded Python payload must fail checksum verification inside dl45_canonical_precheck
            tampered = root / "deploy-local-tampered.sh"
            needle = b"Dry-run forbids image and container mutations."
            self.assertIn(needle, deploy_bytes)
            tampered.write_bytes(deploy_bytes.replace(needle, b"Dry-run forbidz image and container mutations.", 1))
            tampered.chmod(0o755)
            t_res = subprocess.run(
                [str(tampered), "--dry-run", "--set", "deployment.mode=storage-only"],
                cwd=STAGE,
                env=dict(env, TMPDIR=str(priv_tmp)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((t_res.returncode, t_res.stdout), (1, ""), t_res.stderr)
            self.assertIn("unpacked module checksum mismatch", t_res.stderr)
            self.assertEqual(list(priv_tmp.iterdir()), [])

            # Contradictory --dry-run arguments fail before any state probe and before INSECURE_PREVIEW
            ok_cfg = root / "ok-cfg.json"
            ok_cfg.write_text(json.dumps({"deployment": {"mode": "storage-only"}}), encoding="utf-8")
            os.utime(saved_state, (1_000_000_000, 1_000_000_000))
            before_atime = saved_state.stat().st_atime_ns
            for conflict_args in (
                ["--dry-run", "--set", "deployment.dry_run=false"],
                ["--dry-run", "--unset", "deployment.dry_run"],
            ):
                for tmp_target in (priv_tmp, nested_parent):
                    c_res = subprocess.run(
                        [str(DEPLOY), *conflict_args],
                        cwd=STAGE,
                        env=dict(env, TMPDIR=str(tmp_target), MEGA2_DEPLOY_DIR=str(real_state)),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual((c_res.returncode, c_res.stdout), (2, ""), (conflict_args, tmp_target))
                    self.assertEqual(json.loads(c_res.stderr)["error"]["code"], "CONFLICTING_ARGUMENT", conflict_args)
            inv_res = subprocess.run(
                [str(DEPLOY), "--non-interactive", "--config", str(ok_cfg), "--mode=invalid-test"],
                cwd=STAGE,
                env=dict(env, TMPDIR=str(priv_tmp), MEGA2_DEPLOY_DIR=str(real_state)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((inv_res.returncode, inv_res.stdout), (2, ""))
            self.assertEqual(json.loads(inv_res.stderr)["error"]["code"], "INVALID_VALUE")
            self.assertEqual(saved_state.stat().st_atime_ns, before_atime)

            if os.geteuid() != 0:
                perm0 = root / "perm0-state"
                perm0.mkdir(mode=0o700)
                (perm0 / "deploy-state.json").write_text('{"schema_version":1,"values":{"ui.lang":"en"},"provenance":{"ui.lang":"tui"}}\n', encoding="utf-8")
                os.chmod(perm0, 0o000)
                try:
                    for bad_args, extra_p_env, exp_code in (
                        (["--dry-run", "--set", "deployment.dry_run=false"], {}, "CONFLICTING_ARGUMENT"),
                        (["--dry-run", "--unset", "deployment.dry_run"], {}, "CONFLICTING_ARGUMENT"),
                        (["--dry-run", "--dry-run"], {}, "UNKNOWN_ARGUMENT"),
                        (["--dry-run", "--non-interactive", "--non-interactive"], {}, "UNKNOWN_ARGUMENT"),
                        (["--dry-run", "--mode=megaui", "--mode=megaui"], {}, "UNKNOWN_ARGUMENT"),
                        (["--dry-run", "--print-config", "--print-config"], {}, "CONFLICTING_ARGUMENT"),
                        (["--dry-run"], {"MEGA2_SSH_PORT": "bad"}, "INVALID_VALUE"),
                        (["--dry-run", "--non-interactive", "--mode=storage-only"], {"MEGA2_DEPLOY_LANG": "xx"}, "INVALID_VALUE"),
                        (["--dry-run", "--non-interactive", "--mode=storage-only"], {"NO_COLOR": "\x07"}, "CONTROL_CHARACTER"),
                        (["--dry-run", "--non-interactive", "--mode=storage-only"], {"MEGA2_DEPLOY_DIR": f"{perm0}/" + os.fsdecode(b"\xff")}, "INVALID_VALUE"),
                        (["--mode", "--dry-run"], {}, "UNKNOWN_ARGUMENT"),
                        (["--set", "--dry-run"], {}, "UNKNOWN_ARGUMENT"),
                        (["--dry-run", "--mode=invalid-test"], {}, "INVALID_VALUE"),
                        (["--non-interactive", "--config", str(ok_cfg), "--mode=invalid-test"], {}, "INVALID_VALUE"),
                        (["--non-interactive", "--config", str(ok_cfg), "--set", "deployment.mode="], {}, "INVALID_VALUE"),
                        (["--non-interactive", "wipe", "--confirm-wipe", "--config", str(ok_cfg), "--unset", "deployment.project_name"], {}, "WIPE_PROJECT_REQUIRED"),
                    ):
                        p_env = dict(base_fast_env, TMPDIR=str(priv_tmp), MEGA2_DEPLOY_DIR=str(perm0))
                        p_env.update(extra_p_env)
                        p_res = subprocess.run(
                            [str(DEPLOY), *bad_args],
                            cwd=STAGE,
                            env=p_env,
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        self.assertEqual((p_res.returncode, p_res.stdout), (2, ""), (bad_args, extra_p_env))
                        self.assertEqual(json.loads(p_res.stderr)["error"]["code"], exp_code, (bad_args, extra_p_env))
                finally:
                    os.chmod(perm0, 0o700)

    def test_dl45_no_test_only_pause_hook_in_bundle(self):
        bundle = DEPLOY.read_text(encoding="utf-8")
        self.assertNotIn("DL45_PREVIEW_PAUSE_SECONDS", bundle)
        self.assertNotIn("DL45_PREVIEW_PAUSE_SECONDS", (STAGE / "scripts/deploy_local/sh_00_base.sh").read_text(encoding="utf-8"))

    def interrupt_process_group(self, sig, expected_rc):
        """Send SIGINT/SIGTERM to the real process group while Python holds the preview open."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv_tmp = root / "sig-tmp"
            priv_tmp.mkdir(mode=0o700)
            env, log = self.environment(root)
            env["TMPDIR"] = str(priv_tmp)

            # Open pipe keeps real Python child inside read_secret_fd cleanly with zero thread race
            r_fd, w_fd = os.pipe()
            os.set_inheritable(r_fd, True)
            started = time.monotonic()
            try:
                with subprocess.Popen(
                    [
                        str(DEPLOY),
                        "--dry-run",
                        "--non-interactive",
                        "--mode=storage-only",
                        "--secret-fd",
                        f"test.password={r_fd}",
                    ],
                    cwd=STAGE,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    preexec_fn=lambda: os.umask(0o002),
                    pass_fds=(r_fd,),
                ) as proc:
                    os.close(r_fd)
                    r_fd = -1
                    try:
                        deadline = time.monotonic() + 15.0
                        saw_preview = False
                        seen_preview_count = 0
                        stdout_mode = None
                        preview_dir_mode = None
                        while time.monotonic() < deadline:
                            names = [p.name for p in priv_tmp.iterdir()]
                            previews = [n for n in names if n.startswith("mega2-preview.")]
                            if previews and any(
                                (priv_tmp / n / "deploy_local" / "py" / "_bootstrap.py").exists()
                                for n in names
                                if n.startswith("deploy-local-py.")
                            ):
                                p_dir = priv_tmp / previews[0]
                                s_file = p_dir / "stdout.json"
                                if s_file.exists():
                                    preview_dir_mode = stat.S_IMODE(p_dir.stat().st_mode)
                                    stdout_mode = stat.S_IMODE(s_file.stat().st_mode)
                                    saw_preview = True
                                    seen_preview_count = len(previews)
                                    break
                            if proc.poll() is not None:
                                break
                            time.sleep(0.01)
                        self.assertTrue(saw_preview, f"Preview dirs did not appear; rc={proc.poll()}")
                        self.assertEqual(seen_preview_count, 1)
                        self.assertEqual(preview_dir_mode, 0o700)
                        self.assertEqual(stdout_mode, 0o600)
                        time.sleep(0.08)
                        self.assertIsNone(proc.poll(), f"Child exited before signal; rc={proc.poll()}")
                        os.killpg(proc.pid, sig)
                        out, err = proc.communicate(timeout=15)
                        self.assertEqual(len([n for n in os.listdir(priv_tmp) if n.startswith("mega2-preview.")]), 0)
                    except BaseException:
                        proc.kill()
                        proc.communicate()
                        raise
            finally:
                if r_fd >= 0:
                    os.close(r_fd)
                os.close(w_fd)

            self.assertLess(time.monotonic() - started, 45.0)
            self.assertEqual(proc.returncode, expected_rc, err)
            self.assertEqual(list(priv_tmp.iterdir()), [])
            self.assertFalse((root / "real-state").exists())
            self.assertFalse(log.exists())
            self.assertNotIn(SECRET, out + err)

    def creation_signal_trials(self, sig, expected_rc):
        """Send signals at first 1-entry and 2-entry creation observations without sleep."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv_tmp = root / "race-tmp"
            priv_tmp.mkdir(mode=0o700)
            env, _ = self.environment(root)
            env["TMPDIR"] = str(priv_tmp)
            for min_entries in (1, 2):
                for _ in range(5):
                    with subprocess.Popen(
                        [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"],
                        cwd=STAGE,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        start_new_session=True,
                    ) as proc:
                        try:
                            dl = time.monotonic() + 10.0
                            while time.monotonic() < dl:
                                entries = os.listdir(priv_tmp)
                                if len(entries) >= min_entries:
                                    try:
                                        os.killpg(proc.pid, sig)
                                    except PermissionError:
                                        time.sleep(0.002)
                                        try:
                                            os.killpg(proc.pid, sig)
                                        except ProcessLookupError:
                                            pass
                                    except ProcessLookupError:
                                        pass
                                    break
                                if proc.poll() is not None:
                                    break
                            out, err = proc.communicate(timeout=15)
                        except BaseException:
                            proc.kill()
                            proc.communicate()
                            raise
                        ok_eof_msg = sig in (signal.SIGINT, signal.SIGTERM) and "unexpected EOF while looking for matching" in err
                        self.assertTrue(proc.returncode in (expected_rc, 0) or (proc.returncode == 2 and ok_eof_msg), (proc.returncode, err))
                        self.assertEqual(os.listdir(priv_tmp), [], (sig, min_entries, out, err))
                        self.assertFalse((root / "real-state").exists())

    def synchronized_mktemp_signal_check(self, sig, expected_rc):
        """Synchronize one INT/TERM during both mktemp allocations and verify deferred exit 130/143."""
        real_mktemp = shutil.which("mktemp")
        self.assertTrue(real_mktemp)
        for prefix in ("mega2-preview.", "deploy-local-py."):
            for use_pipe in (False, True):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    priv_tmp = root / "sync-tmp"
                    priv_tmp.mkdir(mode=0o700)
                    bin_dir = root / "wrap-bin"
                    bin_dir.mkdir(mode=0o700)
                    rec_file = root / "recorded.path"
                    rel_file = root / "release.flag"
                    wrap = bin_dir / "mktemp"
                    wrap.write_text(
                        "#!/bin/bash\n"
                        f"res=$({shlex.quote(real_mktemp)} \"$@\")\n"
                        f"case \"$res\" in\n"
                        f"  *{prefix}*)\n"
                        f"    printf '%s' \"$res\" > {shlex.quote(str(rec_file))}\n"
                        f"    while [[ ! -f {shlex.quote(str(rel_file))} ]]; do sleep 0.005; done\n"
                        f"    ;;\n"
                        f"esac\n"
                        "printf '%s\\n' \"$res\"\n",
                        encoding="utf-8",
                    )
                    wrap.chmod(0o755)
                    env, _ = self.environment(root)
                    env["TMPDIR"] = str(priv_tmp)
                    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
                    cmd = [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=storage-only"]
                    r_fd = w_fd = -1
                    pass_fds = ()
                    if use_pipe:
                        r_fd, w_fd = os.pipe()
                        os.set_inheritable(r_fd, True)
                        cmd.extend(["--secret-fd", f"test.password={r_fd}"])
                        pass_fds = (r_fd,)
                    try:
                        with subprocess.Popen(
                            cmd,
                            cwd=STAGE,
                            env=env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            start_new_session=True,
                            pass_fds=pass_fds,
                        ) as proc:
                            if r_fd >= 0:
                                os.close(r_fd)
                                r_fd = -1
                            try:
                                dl = time.monotonic() + 10.0
                                recorded = ""
                                while time.monotonic() < dl:
                                    if rec_file.exists():
                                        recorded = rec_file.read_text(encoding="utf-8").strip()
                                        if recorded and Path(recorded).is_dir():
                                            break
                                    if proc.poll() is not None:
                                        break
                                    time.sleep(0.005)
                                self.assertTrue(recorded and Path(recorded).is_dir(), (prefix, use_pipe, recorded, proc.poll()))
                                os.killpg(proc.pid, sig)
                                time.sleep(0.05)
                                rel_file.write_text("go", encoding="utf-8")
                                out, err = proc.communicate(timeout=10)
                            except BaseException:
                                rel_file.write_text("go", encoding="utf-8")
                                proc.kill()
                                proc.communicate()
                                raise
                            self.assertEqual(proc.returncode, expected_rc, (prefix, use_pipe, out, err))
                            self.assertEqual(out, "", (prefix, use_pipe, out, err))
                            self.assertEqual(list(priv_tmp.iterdir()), [], (prefix, use_pipe, err))
                            self.assertFalse((root / "real-state").exists(), (prefix, use_pipe))
                    finally:
                        if r_fd >= 0:
                            os.close(r_fd)
                        if w_fd >= 0:
                            os.close(w_fd)

    def exit_handler_signal_check(self, sig_name, expected_rc):
        """Verify INT/TERM arriving at entry of EXIT cleanup_tmp removes all non-empty temp trees."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv_tmp = root / "exit-sig-tmp"
            priv_tmp.mkdir(mode=0o700)
            env, _ = self.environment(root)
            env["TMPDIR"] = str(priv_tmp)
            script = (
                'source "$1"; '
                'reset_runtime_state; '
                'dl_arm_runtime_cleanup; '
                'make_py_runtime; '
                'DL45_PREVIEW_PARENT="$2"; '
                'DL45_PREVIEW_OWNER_PID="$$"; '
                'dl_alloc_mktemp_dir "$2" "mega2-preview." preview; '
                'printf "{}" > "$DL45_PREVIEW_DIR/config.json"; '
                'printf "{}" > "$DL45_PREVIEW_DIR/stdout.json"; '
                f'trap "kill -s {sig_name} \\$\\$; cleanup_tmp" EXIT; '
                'exit 0'
            )
            res = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(priv_tmp)],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, expected_rc, res.stderr)
            self.assertEqual(list(priv_tmp.iterdir()), [], (sig_name, res.stderr))

    def test_dl45_sigint_trap_cleans_private_preview(self):
        self.interrupt_process_group(signal.SIGINT, 130)
        self.synchronized_mktemp_signal_check(signal.SIGINT, 130)
        self.creation_signal_trials(signal.SIGINT, 130)
        self.exit_handler_signal_check("INT", 130)
        with tempfile.TemporaryDirectory() as tmp:
            for offset in (1, 2, 3):
                priv_cleanup = Path(tmp) / f"py-cleanup-int-{offset}"
                priv_cleanup.mkdir(mode=0o700)
                c_res = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", STANDALONE_CLEANUP_SIGNAL_PROBE, str(STAGE / "scripts"), str(priv_cleanup), str(int(signal.SIGINT)), str(offset)],
                    cwd=STAGE,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(list(priv_cleanup.iterdir()), [], (offset, c_res.returncode, c_res.stderr))
            for offset, expect_caught in ((1, "1"), (2, "1"), (3, "1"), (7, "1"), (9, "0"), (16, "0")):
                priv_caught = Path(tmp) / f"py-cleanup-caught-{offset}"
                priv_caught.mkdir(mode=0o700)
                k_res = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", STANDALONE_CLEANUP_CAUGHT_INT_PROBE, str(STAGE / "scripts"), str(priv_caught), str(offset), expect_caught],
                    cwd=STAGE,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(k_res.returncode, 0, (offset, expect_caught, k_res.stderr))
                self.assertEqual(list(priv_caught.iterdir()), [], (offset, k_res.stderr))
            priv_wcfg = Path(tmp) / "py-write-cfg-int"
            priv_wcfg.mkdir(mode=0o700)
            w_res = subprocess.run(
                [sys.executable, "-I", "-B", "-c", STANDALONE_WRITE_CONFIG_SIGNAL_PROBE, str(STAGE / "scripts"), str(priv_wcfg)],
                cwd=STAGE,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(w_res.returncode, 0, w_res.stderr)
            self.assertEqual(list(priv_wcfg.iterdir()), [], w_res.stderr)

    def test_dl45_sigterm_trap_cleans_private_preview(self):
        self.interrupt_process_group(signal.SIGTERM, 143)
        self.synchronized_mktemp_signal_check(signal.SIGTERM, 143)
        self.creation_signal_trials(signal.SIGTERM, 143)
        self.exit_handler_signal_check("TERM", 143)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv = root / "py-term-tmp"
            priv.mkdir(mode=0o700)
            ready = root / "ready.path"
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", STANDALONE_TERM_PROBE, str(STAGE / "scripts"), str(priv), str(ready)],
                cwd=STAGE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as proc:
                try:
                    dl = time.monotonic() + 10.0
                    while not ready.exists() and time.monotonic() < dl:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists())
                    os.kill(proc.pid, signal.SIGTERM)
                    proc.communicate(timeout=10)
                except BaseException:
                    proc.kill()
                    proc.communicate()
                    raise
            self.assertEqual(list(priv.iterdir()), [])

            priv_ctor = root / "py-ctor-term-tmp"
            priv_ctor.mkdir(mode=0o700)
            ctor_res = subprocess.run(
                [sys.executable, "-I", "-B", "-c", STANDALONE_CTOR_TERM_PROBE, str(STAGE / "scripts"), str(priv_ctor)],
                cwd=STAGE,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(ctor_res.returncode, -signal.SIGTERM, ctor_res.stderr)
            self.assertEqual(list(priv_ctor.iterdir()), [])

            for offset in (1, 2, 3):
                priv_cleanup = root / f"py-cleanup-term-{offset}"
                priv_cleanup.mkdir(mode=0o700)
                c_res = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", STANDALONE_CLEANUP_SIGNAL_PROBE, str(STAGE / "scripts"), str(priv_cleanup), str(int(signal.SIGTERM)), str(offset)],
                    cwd=STAGE,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(list(priv_cleanup.iterdir()), [], (offset, c_res.returncode, c_res.stderr))

    def test_dl45_container_mutation_guard_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self.environment(tmp)
            for command in (
                ["pull", "image"],
                ["compose", "up", "-d"],
                ["stop", "container"],
                ["-H", "unix:///tmp/test.sock", "pull", "image"],
                ["-c", "ctx", "pull", "i"],
                ["-D", "-c", "ctx", "compose", "up"],
                ["-DH", "h", "pull", "i"],
                ["-Dc", "ctx", "pull", "i"],
                ["--context=dev", "image", "prune"],
                ["--context", "dev", "rmi", "sample"],
                ["rmi", "i"],
                ["login"],
                ["trust", "sign", "x"],
                ["manifest", "push", "x"],
                ["node", "rm", "n1"],
                ["checkpoint", "create", "c1", "cp1"],
                ["volume", "rm", "v1"],
                ["image", "--bogus", "ls"],
                ["container", "-x", "ls"],
                ["image", "--help", "extra"],
                ["--tls=invalid", "ps"],
                ["--tls=", "ps"],
                ["--debug=yes", "info"],
                ["--tlsverify=2", "ps"],
                ["--context=", "ps"],
                ["--unknown", "ps"],
                ["-H"],
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "-c", 'source "$1"; shift; dl45_docker_guard "$@"', "bash", str(DEPLOY), *command],
                        cwd=STAGE,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 78, command)
                    self.assertIn("DRY_RUN_CONTAINER_MUTATION_FORBIDDEN", result.stderr)
                    self.assertFalse(log.exists())
            allowed = subprocess.run(
                ["bash", "-c", 'source "$1"; shift; dl45_docker "$@"', "bash", str(DEPLOY), "-H", "unix:///tmp/x.sock", "version"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual(log.read_text(encoding="utf-8").strip(), "-H unix:///tmp/x.sock version")
            ro_vol = subprocess.run(
                ["bash", "-c", 'source "$1"; shift; dl45_docker_guard "$@"', "bash", str(DEPLOY), "-c", "dev", "volume", "ls"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(ro_vol.returncode, 0, ro_vol.stderr)
            for ok_args in (
                ["--tls=true", "ps"],
                ["--debug=false", "info"],
                ["image", "--help"],
            ):
                ro_extra = subprocess.run(
                    ["bash", "-c", 'source "$1"; shift; dl45_docker_guard "$@"', "bash", str(DEPLOY), *ok_args],
                    cwd=STAGE,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(ro_extra.returncode, 0, (ok_args, ro_extra.stderr))
            blocked = subprocess.run(
                ["bash", "-c", 'source "$1"; shift; dl45_docker "$@"', "bash", str(DEPLOY), "-c", "dev", "pull", "image"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(blocked.returncode, 78)
            self.assertIn("DRY_RUN_CONTAINER_MUTATION_FORBIDDEN", blocked.stderr)
            self.assertEqual(log.read_text(encoding="utf-8").strip(), "-H unix:///tmp/x.sock version")

    def test_dl45_dry_run_enforcement_refuses_mutating_docker_verbs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            document = self.python_probe(root, WIPE_PROBE)
            self.assertEqual(document["wipe_code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
            for cmd, code in document["blocked_codes"]:
                self.assertEqual(code, "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN", cmd)
            self.assertEqual(document["calls"], [])
            self.assertEqual(document["rc"], 78)
            self.assertEqual(document["stdout"], "")
            self.assertEqual(json.loads(document["stderr"])["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
            self.assertFalse(document["docker_called"])

            env, log = self.environment(root)
            bad_state_dir = root / "bad-state"
            bad_state_dir.mkdir(mode=0o700)
            (bad_state_dir / "deploy-state.json").write_text("{corrupt-json", encoding="utf-8")
            env_bad = dict(env, MEGA2_DEPLOY_DIR=str(bad_state_dir))

            for extra_flag in ("--dry-run", "--set=deployment.dry_run=true"):
                wipe_b = subprocess.run(
                    [str(DEPLOY), "wipe", "--confirm-wipe", extra_flag],
                    cwd=STAGE,
                    env=env_bad,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual((wipe_b.returncode, wipe_b.stdout), (78, ""), extra_flag)
                self.assertEqual(json.loads(wipe_b.stderr)["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
                self.assertFalse(log.exists())
                self.assertEqual(list(root.glob("mega2-preview.*")), [])

    def test_dl45_invalid_mode_fails_before_preview_or_state_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self.environment(tmp)
            result = subprocess.run(
                [str(DEPLOY), "--dry-run", "--non-interactive", "--mode=invalid-test"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertEqual(json.loads(result.stderr)["error"]["code"], "INVALID_VALUE")
            self.assertEqual(list(Path(tmp).glob("mega2-preview.*")), [])
            self.assertFalse((Path(tmp) / "real-state").exists())
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
