import json
import os
from pathlib import Path
import socket
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from gate_report import reconcile
from trusted_full_test import check_probe_tools, digest, extract_snapshot, prepare_snapshot, supervised


class GateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_host_probe_clients_checked_before_opening_bridge(self):
        with mock.patch.dict(os.environ, PATH=str(self.root)):
            with self.assertRaisesRegex(RuntimeError, "psql"):
                check_probe_tools()
            psql = self.root / "psql"
            psql.write_text("#!/bin/sh\nexit 1\n")
            psql.chmod(0o700)
            with self.assertRaisesRegex(RuntimeError, "psql"):
                check_probe_tools()
            psql.write_text('#!/bin/sh\ntest "$1" = "--version"\n')
            with self.assertRaisesRegex(RuntimeError, "curl"):
                check_probe_tools()

    def test_source_binding_rejects_drift_and_links(self):
        src = self.root / "BUCK"
        src.write_text("A")
        first = digest(self.root)
        (self.root / "buck-out").mkdir()
        (self.root / "buck-out/out").write_text("ignored output")
        self.assertEqual(first, digest(self.root))
        src.write_text("B")
        self.assertNotEqual(first, digest(self.root))
        (self.root / "link").symlink_to(src)
        with self.assertRaises(ValueError):
            digest(self.root)

    def test_private_snapshot_exposes_only_the_read_only_init_script(self):
        init = self.root / "docker/traces_pg_trgm_init.sql"
        init.parent.mkdir()
        private = self.root / "other.sql"
        private.write_text("not mounted")
        private.chmod(0o600)
        with self.assertRaises(ValueError):
            prepare_snapshot(self.root)
        init.symlink_to(private)
        with self.assertRaises(ValueError):
            prepare_snapshot(self.root)
        init.unlink()
        init.write_text("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        init.chmod(0o600)
        before = digest(self.root)
        self.assertEqual(prepare_snapshot(self.root), before)
        self.assertEqual(digest(self.root), before)
        self.assertEqual(init.stat().st_mode & 0o777, 0o644)
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)

    def test_relocated_snapshot_invalidates_embedded_cargo_manifest_dir(self):
        # Cargo fingerprints for a reused target can outlive a Git archive.
        # Rebuilding identical bytes in a second private directory must still
        # produce a binary that reads fixtures from the second directory.
        repo = self.root / "repo"
        repo.mkdir()
        sp.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "src").mkdir()
        (repo / "src/main.rs").write_text(
            'fn main() { println!("{}", env!("CARGO_MANIFEST_DIR")); }')
        (repo / "Cargo.toml").write_text(
            '[package]\nname="snapshot-test"\nversion="0.1.0"\nedition="2021"\n')
        sp.run(["git", "add", "."], cwd=repo, check=True)
        tree = sp.check_output(["git", "write-tree"], cwd=repo, text=True).strip()
        old = "2001-01-01T00:00:00Z"
        commit = sp.check_output(
            ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
             "commit-tree", tree, "-m", "fixture"], cwd=repo, text=True,
            env=dict(os.environ, GIT_AUTHOR_DATE=old, GIT_COMMITTER_DATE=old)).strip()
        target = self.root / "target"
        for _ in range(2):
            with tempfile.TemporaryDirectory(dir=self.root) as checkout:
                src = Path(checkout)
                extract_snapshot(commit, src, repo)
                sp.run(["cargo", "build", "--quiet", "--offline", "--target-dir", str(target)],
                       cwd=src, check=True)
                actual = sp.check_output([target / "debug/snapshot-test"], text=True).strip()
                self.assertEqual(actual, str(src))

    def test_missing_binary_fails_despite_clean_exit(self):
        data = {"rust-suites": {
            key: {"testcases": {"test": {"ignored": False}}}
            for key in ("mega2", "mega2::integration_traces")}}
        (self.root / "inventory.json").write_text(json.dumps(data))
        (self.root / "required.json").write_text('["test"]')
        (self.root / "seam.log").write_text(
            "test trace_typed_foo ... ok\ntest typed_offline_import::test ... ok\n")
        suite = '<testsuite name="mega2"><testcase name="test"/></testsuite>'
        xml = self.root / "nextest.xml"
        xml.write_text(f"<testsuites>{suite}</testsuites>")
        self.assertEqual(reconcile(self.root), 1)
        other = suite.replace("mega2", "mega2::integration_traces")
        xml.write_text(f"<testsuites>{suite}{other}</testsuites>")
        self.assertEqual(reconcile(self.root), 0)
        xml.write_text(f"<testsuites>{suite}{other.replace('/>', '><failure/></testcase>')}</testsuites>")
        self.assertEqual(reconcile(self.root), 1)

    def test_cancel_and_timeout_reap_detached_descendants(self):
        path = self.root / "tools/buck2"
        path.mkdir(parents=True)
        script = path / "repository_gates.sh"
        script.write_text("setsid sleep 120 &\necho $! > pid\nwait\n")
        for cancel in (False, True):
            peer, client = socket.socketpair()
            with peer, client:
                if cancel:
                    import threading
                    timer = threading.Timer(0.5, client.close)
                    timer.start()
                with self.assertRaises(ConnectionAbortedError if cancel else TimeoutError):
                    supervised(peer, self.root, self.root, os.environ.copy(), 2 if cancel else 1)
                pid = int((self.root / "pid").read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                (self.root / "pid").unlink()


if __name__ == "__main__":
    unittest.main()
