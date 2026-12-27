"""Tests for DL-35 out-of-band secret channels, non-interactive preflight and wipe safety guardrails."""

import errno
import fcntl
import io
import json
import os
from pathlib import Path
import resource
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema


STAGE = Path(__file__).resolve().parents[2]
DEPLOY = STAGE / "deploy-local.sh"


def install_authority_docker(path):
    """Persist the DL-15 daemon double across individual installer subprocesses."""
    import inspect
    from tests.test_manifest_and_status import FakeDocker, hexid

    path.write_text(
        "#!/usr/bin/env python3\nimport hashlib, json, os, sys\nfrom pathlib import Path\n"
        + inspect.getsource(hexid) + "\n" + inspect.getsource(FakeDocker)
        + r"""
args = sys.argv[1:]
state = Path(__file__).with_name("daemon.json")
inventory = Path(__file__).with_name("inventory")
if inventory.exists() and (args[0] in ("ps", "compose") or args[:2] == ["volume", "ls"]):
    os.execv(inventory, [str(inventory), *args])
wipe = Path(__file__).with_name("wipe")
if wipe.exists() and (args[:1] == ["compose"] or (
        os.environ.get("COMPOSE_DISABLE_ENV_FILE") == "1" and
        (args[:2] == ["ps", "-aq"] or args[:2] == ["volume", "ls"]))):
    os.execv(wipe, [str(wipe), *args])
docker = FakeDocker()
if state.exists():
    vars(docker).update(json.loads(state.read_text()))
if os.environ.get("FAKE_DOCKER_LOG"):
    with open(os.environ["FAKE_DOCKER_LOG"], "a") as stream:
        print(*args, file=stream)
if args[:2] == ["image", "inspect"]:
    docker.add_image(args[-1])
if args == ["compose", "-p", "proj_bind_ok", "down", "-v"]:
    Path(os.environ["FAKE_MANAGED_CONTAINER"]).unlink()
if args[:1] == ["compose"] and "--format" in args:
    print(os.environ["FAKE_COMPOSE_MODEL"])
    sys.exit(0)
if Path(__file__).with_name("has-volume").exists():
    project = os.environ.get("FAKE_VOLUME_PROJECT", "mega2")
    volume = project + "_pg_data"
    if args[:2] == ["volume", "ls"] and ("--format" in args or
            ("FAKE_VOLUME_PROJECT" in os.environ and "label=com.docker.compose.project=" + project in args)):
        print(volume)
        sys.exit(0)
    if args[:3] == ["volume", "inspect", volume]:
        print(json.dumps([{"Name": volume, "Labels": {"com.docker.compose.project": project}}]))
        sys.exit(0)
rc, out, err = docker.run(*args)
docker.calls.clear()
state.write_text(json.dumps(vars(docker)))
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(rc)
""", encoding="utf-8")
    path.chmod(0o700)


def install_wipe_docker(path, deploy_dir, project):
    """Route only Compose down and its residual checks to the scenario script."""
    root = deploy_dir / "secrets" / project
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "deploy-local.compose.yml").write_text(f"name: {project}\nservices: {{}}\n")
    path.rename(path.with_name("wipe"))
    install_authority_docker(path)
    # Repeated failure scenarios retain the project's DL-15 anchors.
    state = deploy_dir / (project + ".daemon.json")
    path.with_name("daemon.json").symlink_to(state)


def deploy_env(tmp_dir, **overrides):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": str(tmp_dir),
        "TMPDIR": str(tmp_dir),
        "MEGA2_DEPLOY_LANG": "en",
        "NO_COLOR": "1",
    }
    env.update(overrides)
    return env


