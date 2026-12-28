import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

from gate_report import reconcile
from trusted_full_test import digest, prepare_snapshot, supervised


class GateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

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