class CliSafetyFlagTests(unittest.TestCase):
    def make_secret_file(self, root, secret="file-secret-not-for-output", mode=0o600, name="secret.txt"):
        path = Path(root) / name
        path.write_text(secret + "\n", encoding="utf-8")
        path.chmod(mode)
        return path, secret

    def test_dl35_secret_file_requires_controlled_permissions_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            path, secret = self.make_secret_file(root, mode=0o600)
            self.assertEqual(config_loader.read_secret_file(f"test.password={path}"), secret)

            ro_path, ro_secret = self.make_secret_file(root, secret="ro-secret-ok", mode=0o400, name="ro.txt")
            self.assertEqual(config_loader.read_secret_file(f"secrets.auth_secret={ro_path}"), ro_secret)

            for bad_mode in (0o644, 0o640, 0o604, 0o777):
                path.chmod(bad_mode)
                with self.assertRaises(schema.ConfigError) as caught:
                    config_loader.read_secret_file(f"test.password={path}")
                self.assertEqual(caught.exception.code, "INSECURE_SECRET_FILE", oct(bad_mode))
                self.assertNotIn(secret, caught.exception.message)
            path.chmod(0o600)

            leaf_link = root / "leaf-link.txt"
            leaf_link.symlink_to(path)
            with self.assertRaises(schema.ConfigError) as caught_leaf:
                config_loader.read_secret_file(f"test.password={leaf_link}")
            self.assertEqual(caught_leaf.exception.code, "UNSAFE_PATH")

            real_dir = root / "real-dir"
            real_dir.mkdir(mode=0o700)
            nested_sec, _ = self.make_secret_file(real_dir, name="nested.txt")
            dir_link = root / "dir-link"
            dir_link.symlink_to(real_dir)
            with self.assertRaises(schema.ConfigError) as caught_anc:
                config_loader.read_secret_file(f"test.password={dir_link / 'nested.txt'}")
            self.assertEqual(caught_anc.exception.code, "UNSAFE_PATH")
            self.assertEqual(config_loader.read_secret_file(f"test.password={nested_sec}"), secret)

            missing = root / "does-not-exist.txt"
            with self.assertRaises(schema.ConfigError) as caught_missing:
                config_loader.read_secret_file(f"test.password={missing}")
            self.assertEqual(caught_missing.exception.code, "SECRET_FILE_OPEN_FAILED")

            # Synthetic stat owner + special mode bits checks (setuid/setgid/sticky)
            fake_base = os.stat(path)
            wrong_owner = os.stat_result((
                fake_base.st_mode, fake_base.st_ino, fake_base.st_dev, fake_base.st_nlink,
                os.geteuid() + 1, fake_base.st_gid, fake_base.st_size,
                fake_base.st_atime, fake_base.st_mtime, fake_base.st_ctime,
            ))
            with self.assertRaises(schema.ConfigError) as caught_uid:
                config_loader._check_regular_file(wrong_owner, "test.password")
            self.assertEqual(caught_uid.exception.code, "INSECURE_SECRET_FILE")

            for special_bits in (0o4600, 0o2600, 0o1600):
                special_stat = os.stat_result((
                    stat.S_IFREG | special_bits, fake_base.st_ino, fake_base.st_dev, fake_base.st_nlink,
                    fake_base.st_uid, fake_base.st_gid, fake_base.st_size,
                    fake_base.st_atime, fake_base.st_mtime, fake_base.st_ctime,
                ))
                with self.assertRaises(schema.ConfigError) as caught_sp:
                    config_loader._check_regular_file(special_stat, "test.password")
                self.assertEqual(caught_sp.exception.code, "INSECURE_SECRET_FILE", oct(special_bits))

    def test_dl35_secret_file_value_never_enters_argv_env_or_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            path, secret = self.make_secret_file(root)
            spec = f"test.password={path}"
            args = ["--secret-file", spec, "--print-config"]
            self.assertNotIn(secret, " ".join(args))
            environ = {"HOME": str(root)}
            stdout = io.StringIO()
            stderr = io.StringIO()
            rc = app.cli_main(args, environ=environ, stdout=stdout, stderr=stderr)
            self.assertEqual(rc, 0, stderr.getvalue())
            self.assertNotIn(secret, stdout.getvalue())
            self.assertNotIn(secret, stderr.getvalue())
            self.assertNotIn(secret, " ".join(environ.values()))
            doc = json.loads(stdout.getvalue())
            self.assertEqual(doc["values"]["test.password"], "<redacted>")
            self.assertEqual(doc["value_states"]["test.password"], "explicit")
            self.assertEqual(doc["provenance"]["test.password"], "secret-file")

    def test_dl35_secret_fd_reads_regular_file_and_pipes_and_rejects_bad_fds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            path, secret = self.make_secret_file(root, secret="fd-secret-not-for-output\r", name="fd-reg.txt")
            # Strip at most one trailing CR+LF; add CRLF file explicitly
            crlf_path = root / "crlf.txt"
            crlf_path.write_bytes(b"crlf-secret-value\r\n")
            crlf_path.chmod(0o600)
            fd_crlf = os.open(crlf_path, os.O_RDONLY)
            try:
                self.assertEqual(
                    config_loader.read_secret_fd(f"test.password={fd_crlf}"),
                    "crlf-secret-value",
                )
            finally:
                os.close(fd_crlf)

            path.chmod(0o644)
            fd_bad_mode = os.open(path, os.O_RDONLY)
            try:
                with self.assertRaises(schema.ConfigError) as caught_mode:
                    config_loader.read_secret_fd(f"test.password={fd_bad_mode}")
                self.assertEqual(caught_mode.exception.code, "INSECURE_SECRET_FILE")
            finally:
                os.close(fd_bad_mode)
                path.chmod(0o600)

            read_fd, write_fd = os.pipe()
            try:
                os.set_blocking(read_fd, False)
                os.write(write_fd, b"pipe-secret-not-for-output\n")
                os.close(write_fd)
                write_fd = -1
                self.assertEqual(
                    config_loader.read_secret_fd(f"secrets.auth_secret={read_fd}", timeout=0.5),
                    "pipe-secret-not-for-output",
                )
            finally:
                os.close(read_fd)
                if write_fd >= 0:
                    os.close(write_fd)

            # Delayed nonblocking pipe exercises selector wait and EAGAIN retry cleanly
            del_r, del_w = os.pipe()
            def _delayed_writer():
                time.sleep(0.02)
                os.write(del_w, b"delayed-pipe-secret-ok\n")
                os.close(del_w)
            writer = threading.Thread(target=_delayed_writer)
            writer.start()
            try:
                os.set_blocking(del_r, False)
                self.assertEqual(
                    config_loader.read_secret_fd(f"test.password={del_r}", timeout=1.0),
                    "delayed-pipe-secret-ok",
                )
            finally:
                writer.join(timeout=2.0)
                os.close(del_r)

            stalled_r, stalled_w = os.pipe()
            try:
                os.set_blocking(stalled_r, False)
                with self.assertRaises(schema.ConfigError) as caught_to:
                    config_loader.read_secret_fd(f"test.password={stalled_r}", timeout=0.02)
                self.assertEqual(caught_to.exception.code, "SECRET_FD_TIMEOUT")
            finally:
                os.close(stalled_r)
                os.close(stalled_w)

            # Named FIFOs (immediate writer EOF before read, and delayed multi-chunk writer)
            fifo_imm = root / "named-imm.fifo"
            os.mkfifo(fifo_imm, 0o600)

            def _write_imm():
                fdw = os.open(fifo_imm, os.O_WRONLY)
                try:
                    os.write(fdw, b"named-fifo-immediate\n")
                finally:
                    os.close(fdw)

            writer_imm = threading.Thread(target=_write_imm)
            writer_imm.start()
            fd_imm = os.open(fifo_imm, os.O_RDONLY)
            try:
                writer_imm.join(timeout=2.0)
                self.assertEqual(
                    config_loader.read_secret_fd(f"test.password={fd_imm}", timeout=1.0),
                    "named-fifo-immediate",
                )
            finally:
                os.close(fd_imm)

            fifo_del = root / "named-del.fifo"
            os.mkfifo(fifo_del, 0o600)

            def _write_del():
                fdw = os.open(fifo_del, os.O_WRONLY)
                try:
                    os.write(fdw, b"named-fifo-p1-")
                    time.sleep(0.02)
                    os.write(fdw, b"p2\n")
                    time.sleep(0.02)
                finally:
                    os.close(fdw)

            writer_del = threading.Thread(target=_write_del)
            writer_del.start()
            fd_del = os.open(fifo_del, os.O_RDONLY)
            try:
                self.assertEqual(
                    config_loader.read_secret_fd(f"test.password={fd_del}", timeout=1.5),
                    "named-fifo-p1-p2",
                )
            finally:
                writer_del.join(timeout=2.0)
                os.close(fd_del)

            # Duplicate-FD 1023/1024 boundary with low source FD (<100): blocking/nonblocking, immediate/delayed/stalled
            soft_nofile, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
            self.assertGreater(
                hard_nofile,
                1040,
                "RLIMIT_NOFILE hard limit must exceed 1040 to test the 1023/1024 FD boundary",
            )
            raised_nofile = False
            if soft_nofile < 1100:
                resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard_nofile, 2048), hard_nofile))
                raised_nofile = True
            b_null = os.open(os.devnull, os.O_RDONLY)
            try:
                for target_dup in (1023, 1024):
                    slot_r = os.dup(b_null)
                    slot_w = os.dup(b_null)
                    fillers = []
                    try:
                        self.assertLess(slot_r, 100)
                        while True:
                            cand = os.dup(b_null)
                            if cand >= target_dup:
                                os.close(cand)
                                break
                            fillers.append(cand)

                        for nonblocking in (False, True):
                            # 1) Immediate writer close before read
                            hi_imm = root / f"hi-imm-{target_dup}-{nonblocking}.fifo"
                            os.mkfifo(hi_imm, 0o600)
                            os.close(slot_r)
                            fd_r = os.open(hi_imm, os.O_RDONLY | os.O_NONBLOCK)
                            slot_r = fd_r
                            os.close(slot_w)
                            ready_imm = threading.Event()
                            done_imm = threading.Event()

                            def _w_hi_imm(p=hi_imm, rdy=ready_imm, dn=done_imm):
                                fw = os.open(p, os.O_WRONLY)
                                rdy.set()
                                try:
                                    os.write(fw, b"hi-imm-ok\n")
                                finally:
                                    os.close(fw)
                                    dn.set()

                            t_imm = threading.Thread(target=_w_hi_imm)
                            t_imm.start()
                            self.assertTrue(ready_imm.wait(timeout=2.0))
                            t_imm.join(timeout=2.0)
                            self.assertTrue(done_imm.is_set())
                            slot_w = os.dup(b_null)
                            if not nonblocking:
                                os.set_blocking(fd_r, True)
                            probe = os.dup(b_null)
                            os.close(probe)
                            self.assertEqual(probe, target_dup)
                            self.assertEqual(
                                config_loader.read_secret_fd(f"test.password={fd_r}", timeout=1.0),
                                "hi-imm-ok",
                            )
                            self.assertEqual(os.get_blocking(fd_r), not nonblocking)

                            # 1b/1c/1d) Immediate empty close, delayed empty close, and late valid writer
                            for label, late_open, wait_done, exp_err, t_lim in (
                                ("imm-empty", False, True, "INVALID_SECRET_ENCODING", 0.5),
                                ("del-empty", False, False, "INVALID_SECRET_ENCODING", 0.5),
                                ("late-ok", True, False, None, 1.5),
                            ):
                                hi_t = root / f"hi-{label}-{target_dup}-{nonblocking}.fifo"
                                os.mkfifo(hi_t, 0o600)
                                os.close(slot_r)
                                fd_t = os.open(hi_t, os.O_RDONLY | os.O_NONBLOCK)
                                slot_r = fd_t
                                ev_open = threading.Event()
                                if not late_open:
                                    os.close(slot_w)
                                    slot_w = -1

                                def _w_hi_t(
                                    p=hi_t,
                                    is_late=late_open,
                                    ev=ev_open,
                                ):
                                    if is_late:
                                        time.sleep(0.06)
                                    fw = os.open(p, os.O_WRONLY)
                                    ev.set()
                                    try:
                                        if is_late:
                                            os.write(fw, b"hi-late-ok\n")
                                        elif not wait_done:
                                            time.sleep(0.04)
                                    finally:
                                        os.close(fw)

                                t_hi = threading.Thread(target=_w_hi_t)
                                t_hi.start()
                                if not late_open:
                                    self.assertTrue(ev_open.wait(timeout=2.0), label)
                                    if wait_done:
                                        t_hi.join(timeout=2.0)
                                        slot_w = os.dup(b_null)
                                if not nonblocking:
                                    os.set_blocking(fd_t, True)
                                try:
                                    probe_t = os.dup(b_null)
                                    os.close(probe_t)
                                    self.assertEqual(probe_t, target_dup, label)
                                    if exp_err is None:
                                        self.assertEqual(
                                            config_loader.read_secret_fd(f"test.password={fd_t}", timeout=t_lim),
                                            "hi-late-ok",
                                            label,
                                        )
                                    else:
                                        with self.assertRaises(schema.ConfigError) as caught_e:
                                            config_loader.read_secret_fd(f"test.password={fd_t}", timeout=t_lim)
                                        self.assertEqual(caught_e.exception.code, exp_err, label)
                                    self.assertEqual(os.get_blocking(fd_t), not nonblocking, label)
                                finally:
                                    t_hi.join(timeout=2.0)
                                    if slot_w < 0:
                                        slot_w = os.dup(b_null)

                            # 2) Delayed multi-chunk writer + delayed close
                            hi_del = root / f"hi-del-{target_dup}-{nonblocking}.fifo"
                            os.mkfifo(hi_del, 0o600)
                            os.close(slot_r)
                            fd_d = os.open(hi_del, os.O_RDONLY | os.O_NONBLOCK)
                            slot_r = fd_d
                            os.close(slot_w)
                            slot_w = -1
                            opened_del = threading.Event()

                            def _w_hi_del(p=hi_del, ev=opened_del):
                                fw = os.open(p, os.O_WRONLY)
                                ev.set()
                                try:
                                    os.write(fw, b"hi-del-p1-")
                                    time.sleep(0.03)
                                    os.write(fw, b"p2\n")
                                    time.sleep(0.03)
                                finally:
                                    os.close(fw)

                            t_del = threading.Thread(target=_w_hi_del)
                            t_del.start()
                            self.assertTrue(opened_del.wait(timeout=2.0))
                            if not nonblocking:
                                os.set_blocking(fd_d, True)
                            try:
                                probe_d = os.dup(b_null)
                                os.close(probe_d)
                                self.assertEqual(probe_d, target_dup)
                                self.assertEqual(
                                    config_loader.read_secret_fd(f"test.password={fd_d}", timeout=1.5),
                                    "hi-del-p1-p2",
                                )
                                self.assertEqual(os.get_blocking(fd_d), not nonblocking)
                            finally:
                                t_del.join(timeout=2.0)
                                slot_w = os.dup(b_null)

                        # 3) Stalled silent writer still hits SECRET_FD_TIMEOUT
                        hi_st = root / f"hi-stall-{target_dup}.fifo"
                        os.mkfifo(hi_st, 0o600)
                        os.close(slot_r)
                        fd_s = os.open(hi_st, os.O_RDONLY | os.O_NONBLOCK)
                        slot_r = fd_s
                        os.close(slot_w)
                        slot_w = -1
                        opened_s = threading.Event()
                        release_s = threading.Event()

                        def _w_hi_stall(p=hi_st, ev=opened_s, rel=release_s):
                            fw = os.open(p, os.O_WRONLY)
                            ev.set()
                            try:
                                rel.wait(timeout=2.0)
                            finally:
                                os.close(fw)

                        t_st = threading.Thread(target=_w_hi_stall)
                        t_st.start()
                        self.assertTrue(opened_s.wait(timeout=2.0))
                        os.set_blocking(fd_s, True)
                        try:
                            probe_s = os.dup(b_null)
                            os.close(probe_s)
                            self.assertEqual(probe_s, target_dup)
                            with self.assertRaises(schema.ConfigError) as caught_hi_to:
                                config_loader.read_secret_fd(f"test.password={fd_s}", timeout=0.12)
                            self.assertEqual(caught_hi_to.exception.code, "SECRET_FD_TIMEOUT")
                            self.assertTrue(os.get_blocking(fd_s))
                        finally:
                            release_s.set()
                            t_st.join(timeout=2.0)
                            slot_w = os.dup(b_null)
                    finally:
                        if slot_r >= 0:
                            os.close(slot_r)
                        if slot_w >= 0:
                            os.close(slot_w)
                        for filler in fillers:
                            os.close(filler)
            finally:
                os.close(b_null)
                if raised_nofile:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (soft_nofile, hard_nofile))

            devnull_fd = os.open(os.devnull, os.O_RDONLY)
            dir_fd = os.open(root, os.O_RDONLY)
            wo_path = root / "write-only.txt"
            wo_path.write_text("ignored\n", encoding="utf-8")
            wo_path.chmod(0o600)
            wo_fd = os.open(wo_path, os.O_WRONLY)
            try:
                for bad_fd in (
                    "1",
                    "2",
                    "-1",
                    "+3",
                    "00",
                    "03",
                    "abc",
                    "2147483648",
                    "999999999999",
                    "9" * 4301,
                    str(devnull_fd),
                    str(dir_fd),
                    str(wo_fd),
                    "99999",
                ):
                    with self.assertRaises(schema.ConfigError) as caught_fd:
                        config_loader.read_secret_fd(f"test.password={bad_fd}")
                    self.assertEqual(caught_fd.exception.code, "INVALID_SECRET_FD", bad_fd)
                    self.assertEqual(caught_fd.exception.key, "test.password", bad_fd)
            finally:
                os.close(devnull_fd)
                os.close(dir_fd)
                os.close(wo_fd)

    def test_dl35_secret_payload_validation_keys_and_cli_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            path, _ = self.make_secret_file(root)

            with self.assertRaises(schema.ConfigError) as bad_ref:
                config_loader.read_secret_file("noequals")
            self.assertEqual(bad_ref.exception.code, "INVALID_SECRET_REFERENCE")

            with self.assertRaises(schema.ConfigError) as bad_unk:
                config_loader.read_secret_file(f"no.such_key={path}")
            self.assertEqual(bad_unk.exception.code, "UNKNOWN_OPTION")

            with self.assertRaises(schema.ConfigError) as non_sec:
                config_loader.read_secret_file(f"ui.lang={path}")
            self.assertEqual(non_sec.exception.code, "NOT_A_SECRET_OPTION")

            over = root / "oversized.txt"
            over.write_bytes(b"x" * (config_loader.MAX_SECRET_BYTES + 1))
            over.chmod(0o600)
            with self.assertRaises(schema.ConfigError) as c_over:
                config_loader.read_secret_file(f"test.password={over}")
            self.assertEqual(c_over.exception.code, "SECRET_TOO_LARGE")

            exact = root / "exact64k.txt"
            exact.write_bytes(b"a" * config_loader.MAX_SECRET_BYTES)
            exact.chmod(0o600)
            self.assertEqual(len(config_loader.read_secret_file(f"secrets.auth_secret={exact}")), config_loader.MAX_SECRET_BYTES)
            with self.assertRaises(schema.ConfigError) as c_pw_len:
                config_loader.read_secret_file(f"test.password={exact}")
            self.assertEqual(c_pw_len.exception.code, "INVALID_VALUE")

            for idx, payload in enumerate((
                b"",
                b"\n",
                b"good-secret-123\n\n",
                b"good-secret-123\r\n\r\n",
                b"first\nsecond\n",
                b"has\x00null\n",
                b"has\x1bctrl\n",
                b"has\x7fdel\n",
                b"has\xc2\x85nel\n",
                b"bad\xffutf8\n",
                "line\u2028sep\n".encode("utf-8"),
            )):
                bad_p = root / f"bad-enc-{idx}.txt"
                bad_p.write_bytes(payload)
                bad_p.chmod(0o600)
                with self.assertRaises(schema.ConfigError) as c_enc:
                    config_loader.read_secret_file(f"test.password={bad_p}")
                self.assertEqual(c_enc.exception.code, "INVALID_SECRET_ENCODING", idx)

            # Duplicate FD rejected; CLI order between --secret-file, --secret-fd, and --unset is respected
            fd_dup = os.open(path, os.O_RDONLY)
            try:
                out_d, err_d = io.StringIO(), io.StringIO()
                rc_d = app.cli_main(
                    ["--secret-fd", f"test.password={fd_dup}", "--secret-fd", f"secrets.auth_secret={fd_dup}", "--print-config"],
                    environ={"HOME": str(root)},
                    stdout=out_d,
                    stderr=err_d,
                )
                self.assertEqual((rc_d, out_d.getvalue()), (2, ""))
                self.assertEqual(json.loads(err_d.getvalue())["error"]["code"], "CONFLICTING_ARGUMENT")

                out_di, err_di = io.StringIO(), io.StringIO()
                rc_di = app.cli_main(
                    [f"--secret-fd=test.password={fd_dup}", f"--secret-fd=secrets.auth_secret={fd_dup}", "--print-config"],
                    environ={"HOME": str(root)},
                    stdout=out_di,
                    stderr=err_di,
                )
                self.assertEqual((rc_di, out_di.getvalue()), (2, ""))
                self.assertEqual(json.loads(err_di.getvalue())["error"]["code"], "CONFLICTING_ARGUMENT")

                out_o, err_o = io.StringIO(), io.StringIO()
                rc_o = app.cli_main(
                    ["--secret-file", f"test.password={path}", "--unset", "test.password", "--secret-fd", f"secrets.auth_secret={fd_dup}", "--print-config"],
                    environ={"HOME": str(root)},
                    stdout=out_o,
                    stderr=err_o,
                )
                self.assertEqual(rc_o, 0, err_o.getvalue())
                doc = json.loads(out_o.getvalue())
                self.assertEqual(doc["value_states"]["test.password"], "unset")
                self.assertEqual(doc["value_states"]["secrets.auth_secret"], "explicit")
                self.assertEqual(doc["provenance"]["secrets.auth_secret"], "secret-fd")

                # Without --print-config, --unset followed by --secret-file/--secret-fd keeps the secret set (never commits unset)
                keep_probes = []
                for secret_flag, secret_spec in (("--secret-file", str(path)), ("--secret-fd", str(fd_dup))):
                    if secret_flag == "--secret-fd":
                        os.lseek(fd_dup, 0, os.SEEK_SET)
                    keep_probes.clear()
                    k_out, k_err = io.StringIO(), io.StringIO()
                    k_rc = app.cli_main(
                        ["--unset", "test.password", secret_flag, f"test.password={secret_spec}"],
                        environ={"HOME": str(root)},
                        stdout=k_out,
                        stderr=k_err,
                        state_stat=lambda p: (keep_probes.append(str(p)), os.lstat(p))[1],
                    )
                    self.assertEqual((k_rc, k_out.getvalue()), (0, ""), k_err.getvalue())
                    self.assertEqual(len(keep_probes), 1, secret_flag)
            finally:
                os.close(fd_dup)

    def test_dl35_secret_file_fifo_and_directory_are_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fifo = root / "secret-fifo"
            os.mkfifo(fifo)
            started = time.monotonic()
            with self.assertRaises(schema.ConfigError) as caught_fifo:
                config_loader.read_secret_file(f"test.password={fifo}")
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(caught_fifo.exception.code, "INVALID_SECRET_FILE")

            directory = root / "secret-dir"
            directory.mkdir()
            with self.assertRaises(schema.ConfigError) as caught_dir:
                config_loader.read_secret_file(f"test.password={directory}")
            self.assertEqual(caught_dir.exception.code, "INVALID_SECRET_FILE")

    def test_dl35_noninteractive_preflight_zero_continuation_and_zero_disk_touch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            target = root / "disk-touch"
            calls = []

            def failed_preflight():
                raise schema.ConfigError("INVALID_VALUE", "Invalid noninteractive mode.", "deployment.mode")

            def forbidden_operation():
                calls.append("continued")
                target.write_text("must not exist", encoding="utf-8")

            with self.assertRaises(schema.ConfigError):
                config_loader.run_non_interactive(failed_preflight, forbidden_operation, tty_available=False)
            self.assertEqual(calls, [])
            self.assertFalse(target.exists())

            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            st = schema._blank_state()
            schema.apply_value(st, "ui.lang", "en", "tui", environ={})
            state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            schema.save_state(st, state_path, environ={})
            before = state_path.read_bytes()

            probe_calls = []

            def _counting_stat(target_path):
                probe_calls.append(str(target_path))
                return os.lstat(target_path)

            for bad_argv in (
                ["--non-interactive", "--mode=invalid-test"],
                ["--non-interactive", "--mode=invalid-test", "--unset", "ui.lang"],
                ["--non-interactive", "--mode=invalid-test", "--print-config"],
                ["--non-interactive", "--set", "deployment.mode="],
                ["--non-interactive", "--set", "deployment.mode=", "--print-config"],
                ["--non-interactive", "--set", "deployment.project_name="],
                ["--non-interactive", "--set", "deployment.dry_run="],
                ["--non-interactive", "--set", "ui.lang="],
                ["--non-interactive", "wipe", "--confirm-wipe", "--set", "deployment.mode="],
                ["--non-interactive", "wipe", "--confirm-wipe", "--set", "deployment.project_name="],
            ):
                probe_calls.clear()
                stdout = io.StringIO()
                stderr = io.StringIO()
                rc = app.cli_main(
                    bad_argv,
                    environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                    stdout=stdout,
                    stderr=stderr,
                    state_stat=_counting_stat,
                )
                self.assertEqual((rc, stdout.getvalue()), (2, ""), bad_argv)
                self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "INVALID_VALUE", bad_argv)
                self.assertEqual(probe_calls, [], bad_argv)
                self.assertEqual(state_path.read_bytes(), before)

            # Empty --set deployment.mode= with a missing --config still reports INVALID_VALUE, not CONFIG_READ_FAILED
            miss_probes = []
            miss_out, miss_err = io.StringIO(), io.StringIO()
            miss_rc = app.cli_main(
                ["--non-interactive", "--config", str(root / "no-such.json"), "--set", "deployment.mode="],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=miss_out,
                stderr=miss_err,
                state_stat=lambda p: (miss_probes.append(str(p)), os.lstat(p))[1],
            )
            self.assertEqual((miss_rc, miss_out.getvalue(), miss_probes), (2, "", []))
            self.assertEqual(json.loads(miss_err.getvalue())["error"]["code"], "INVALID_VALUE")

            # Invalid MEGA2_* env fails before probing/opening saved state
            env_probes = []
            env_out, env_err = io.StringIO(), io.StringIO()
            env_rc = app.cli_main(
                ["--non-interactive", "--mode=storage-only", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir), "MEGA2_DEPLOY_LANG": "xx"},
                stdout=env_out,
                stderr=env_err,
                state_stat=lambda p: (env_probes.append(str(p)), os.lstat(p))[1],
            )
            self.assertEqual((env_rc, env_out.getvalue(), env_probes), (2, "", []))
            self.assertEqual(json.loads(env_err.getvalue())["error"]["code"], "INVALID_VALUE")

            # Valid explicit empty nullable field still succeeds cleanly
            emp_out, emp_err = io.StringIO(), io.StringIO()
            emp_rc = app.cli_main(
                ["--non-interactive", "--set", "megaui.admin_emails=", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=emp_out,
                stderr=emp_err,
            )
            self.assertEqual(emp_rc, 0, emp_err.getvalue())
            self.assertEqual(json.loads(emp_out.getvalue())["value_states"]["megaui.admin_emails"], "explicit-empty")

            # Preflight runs BEFORE any --unset commit: failing --secret-file leaves deploy-state.json unchanged
            fail_unset_out, fail_unset_err = io.StringIO(), io.StringIO()
            fail_unset_rc = app.cli_main(
                ["--non-interactive", "--unset", "ui.lang", "--secret-file", f"test.password={root / 'absent.sec'}"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=fail_unset_out,
                stderr=fail_unset_err,
            )
            self.assertEqual((fail_unset_rc, fail_unset_out.getvalue()), (2, ""))
            self.assertEqual(json.loads(fail_unset_err.getvalue())["error"]["code"], "SECRET_FILE_OPEN_FAILED")
            self.assertEqual(state_path.read_bytes(), before)

            # Audit hook in a detached session confirms zero open/lstat/stat events on state path/dir
            audit_probe = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    (
                        "import io, os, sys\n"
                        "sys.path.insert(0, sys.argv[1])\n"
                        "from deploy_local.py import app\n"
                        "deploy_dir = os.path.realpath(sys.argv[2])\n"
                        "state_p = os.path.realpath(sys.argv[3])\n"
                        "touches = []\n"
                        "def _hook(ev, args):\n"
                        "    if ev in ('open', 'os.lstat', 'os.stat') and args and isinstance(args[0], (str, os.PathLike)):\n"
                        "        rp = os.path.realpath(os.fsdecode(args[0]))\n"
                        "        if rp == state_p or rp == deploy_dir:\n"
                        "            touches.append((ev, rp))\n"
                        "sys.addaudithook(_hook)\n"
                        "for av in (\n"
                        "    ['--non-interactive', '--mode=invalid-test'],\n"
                        "    ['--non-interactive', '--mode=invalid-test', '--unset', 'ui.lang'],\n"
                        "    ['--non-interactive', '--mode=invalid-test', '--print-config'],\n"
                        "    ['--non-interactive', '--set', 'deployment.mode='],\n"
                        "    ['--non-interactive', '--set', 'deployment.mode=', '--print-config'],\n"
                        "    ['--non-interactive', '--set', 'deployment.project_name='],\n"
                        "    ['--non-interactive', '--set', 'deployment.dry_run='],\n"
                        "    ['--non-interactive', '--set', 'ui.lang='],\n"
                        "    ['--non-interactive', 'wipe', '--confirm-wipe', '--set', 'deployment.mode='],\n"
                        "    ['--non-interactive', '--config', sys.argv[2] + '/missing.json', '--set', 'deployment.mode='],\n"
                        "    ['--non-interactive', '--secret-file', 'test.password=bad\\npath'],\n"
                        "    ['--non-interactive', 'wipe', '--confirm-wipe', '--set', 'deployment.confirm_wipe=false'],\n"
                        "    ['--non-interactive', 'wipe', '--confirm-wipe', '--unset', 'deployment.confirm_wipe'],\n"
                        "    ['--non-interactive', 'wipe', '--confirm-wipe', '--unset', 'deployment.project_name'],\n"
                        "):\n"
                        "    rc = app.cli_main(av, environ={'HOME': sys.argv[4], 'MEGA2_DEPLOY_DIR': sys.argv[2]}, stdout=io.StringIO(), stderr=io.StringIO())\n"
                        "    assert rc == 2, (av, rc)\n"
                        "rc_e = app.cli_main(['--non-interactive', '--print-config'], environ={'HOME': sys.argv[4], 'MEGA2_DEPLOY_DIR': sys.argv[2], 'MEGA2_DEPLOY_LANG': 'xx'}, stdout=io.StringIO(), stderr=io.StringIO())\n"
                        "assert rc_e == 2, rc_e\n"
                        "assert touches == [], touches\n"
                    ),
                    str(STAGE / "scripts"),
                    str(deploy_dir),
                    str(state_path),
                    str(root),
                ],
                capture_output=True,
                text=True,
                start_new_session=True,
                timeout=30,
            )
            self.assertEqual((audit_probe.returncode, audit_probe.stderr), (0, ""))

            # Malformed saved state and missing --config never mask those four independently decidable CLI refusals
            bad_state_dir = root / "malformed-deploy"
            bad_state_dir.mkdir(mode=0o700)
            (bad_state_dir / config_loader.DEFAULT_STATE_FILENAME).write_text("{not-json", encoding="utf-8")
            for bad_argv, exp_code in (
                (["--non-interactive", "--secret-file", "test.password=bad\npath"], "CONTROL_CHARACTER"),
                (["--non-interactive", "wipe", "--confirm-wipe", "--set", "deployment.confirm_wipe=false"], "WIPE_CONFIRMATION_REQUIRED"),
                (["--non-interactive", "wipe", "--confirm-wipe", "--unset", "deployment.confirm_wipe"], "WIPE_CONFIRMATION_REQUIRED"),
                (["--non-interactive", "wipe", "--confirm-wipe", "--unset", "deployment.project_name"], "WIPE_PROJECT_REQUIRED"),
            ):
                for extra_cfg in ([], ["--config", str(root / "no-such-cfg.json")]):
                    cp = []
                    co, ce = io.StringIO(), io.StringIO()
                    crc = app.cli_main(
                        [*bad_argv[:1], *extra_cfg, *bad_argv[1:]],
                        environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(bad_state_dir)},
                        stdout=co,
                        stderr=ce,
                        state_stat=lambda p: (cp.append(str(p)), os.lstat(p))[1],
                    )
                    self.assertEqual((crc, co.getvalue(), cp), (2, "", []), (bad_argv, extra_cfg))
                    self.assertEqual(json.loads(ce.getvalue())["error"]["code"], exp_code, (bad_argv, extra_cfg))

            for home_val, bad_argv, exp_code in (
                (str(root), ["--non-interactive", "--secret-file", "test.password=bad\udc80path"], "INVALID_VALUE"),
                (str(root) + "\nbad", ["--non-interactive", "--secret-file", "test.password=~/secret"], "CONTROL_CHARACTER"),
                (str(root) + "\udc80", ["--non-interactive", "--secret-file", "test.password=~/secret"], "INVALID_VALUE"),
            ):
                cp = []
                co, ce = io.StringIO(), io.StringIO()
                crc = app.cli_main(
                    bad_argv,
                    environ={"HOME": home_val, "MEGA2_DEPLOY_DIR": str(bad_state_dir)},
                    stdout=co,
                    stderr=ce,
                    state_stat=lambda p: (cp.append(str(p)), os.lstat(p))[1],
                )
                self.assertEqual((crc, co.getvalue(), cp), (2, "", []), (home_val, bad_argv))
                self.assertEqual(json.loads(ce.getvalue())["error"]["code"], exp_code, (home_val, bad_argv))

            ok_out, ok_err = io.StringIO(), io.StringIO()
            ok_rc = app.cli_main(
                ["--non-interactive", "--mode=storage-only", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=ok_out,
                stderr=ok_err,
            )
            self.assertEqual(ok_rc, 0, ok_err.getvalue())
            ok_doc = json.loads(ok_out.getvalue())
            self.assertEqual(ok_doc["values"]["deployment.mode"], "storage-only")
            self.assertTrue(ok_doc["values"]["deployment.non_interactive"])

    def test_dl35_wipe_guard_yes_refusal_project_resolution_dry_run_and_perm_fail(self):
        with self.assertRaises(schema.ConfigError) as caught:
            config_loader.validate_wipe_request(existing_volumes=True, confirm_wipe=False, yes=True)
        self.assertEqual(caught.exception.code, "WIPE_CONFIRMATION_REQUIRED")
        self.assertEqual(config_loader.validate_wipe_request(existing_volumes=False, confirm_wipe=False, yes=False), None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            st = schema._blank_state()
            schema.apply_value(st, "deployment.project_name", "savedproj", "tui", environ={})
            schema.save_state(st, deploy_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})

            recorded = []
            out_y, err_y = io.StringIO(), io.StringIO()
            rc_y = app.cli_main(
                ["wipe", "--yes"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_y,
                stderr=err_y,
                wipe_runner=recorded.append,
            )
            self.assertEqual((rc_y, out_y.getvalue()), (2, ""))
            self.assertEqual(json.loads(err_y.getvalue())["error"]["code"], "WIPE_CONFIRMATION_REQUIRED")
            self.assertEqual(recorded, [])

            out_c, err_c = io.StringIO(), io.StringIO()
            rc_c = app.cli_main(
                ["wipe", "--yes", "--confirm-wipe"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_c,
                stderr=err_c,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_c, 0, err_c.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "savedproj", "down", "-v"]])

            recorded.clear()
            out_s, err_s = io.StringIO(), io.StringIO()
            rc_s = app.cli_main(
                ["wipe", "--confirm-wipe", "--set", "deployment.project_name=cliproj"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_s,
                stderr=err_s,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_s, 0, err_s.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "cliproj", "down", "-v"]])

            # Dry-run must fail closed with exit 78 before calling docker (1, true, config, and --set)
            for dr_env_val in ("1", "true"):
                recorded.clear()
                out_dr, err_dr = io.StringIO(), io.StringIO()
                rc_dr = app.cli_main(
                    ["wipe", "--confirm-wipe"],
                    environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir), "DL45_DRY_RUN": dr_env_val},
                    stdout=out_dr,
                    stderr=err_dr,
                    wipe_runner=recorded.append,
                )
                self.assertEqual((rc_dr, out_dr.getvalue()), (78, ""), dr_env_val)
                self.assertEqual(json.loads(err_dr.getvalue())["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
                self.assertEqual(recorded, [])

            out_drs, err_drs = io.StringIO(), io.StringIO()
            rc_drs = app.cli_main(
                ["wipe", "--confirm-wipe", "--set", "deployment.dry_run=true"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_drs,
                stderr=err_drs,
                wipe_runner=recorded.append,
            )
            self.assertEqual((rc_drs, out_drs.getvalue()), (78, ""))
            self.assertEqual(json.loads(err_drs.getvalue())["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
            self.assertEqual(recorded, [])

            # Wipe with default project_name ('mega2') must refuse with WIPE_PROJECT_REQUIRED
            empty_deploy = root / "empty-deploy"
            empty_deploy.mkdir(mode=0o700)
            out_def, err_def = io.StringIO(), io.StringIO()
            rc_def = app.cli_main(
                ["wipe", "--confirm-wipe"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                stdout=out_def,
                stderr=err_def,
                wipe_runner=recorded.append,
            )
            self.assertEqual((rc_def, out_def.getvalue()), (2, ""))
            self.assertEqual(json.loads(err_def.getvalue())["error"]["code"], "WIPE_PROJECT_REQUIRED")
            self.assertEqual(recorded, [])

            # Withdrawing confirmation via --set or --unset must refuse with WIPE_CONFIRMATION_REQUIRED
            for withdraw_argv in (
                ["wipe", "--confirm-wipe", "--set", "deployment.confirm_wipe=false"],
                ["wipe", "--confirm-wipe", "--unset", "deployment.confirm_wipe"],
            ):
                out_w, err_w = io.StringIO(), io.StringIO()
                rc_w = app.cli_main(
                    withdraw_argv,
                    environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                    stdout=out_w,
                    stderr=err_w,
                    wipe_runner=recorded.append,
                )
                self.assertEqual((rc_w, out_w.getvalue()), (2, ""), withdraw_argv)
                self.assertEqual(json.loads(err_w.getvalue())["error"]["code"], "WIPE_CONFIRMATION_REQUIRED", withdraw_argv)
                self.assertEqual(recorded, [])

            # Later --confirm-wipe restores confirmation
            out_re, err_re = io.StringIO(), io.StringIO()
            rc_re = app.cli_main(
                ["wipe", "--set", "deployment.confirm_wipe=false", "--confirm-wipe", "--set", "deployment.project_name=reconfirmed"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                stdout=out_re,
                stderr=err_re,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_re, 0, err_re.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "reconfirmed", "down", "-v"]])
            recorded.clear()

            # Wipe honors --config project_name AND dry_run
            wipe_cfg = root / "wipe-cfg.json"
            wipe_cfg.write_text('{"deployment": {"project_name": "cfgproj", "dry_run": false}}', encoding="utf-8")
            out_cf, err_cf = io.StringIO(), io.StringIO()
            rc_cf = app.cli_main(
                ["wipe", "--confirm-wipe", "--config", str(wipe_cfg)],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                stdout=out_cf,
                stderr=err_cf,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_cf, 0, err_cf.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "cfgproj", "down", "-v"]])
            recorded.clear()

            wipe_cfg_dr = root / "wipe-cfg-dr.json"
            wipe_cfg_dr.write_text('{"deployment": {"project_name": "cfgproj", "dry_run": true}}', encoding="utf-8")
            out_cf2, err_cf2 = io.StringIO(), io.StringIO()
            rc_cf2 = app.cli_main(
                ["wipe", "--confirm-wipe", "--config", str(wipe_cfg_dr)],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                stdout=out_cf2,
                stderr=err_cf2,
                wipe_runner=recorded.append,
            )
            self.assertEqual((rc_cf2, out_cf2.getvalue()), (78, ""))
            self.assertEqual(json.loads(err_cf2.getvalue())["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
            self.assertEqual(recorded, [])

            # Explicit --set deployment.project_name=mega2 IS allowed (not default provenance)
            out_m2, err_m2 = io.StringIO(), io.StringIO()
            rc_m2 = app.cli_main(
                ["wipe", "--confirm-wipe", "--set", "deployment.project_name=mega2"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                stdout=out_m2,
                stderr=err_m2,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_m2, 0, err_m2.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "mega2", "down", "-v"]])
            recorded.clear()

            # Unsetting then explicitly reassigning project_name in CLI order is allowed and uses reassigned project
            out_ra, err_ra = io.StringIO(), io.StringIO()
            rc_ra = app.cli_main(
                ["wipe", "--confirm-wipe", "--unset", "deployment.project_name", "--set", "deployment.project_name=reassigned"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_ra,
                stderr=err_ra,
                wipe_runner=recorded.append,
            )
            self.assertEqual(rc_ra, 0, err_ra.getvalue())
            self.assertEqual(recorded, [["docker", "compose", "-p", "reassigned", "down", "-v"]])
            recorded.clear()

            # Confirmed wipe + --secret-fd probes saved state and consumes FD strictly ONCE (reg file + pipe, with & without --non-interactive)
            sec_reg, _ = self.make_secret_file(root, secret="wipe-fd-secret-value", name="wipe-sec.txt")
            for nonint_args in ([], ["--non-interactive"]):
                reg_fd = os.open(sec_reg, os.O_RDONLY)
                probe_count = []

                def _count_stat(p):
                    probe_count.append(str(p))
                    return os.lstat(p)

                try:
                    recorded.clear()
                    out_f, err_f = io.StringIO(), io.StringIO()
                    rc_f = app.cli_main(
                        ["wipe", "--confirm-wipe", *nonint_args, "--secret-fd", f"test.password={reg_fd}"],
                        environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                        stdout=out_f,
                        stderr=err_f,
                        state_stat=_count_stat,
                        wipe_runner=recorded.append,
                    )
                    self.assertEqual(rc_f, 0, err_f.getvalue())
                    self.assertEqual(len(probe_count), 1, probe_count)
                    self.assertEqual(recorded, [["docker", "compose", "-p", "savedproj", "down", "-v"]])
                finally:
                    os.close(reg_fd)

                rp, wp = os.pipe()
                os.write(wp, b"wipe-pipe-secret-value\n")
                os.close(wp)
                probe_pipe = []

                def _count_pipe_stat(p):
                    probe_pipe.append(str(p))
                    return os.lstat(p)

                try:
                    recorded.clear()
                    out_pp, err_pp = io.StringIO(), io.StringIO()
                    rc_pp = app.cli_main(
                        ["wipe", "--confirm-wipe", *nonint_args, "--set", "deployment.dry_run=true", "--secret-fd", f"test.password={rp}"],
                        environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                        stdout=out_pp,
                        stderr=err_pp,
                        state_stat=_count_pipe_stat,
                        wipe_runner=recorded.append,
                    )
                    self.assertEqual((rc_pp, out_pp.getvalue()), (78, ""), err_pp.getvalue())
                    self.assertEqual(json.loads(err_pp.getvalue())["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")
                    self.assertEqual(len(probe_pipe), 1, probe_pipe)
                    self.assertEqual(recorded, [])
                finally:
                    os.close(rp)
            recorded.clear()

            # Unsearchable deploy dir fails closed with CONFIG_READ_FAILED before calling docker
            def _raise_eacces(_p):
                raise PermissionError(errno.EACCES, "Permission denied")

            out_p, err_p = io.StringIO(), io.StringIO()
            rc_p = app.cli_main(
                ["wipe", "--confirm-wipe"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_p,
                stderr=err_p,
                state_stat=_raise_eacces,
                wipe_runner=recorded.append,
            )
            self.assertEqual((rc_p, out_p.getvalue()), (2, ""))
            self.assertEqual(json.loads(err_p.getvalue())["error"]["code"], "CONFIG_READ_FAILED")
            self.assertEqual(recorded, [])

            # Conflicts and standalone flags rejected cleanly
            for conflict_argv in (
                ["wipe", "--print-config"],
                ["--print-config", "wipe"],
                ["wipe", "--confirm-wipe", "--dump-defaults"],
                ["--confirm-wipe", "--dump-defaults"],
            ):
                oc, ec = io.StringIO(), io.StringIO()
                rc_k = app.cli_main(conflict_argv, environ={"HOME": str(root)}, stdout=oc, stderr=ec)
                self.assertEqual((rc_k, oc.getvalue()), (2, ""), conflict_argv)
                self.assertEqual(json.loads(ec.getvalue())["error"]["code"], "CONFLICTING_ARGUMENT", conflict_argv)

            for orphan_argv in (["--confirm-wipe"], ["--yes"]):
                oo, eo = io.StringIO(), io.StringIO()
                rc_o = app.cli_main(orphan_argv, environ={"HOME": str(root)}, stdout=oo, stderr=eo)
                self.assertEqual((rc_o, oo.getvalue()), (2, ""), orphan_argv)
                self.assertEqual(json.loads(eo.getvalue())["error"]["code"], "UNKNOWN_ARGUMENT", orphan_argv)

    def test_dl35_bundled_wipe_and_host_bind_ownership_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            st = schema._blank_state()
            schema.apply_value(st, "deployment.project_name", "proj_bind_ok", "tui", environ={})
            schema.save_state(st, deploy_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})

            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake = bin_dir / "docker"
            managed = root / "managed-container"
            log = root / "docker.log"
            managed.write_text("running", encoding="utf-8")
            install_authority_docker(fake)
            project_root = deploy_dir / "secrets" / "proj_bind_ok"
            project_root.mkdir(mode=0o700, parents=True)
            (project_root / "deploy-local.compose.yml").write_text("name: proj_bind_ok\nservices: {}\n")

            bind = root / "host-bind"
            bind.mkdir(mode=0o700)
            preserved = [
                bind / "payload.dat",
                bind / ".mega2-scope.json",
                bind / ".mega2-owner-postgres-abc.json",
            ]
            for item in preserved:
                item.write_text(item.name + "\n", encoding="utf-8")
            before = {item: item.read_bytes() for item in preserved}

            env = deploy_env(
                root,
                PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                MEGA2_DEPLOY_DIR=str(deploy_dir),
                FAKE_DOCKER_LOG=str(log),
                FAKE_MANAGED_CONTAINER=str(managed),
            )

            refused = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--yes"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertEqual(json.loads(refused.stderr)["error"]["code"], "WIPE_CONFIRMATION_REQUIRED")
            self.assertTrue(managed.exists())
            self.assertFalse(log.exists())

            confirmed = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--yes", "--confirm-wipe"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
            self.assertFalse(managed.exists())
            self.assertIn("compose -p proj_bind_ok down -v", log.read_text(encoding="utf-8"))
            self.assertTrue(bind.is_dir())
            for item, content in before.items():
                self.assertTrue(item.exists())
                self.assertEqual(item.read_bytes(), content)

    def test_dl35_bundled_secret_channels_no_tty_noninteractive_and_perf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            path, secret = self.make_secret_file(root, secret="bundle-secret-not-for-output")
            env = deploy_env(root)
            file_spec = "test.password=" + str(path)

            printed = subprocess.run(
                ["bash", str(DEPLOY), "--secret-file", file_spec, "--print-config"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(printed.returncode, 0, printed.stderr)
            self.assertNotIn(secret, printed.stdout + printed.stderr)
            doc = json.loads(printed.stdout)
            self.assertEqual(doc["values"]["test.password"], "<redacted>")
            self.assertEqual(doc["provenance"]["test.password"], "secret-file")

            # Bundled --secret-fd with regular file AND with pipe
            fd = os.open(path, os.O_RDONLY)
            try:
                fd_spec = "test.password=" + str(fd)
                piped = subprocess.run(
                    ["bash", str(DEPLOY), "--secret-fd", fd_spec, "--print-config"],
                    cwd=STAGE,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    pass_fds=(fd,),
                )
            finally:
                os.close(fd)
            self.assertEqual(piped.returncode, 0, piped.stderr)
            self.assertNotIn(secret, piped.stdout + piped.stderr)
            self.assertEqual(json.loads(piped.stdout)["provenance"]["test.password"], "secret-fd")

            path.chmod(0o644)
            bad_fd = os.open(path, os.O_RDONLY)
            try:
                bad_fd_run = subprocess.run(
                    ["bash", str(DEPLOY), "--secret-fd", f"test.password={bad_fd}", "--print-config"],
                    cwd=STAGE,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    pass_fds=(bad_fd,),
                )
            finally:
                os.close(bad_fd)
                path.chmod(0o600)
            self.assertEqual((bad_fd_run.returncode, bad_fd_run.stdout), (2, ""))
            self.assertNotIn(secret, bad_fd_run.stdout + bad_fd_run.stderr)
            self.assertEqual(json.loads(bad_fd_run.stderr)["error"]["code"], "INSECURE_SECRET_FILE")

            r_pipe, w_pipe = os.pipe()
            try:
                os.write(w_pipe, b"bundled-pipe-secret-xyz\n")
                os.close(w_pipe)
                w_pipe = -1
                pipe_run = subprocess.run(
                    ["bash", str(DEPLOY), "--secret-fd", f"secrets.auth_secret={r_pipe}", "--print-config"],
                    cwd=STAGE,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    pass_fds=(r_pipe,),
                )
            finally:
                os.close(r_pipe)
                if w_pipe >= 0:
                    os.close(w_pipe)
            self.assertEqual(pipe_run.returncode, 0, pipe_run.stderr)
            self.assertNotIn("bundled-pipe-secret-xyz", pipe_run.stdout + pipe_run.stderr)
            self.assertEqual(json.loads(pipe_run.stdout)["provenance"]["secrets.auth_secret"], "secret-fd")

            fifo_path = root / "bundled-secret.fifo"
            os.mkfifo(fifo_path, 0o600)
            t_fifo = time.monotonic()
            fifo_run = subprocess.run(
                [
                    "bash",
                    "-c",
                    'fifo="$1"; deploy="$2"; (printf "bundled-named-fifo-secret\\n" > "$fifo") & wp=$!; '
                    '"$deploy" --secret-fd test.password=3 --print-config 3<"$fifo"; rc=$?; wait "$wp"; exit "$rc"',
                    "_",
                    str(fifo_path),
                    str(DEPLOY),
                ],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(fifo_run.returncode, 0, fifo_run.stderr)
            self.assertLess(time.monotonic() - t_fifo, 4.0)
            self.assertNotIn("bundled-named-fifo-secret", fifo_run.stdout + fifo_run.stderr)
            self.assertEqual(json.loads(fifo_run.stdout)["provenance"]["test.password"], "secret-fd")

            # Bundled bash -s stdin invocation with FDs 3..N-1 occupied across 1023/1024 boundary
            high_fd_script = (
                "import json, os, pathlib, resource, subprocess, sys, time\n"
                "root = pathlib.Path(sys.argv[1])\n"
                "deploy = pathlib.Path(sys.argv[2])\n"
                "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
                "assert hard > 1040, f'RLIMIT_NOFILE hard limit too low: {hard}'\n"
                "if soft < 1100:\n"
                "    resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 2048), hard))\n"
                "deploy_bytes = deploy.read_bytes()\n"
                "for target_n in (1023, 1024):\n"
                "    for nb in (False, True):\n"
                "        for case_name, payload, exp_rc, exp_code in (\n"
                "            ('imm', b'high-fd-bundle-secret\\n', 0, None),\n"
                "            ('del-empty', b'', 2, 'INVALID_SECRET_ENCODING'),\n"
                "            ('late', b'high-fd-late-secret\\n', 0, None),\n"
                "        ):\n"
                "            fifo = root / f'bash-s-{target_n}-{nb}-{case_name}.fifo'\n"
                "            marker = root / f'bash-s-{target_n}-{nb}-{case_name}.ready'\n"
                "            os.mkfifo(fifo, 0o600)\n"
                "            fd3 = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)\n"
                "            assert fd3 == 3, fd3\n"
                "            if case_name == 'imm':\n"
                "                writer_code = 'import os, sys; f=os.open(sys.argv[1], os.O_WRONLY); os.write(f, b\"high-fd-bundle-secret\\\\n\"); os.close(f)'\n"
                "            elif case_name == 'del-empty':\n"
                "                writer_code = 'import os, pathlib, sys, time; f=os.open(sys.argv[1], os.O_WRONLY); pathlib.Path(sys.argv[2]).write_text(\"ok\"); time.sleep(0.25); os.close(f)'\n"
                "            else:\n"
                "                writer_code = 'import os, sys, time; time.sleep(0.4); f=os.open(sys.argv[1], os.O_WRONLY); os.write(f, b\"high-fd-late-secret\\\\n\"); os.close(f)'\n"
                "            w = subprocess.Popen([sys.executable, '-I', '-B', '-c', writer_code, str(fifo), str(marker)])\n"
                "            if case_name == 'imm':\n"
                "                assert w.wait(timeout=10) == 0\n"
                "            elif case_name == 'del-empty':\n"
                "                dl = time.monotonic() + 5.0\n"
                "                while not marker.exists():\n"
                "                    assert time.monotonic() < dl\n"
                "                    time.sleep(0.01)\n"
                "            if not nb:\n"
                "                os.set_blocking(fd3, True)\n"
                "            dn = os.open(os.devnull, os.O_RDONLY)\n"
                "            fillers = [dn]\n"
                "            while fillers[-1] < target_n - 1:\n"
                "                fillers.append(os.dup(dn))\n"
                "            t0 = time.monotonic()\n"
                "            p = subprocess.run(\n"
                "                ['bash', '-s', '--', '--secret-fd', 'test.password=3', '--print-config'],\n"
                "                input=deploy_bytes,\n"
                "                capture_output=True,\n"
                "                timeout=30,\n"
                "                pass_fds=tuple(range(3, target_n)),\n"
                "            )\n"
                "            dt = time.monotonic() - t0\n"
                "            assert w.wait(timeout=10) == 0\n"
                "            os.close(fd3)\n"
                "            for x in fillers:\n"
                "                os.close(x)\n"
                "            out = p.stdout.decode('utf-8', errors='replace')\n"
                "            err = p.stderr.decode('utf-8', errors='replace')\n"
                "            assert p.returncode == exp_rc, (target_n, nb, case_name, p.returncode, err)\n"
                "            assert dt < 4.0, (target_n, nb, case_name, dt)\n"
                "            if exp_code is None:\n"
                "                assert payload.strip().decode() not in (out + err)\n"
                "                assert json.loads(out)['provenance']['test.password'] == 'secret-fd'\n"
                "            else:\n"
                "                assert out == '' and json.loads(err)['error']['code'] == exp_code, (target_n, nb, case_name, out, err)\n"
            )
            hi_bash_run = subprocess.run(
                [sys.executable, "-I", "-B", "-c", high_fd_script, str(root), str(DEPLOY)],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(hi_bash_run.returncode, 0, hi_bash_run.stderr)

            # Detached from controlling terminal (`start_new_session=True`, no `/dev/tty`)
            deploy_dir = root / "ni-deploy"
            deploy_dir.mkdir(mode=0o700)
            st = schema._blank_state()
            schema.apply_value(st, "ui.lang", "en", "tui", environ={})
            state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            schema.save_state(st, state_path, environ={})
            before = state_path.read_bytes()

            invalid = subprocess.run(
                ["bash", str(DEPLOY), "--non-interactive", "--mode=invalid-test", "--unset", "ui.lang"],
                cwd=STAGE,
                env=deploy_env(root, MEGA2_DEPLOY_DIR=str(deploy_dir)),
                capture_output=True,
                text=True,
                start_new_session=True,
                timeout=60,
            )
            self.assertEqual((invalid.returncode, invalid.stdout), (2, ""))
            self.assertEqual(json.loads(invalid.stderr)["error"]["code"], "INVALID_VALUE")
            self.assertEqual(state_path.read_bytes(), before)

            fifo = root / "secret-fifo"
            os.mkfifo(fifo)
            started = time.monotonic()
            fifo_run = subprocess.run(
                ["bash", str(DEPLOY), "--secret-file", "test.password=" + str(fifo), "--print-config"],
                cwd=STAGE,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertLess(time.monotonic() - started, 15.0)
            self.assertEqual(fifo_run.returncode, 2)
            self.assertEqual(json.loads(fifo_run.stderr)["error"]["code"], "INVALID_SECRET_FILE")

            # Bundled out-of-range / 4301-digit FD returns INVALID_SECRET_FD (never OPERATION_FAILED)
            for bad_fd_val in ("2147483648", "9" * 4301):
                bad_fd_run = subprocess.run(
                    ["bash", str(DEPLOY), "--secret-fd", f"test.password={bad_fd_val}", "--print-config"],
                    cwd=STAGE,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((bad_fd_run.returncode, bad_fd_run.stdout), (2, ""), bad_fd_val[:20])
                bad_fd_doc = json.loads(bad_fd_run.stderr)["error"]
                self.assertEqual((bad_fd_doc["code"], bad_fd_doc.get("key")), ("INVALID_SECRET_FD", "test.password"))

            # Bundled wipe with --secret-fd (regular file + pipe) & dry-run returns exit 78 (single consumption)
            wipe_dep = root / "wipe-dep"
            wipe_dep.mkdir(mode=0o700)
            w_st = schema._blank_state()
            schema.apply_value(w_st, "deployment.project_name", "bundled_fd_proj", "tui", environ={})
            schema.save_state(w_st, wipe_dep / config_loader.DEFAULT_STATE_FILENAME, environ={})

            wfd = os.open(path, os.O_RDONLY)
            try:
                wfd_dr = subprocess.run(
                    ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--non-interactive", "--set", "deployment.dry_run=true", "--secret-fd", f"test.password={wfd}"],
                    cwd=STAGE,
                    env=deploy_env(root, MEGA2_DEPLOY_DIR=str(wipe_dep)),
                    capture_output=True,
                    text=True,
                    timeout=30,
                    pass_fds=(wfd,),
                )
            finally:
                os.close(wfd)
            self.assertEqual((wfd_dr.returncode, wfd_dr.stdout), (78, ""), wfd_dr.stderr)
            self.assertEqual(json.loads(wfd_dr.stderr)["error"]["code"], "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN")

            # Bundled wipe without explicit project_name refuses with WIPE_PROJECT_REQUIRED
            no_proj_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe"],
                cwd=STAGE,
                env=deploy_env(root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((no_proj_wipe.returncode, no_proj_wipe.stdout), (2, ""))
            self.assertEqual(json.loads(no_proj_wipe.stderr)["error"]["code"], "WIPE_PROJECT_REQUIRED")

            # Bundled wipe when docker reports 'Warning: No resource found to remove' exits 2 (WIPE_PROJECT_NOT_FOUND)
            miss_bin = root / "miss-bin"
            miss_bin.mkdir(mode=0o700)
            miss_docker = miss_bin / "docker"
            miss_docker.write_text("#!/usr/bin/env bash\necho 'Warning: No resource found to remove' >&2\nexit 0\n", encoding="utf-8")
            miss_docker.chmod(0o700)
            install_wipe_docker(miss_docker, wipe_dep, "missing_proj")
            miss_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=missing_proj"],
                cwd=STAGE,
                env=deploy_env(root, PATH=str(miss_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((miss_wipe.returncode, miss_wipe.stdout), (2, ""))
            self.assertEqual(json.loads(miss_wipe.stderr)["error"]["code"], "WIPE_PROJECT_NOT_FOUND")

            # Bundled wipe never forwards raw docker output/secrets, decodes invalid UTF-8 cleanly, sets COMPOSE_DISABLE_ENV_FILE=1,
            # and checks residual containers, volumes, still-in-use, and verification command failures.
            err_bin = root / "err-bin"
            err_bin.mkdir(mode=0o700)
            canary = "canary-pw-must-not-leak-77"
            err_docker = err_bin / "docker"
            err_docker.write_text(
                "#!/usr/bin/env bash\n"
                "if [ \"${COMPOSE_DISABLE_ENV_FILE:-}\" != '1' ] || [ -n \"${MEGA2_TEST_PASSWORD:-}\" ]; then exit 99; fi\n"
                "printf 'permission denied: %s ' \"$TEST_CANARY\" >&2\n"
                "printf '\\142\\141\\144\\377\\n' >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            err_docker.chmod(0o700)
            install_wipe_docker(err_docker, wipe_dep, "err_proj")
            err_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=err_proj"],
                cwd=STAGE,
                env=deploy_env(
                    root,
                    PATH=str(err_bin) + os.pathsep + env["PATH"],
                    MEGA2_DEPLOY_DIR=str(wipe_dep),
                    MEGA2_TEST_PASSWORD=canary,
                    TEST_CANARY=canary,
                ),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((err_wipe.returncode, err_wipe.stdout), (2, ""))
            err_w_doc = json.loads(err_wipe.stderr)["error"]
            self.assertEqual(err_w_doc["code"], "WIPE_FAILED")
            self.assertIn("permission denied", err_w_doc["message"])
            self.assertNotIn(canary, err_wipe.stderr)

            raw_bin = root / "raw-bin"
            raw_bin.mkdir(mode=0o700)
            raw_docker = raw_bin / "docker"
            raw_docker.write_text("#!/usr/bin/env bash\nprintf 'secret-raw-text \\377\\n' >&2\nexit 1\n", encoding="utf-8")
            raw_docker.chmod(0o700)
            install_wipe_docker(raw_docker, wipe_dep, "raw_proj")
            raw_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=raw_proj"],
                cwd=STAGE,
                env=deploy_env(root, PATH=str(raw_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((raw_wipe.returncode, raw_wipe.stdout), (2, ""))
            raw_doc = json.loads(raw_wipe.stderr)["error"]
            self.assertEqual(raw_doc["code"], "WIPE_FAILED")
            self.assertNotIn("secret-raw-text", raw_wipe.stderr)

            for cat_name, err_line, exp_phrase in (
                ("daemon", "Cannot connect to the Docker daemon at unix:///bad.sock", "Docker daemon unavailable."),
                ("cli", "docker: 'compose' command not found", "Docker CLI unavailable."),
            ):
                cat_bin = root / f"cat-{cat_name}-bin"
                cat_bin.mkdir(mode=0o700)
                cat_docker = cat_bin / "docker"
                cat_docker.write_text(
                    "#!/usr/bin/env bash\n"
                    f"if [ \"${{1:-}}\" = 'compose' ]; then echo {shlex.quote(err_line)} >&2; exit 1; fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                cat_docker.chmod(0o700)
                install_wipe_docker(cat_docker, wipe_dep, "cat_proj")
                cat_wipe = subprocess.run(
                    ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=cat_proj"],
                    cwd=STAGE,
                    env=deploy_env(root, PATH=str(cat_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((cat_wipe.returncode, cat_wipe.stdout), (2, ""), cat_name)
                cat_doc = json.loads(cat_wipe.stderr)["error"]
                self.assertEqual(cat_doc["code"], "WIPE_FAILED", cat_name)
                self.assertIn(exp_phrase, cat_doc["message"])

            inuse_bin = root / "inuse-bin"
            inuse_bin.mkdir(mode=0o700)
            inuse_docker = inuse_bin / "docker"
            inuse_docker.write_text("#!/usr/bin/env bash\necho 'Volume v1: Resource is still in use' >&2\nexit 0\n", encoding="utf-8")
            inuse_docker.chmod(0o700)
            install_wipe_docker(inuse_docker, wipe_dep, "inuse_proj")
            inuse_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=inuse_proj"],
                cwd=STAGE,
                env=deploy_env(root, PATH=str(inuse_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((inuse_wipe.returncode, inuse_wipe.stdout), (2, ""))
            self.assertEqual(json.loads(inuse_wipe.stderr)["error"]["code"], "WIPE_INCOMPLETE")

            left_bin = root / "left-bin"
            left_bin.mkdir(mode=0o700)
            left_docker = left_bin / "docker"
            left_docker.write_text(
                "#!/usr/bin/env bash\n"
                "if [ \"${1:-}\" = 'ps' ]; then echo 'leftover-c1'; fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            left_docker.chmod(0o700)
            install_wipe_docker(left_docker, wipe_dep, "left_proj")
            left_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=left_proj"],
                cwd=STAGE,
                env=deploy_env(root, PATH=str(left_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((left_wipe.returncode, left_wipe.stdout), (2, ""))
            self.assertEqual(json.loads(left_wipe.stderr)["error"]["code"], "WIPE_INCOMPLETE")

            # Empty `ps -aq` + non-empty `volume ls -q` detects leftover volume and logs exact label filter args
            vol_bin = root / "vol-bin"
            vol_bin.mkdir(mode=0o700)
            vol_log = root / "vol-docker.log"
            vol_docker = vol_bin / "docker"
            vol_docker.write_text(
                "#!/usr/bin/env bash\n"
                "printf '%s\\n' \"$*\" >> \"$VOL_DOCKER_LOG\"\n"
                "if [ \"${1:-}\" = 'volume' ] && [ \"${2:-}\" = 'ls' ]; then echo 'vol_proj_data'; fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            vol_docker.chmod(0o700)
            install_wipe_docker(vol_docker, wipe_dep, "vol_proj")
            vol_wipe = subprocess.run(
                ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=vol_proj"],
                cwd=STAGE,
                env=deploy_env(
                    root,
                    PATH=str(vol_bin) + os.pathsep + env["PATH"],
                    MEGA2_DEPLOY_DIR=str(wipe_dep),
                    VOL_DOCKER_LOG=str(vol_log),
                ),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((vol_wipe.returncode, vol_wipe.stdout), (2, ""))
            self.assertEqual(json.loads(vol_wipe.stderr)["error"]["code"], "WIPE_INCOMPLETE")
            logged_cmds = vol_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                logged_cmds,
                [
                    "compose -p vol_proj down -v",
                    "ps -aq --filter label=com.docker.compose.project=vol_proj",
                    "volume ls -q --filter label=com.docker.compose.project=vol_proj",
                ],
            )

            # Verification `ps -aq` and `volume ls -q` failures classify cleanly as WIPE_FAILED (even with bad UTF-8)
            for fail_sub in ("ps", "volume"):
                vf_bin = root / f"vf-{fail_sub}-bin"
                vf_bin.mkdir(mode=0o700)
                vf_docker = vf_bin / "docker"
                vf_docker.write_text(
                    "#!/usr/bin/env bash\n"
                    f"if [ \"${{1:-}}\" = '{fail_sub}' ]; then printf 'permission denied \\377\\n' >&2; exit 1; fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                vf_docker.chmod(0o700)
                install_wipe_docker(vf_docker, wipe_dep, "vf_proj")
                vf_wipe = subprocess.run(
                    ["bash", str(DEPLOY), "wipe", "--confirm-wipe", "--set", "deployment.project_name=vf_proj"],
                    cwd=STAGE,
                    env=deploy_env(root, PATH=str(vf_bin) + os.pathsep + env["PATH"], MEGA2_DEPLOY_DIR=str(wipe_dep)),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((vf_wipe.returncode, vf_wipe.stdout), (2, ""), fail_sub)
                vf_doc = json.loads(vf_wipe.stderr)["error"]
                self.assertEqual(vf_doc["code"], "WIPE_FAILED", fail_sub)
                self.assertIn("permission denied", vf_doc["message"])

            # In-process performance budget (< 50ms per secret read + noninteractive preflight)
            t0 = time.monotonic()
            for _ in range(10):
                p_out, p_err = io.StringIO(), io.StringIO()
                p_rc = app.cli_main(
                    ["--non-interactive", "--mode=storage-only", "--secret-file", file_spec, "--print-config"],
                    environ={"HOME": str(root)},
                    stdout=p_out,
                    stderr=p_err,
                )
                self.assertEqual(p_rc, 0, p_err.getvalue())
            elapsed_ms = (time.monotonic() - t0) * 1000.0 / 10.0
            self.assertLess(elapsed_ms, 50.0)


if __name__ == "__main__":
    unittest.main()
