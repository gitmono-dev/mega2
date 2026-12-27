"""DL-86: private CA directory lifecycle, 398-day gate, 397-day leaf and --dry-run."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import options_schema as schema
from deploy_local.py import secrets_mgr as sm
from deploy_local.py import tls_gateway


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy-local.sh"


def _openssl(*args):
    return subprocess.run(
        ["openssl", *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _clean_env(extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "DL45_DRY_RUN", "MEGA2_TLS_DRY_RUN", "MEGA2_TLS_MODE")
    }
    env.update(extra)
    return env


class TlsAutoCaLifecycleTests(unittest.TestCase):
    def _storage_compose_file(self):
        # The isolated shard contains the builder but no checkout Compose files.
        state = schema.load_state(cli_values={
            "deployment.mode": "storage-only", "deployment.platform": "linux",
            "deployment.project_name": "alpha", "deployment.deploy_dir": str(self.tmp / "state"),
        })
        path = self.tmp / "linux-storage-only-compose.yml"
        path.write_text(json.dumps(compose_gen.build_model(state)), encoding="utf-8")
        return path

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "gateway"

    def _short_ca(self, days, root=None):
        target_root = self.root if root is None else root
        ca = target_root / "ca"
        ca.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(ca, 0o700)
        config = ca / "ca.cnf"
        config.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
            "[dn]\nCN=Short CA\n[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\n",
            encoding="utf-8",
        )
        key = ca / "key.pem"
        cert = ca / "ca.crt"
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days),
                 "-config", str(config), "-keyout", str(key), "-out", str(cert))
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
        config.unlink()
        return cert, key

    def test_dl86_init_creates_ca_root_with_0600_key(self):
        report = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(report["status"], "issued")
        ca_dir = self.root / "ca"
        ca_cert = ca_dir / "ca.crt"
        ca_key = ca_dir / "key.pem"
        self.assertTrue(ca_cert.is_file())
        self.assertEqual(stat.S_IMODE(ca_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(ca_key.stat().st_mode), 0o600)
        self.assertGreaterEqual(report["ca_remaining_days"], tls_gateway.CA_MIN_DAYS)
        self.assertEqual(report["leaf_days"], 397)

    def test_dl86_ca_key_and_dir_permissions_are_enforced(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        ca_dir = self.root / "ca"
        ca_key = ca_dir / "key.pem"
        os.chmod(ca_key, 0o640)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        self.assertEqual(caught.exception.code, "TLS_CA_KEY_PERMISSIONS")
        os.chmod(ca_key, 0o600)

        os.chmod(ca_dir, 0o755)
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as dir_caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(dir_caught.exception.code, "TLS_CA_DIR_PERMISSIONS")
        self.assertEqual(stat.S_IMODE(ca_dir.stat().st_mode), 0o755)

        os.chmod(ca_dir, 0o700)
        self.assertEqual(tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")["status"], "issued")

    def test_dl86_non_ca_and_invalid_window_issuer_refused_in_dry_run_and_live(self):
        # Codex P2-1: 730-day self-signed end-entity cert (CA:FALSE, digitalSignature) must be refused
        # in both dry_run=True (and _render_dry_run_preview) and dry_run=False before leaf generation.
        ca_dir = self.root / "ca"
        ca_dir.mkdir(mode=0o700, parents=True)
        os.chmod(ca_dir, 0o700)
        config = ca_dir / "ee.cnf"
        config.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ee\n"
            "[dn]\nCN=EndEntityNotCA\n[ee]\n"
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n",
            encoding="utf-8",
        )
        key = ca_dir / "key.pem"
        cert = ca_dir / "ca.crt"
        _openssl(
            "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "730",
            "-config", str(config), "-keyout", str(key), "-out", str(cert),
        )
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
        config.unlink()

        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_INVALID")
            self.assertFalse((self.root / "tls").exists())
            self.assertFalse((self.root / "tls-releases").exists())

        state = schema.load_state(
            cli_values={
                "deployment.deploy_dir": str(self.tmp / "deploy-p2-1"),
                "paths.secrets_dir": str(self.root),
                "access.scope": "external",
                "access.bind_ip": "127.0.0.1",
                "tls.mode": "auto-ca",
            }
        )
        with self.assertRaises(schema.ConfigError) as preview_err:
            app._render_dry_run_preview(state, {}, self.tmp)
        self.assertEqual(preview_err.exception.code, "TLS_CA_INVALID")

        # CA:TRUE without keyCertSign in keyUsage is also refused.
        config_badku = ca_dir / "badku.cnf"
        config_badku.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
            "[dn]\nCN=BadKU\n[ca]\n"
            "basicConstraints=critical,CA:TRUE\n"
            "keyUsage=critical,digitalSignature\n",
            encoding="utf-8",
        )
        _openssl(
            "req", "-x509", "-new", "-key", str(key), "-days", "730",
            "-config", str(config_badku), "-out", str(cert),
        )
        os.chmod(cert, 0o644)
        config_badku.unlink()
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as ku_caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(ku_caught.exception.code, "TLS_CA_INVALID")
            self.assertFalse((self.root / "tls").exists())

        # Valid CA:TRUE with notBefore in the future (or expired) is refused before leaf generation.
        ca_work = self.tmp / "ca-window-work"
        (ca_work / "newcerts").mkdir(parents=True, mode=0o700)
        (ca_work / "index.txt").write_text("", encoding="utf-8")
        (ca_work / "serial").write_text("01\n", encoding="utf-8")
        req_cfg = ca_work / "req.cnf"
        req_cfg.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\n"
            "[dn]\nCN=WindowCA\n[ca_ext]\n"
            "basicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\n",
            encoding="utf-8",
        )
        ca_cfg = ca_work / "ca.cnf"
        ca_cfg.write_text(
            "[ ca ]\ndefault_ca = CA_default\n"
            "[ CA_default ]\n"
            f"dir = {ca_work}\n"
            "database = $dir/index.txt\n"
            "new_certs_dir = $dir/newcerts\n"
            f"private_key = {key}\n"
            "serial = $dir/serial\n"
            "default_md = sha256\n"
            "policy = policy_any\n"
            "email_in_dn = no\n"
            "unique_subject = no\n"
            "[ policy_any ]\ncommonName = supplied\n",
            encoding="utf-8",
        )
        csr = ca_work / "window.csr"
        _openssl("req", "-new", "-key", str(key), "-config", str(req_cfg), "-out", str(csr))
        for start_ts, end_ts in (("20990101000000Z", "21020101000000Z"), ("20200101000000Z", "20210101000000Z")):
            _openssl(
                "ca", "-batch", "-selfsign", "-config", str(ca_cfg),
                "-extfile", str(req_cfg), "-extensions", "ca_ext",
                "-in", str(csr), "-out", str(cert),
                "-startdate", start_ts, "-enddate", end_ts,
            )
            os.chmod(cert, 0o644)
            is_expired = start_ts.startswith("2020")
            if is_expired:
                self.assertLessEqual(tls_gateway.ca_remaining_days(cert), 0)
            for dry in (True, False):
                stderr_buf = io.StringIO()
                with self.assertRaises(sm.Refusal) as win_caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry, stderr=stderr_buf)
                if is_expired:
                    self.assertEqual(win_caught.exception.code, "TLS_CA_RENEWAL_BLOCKED")
                    warn_doc = json.loads(stderr_buf.getvalue())["warning"]
                    self.assertEqual(warn_doc["code"], "TLS_CA_EXPIRY_WARNING")
                    self.assertLessEqual(warn_doc["remaining_days"], 0)
                    self.assertEqual(warn_doc["required_days"], tls_gateway.CA_MIN_DAYS)
                    self.assertEqual(warn_doc["ca_file"], str(cert.resolve()))
                else:
                    self.assertEqual(win_caught.exception.code, "TLS_CA_INVALID")
                self.assertFalse((self.root / "tls").exists())
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        wiz_proc = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; make_tmp; _dl86_run_auto_ca_gate "$2" 127.0.0.1 "" ""',
                "bash", str(DEPLOY), str(self.root),
            ],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(wiz_proc.returncode, 0)
        self.assertIn("TLS_CA_EXPIRY_WARNING", wiz_proc.stderr)
        self.assertIn("TLS_CA_RENEWAL_BLOCKED", wiz_proc.stderr)
        self.assertIn("less than 398 days remaining", wiz_proc.stderr)
        self.assertFalse((self.root / "tls").exists())

    def test_dl86_ca_key_pairing_is_verified_before_reissue(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        ca_key = self.root / "ca" / "key.pem"
        other = self.root / "other.key"
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
                 "-subj", "/CN=other", "-keyout", str(other), "-out", str(self.root / "other.crt"))
        os.replace(other, ca_key)
        os.chmod(ca_key, 0o600)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        self.assertEqual(caught.exception.code, "TLS_CA_KEY_MISMATCH")

    def test_dl86_partial_ca_state_refuses_without_rotating_trust_root(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        ca_cert = self.root / "ca" / "ca.crt"
        ca_key = self.root / "ca" / "key.pem"
        surviving_key = ca_key.read_bytes()
        ca_cert.unlink()
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_INCOMPLETE")
            self.assertEqual(ca_key.read_bytes(), surviving_key)
            self.assertFalse(ca_cert.exists())

        other_root = self.tmp / "gateway-cert-only"
        short_cert, short_key = self._short_ca(30, root=other_root)
        surviving_cert = short_cert.read_bytes()
        short_key.unlink()
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(other_root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_INCOMPLETE")
            self.assertEqual(short_cert.read_bytes(), surviving_cert)
            self.assertFalse(short_key.exists())

    def test_dl86_short_lived_ca_warns_blocks_and_pins_398_boundary(self):
        self._short_ca(30)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/tls_gateway.py"),
             "auto-ca", "--root", str(self.root), "--bind", "127.0.0.1"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 2)
        warning = json.loads(proc.stderr.strip().splitlines()[0])
        self.assertEqual(warning["warning"]["code"], "TLS_CA_EXPIRY_WARNING")
        self.assertLess(warning["warning"]["remaining_days"], 398)
        error = json.loads(proc.stderr.strip().splitlines()[-1])
        self.assertEqual(error["error"]["code"], "TLS_CA_RENEWAL_BLOCKED")
        short_err = io.StringIO()
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", stderr=short_err)
        self.assertEqual(caught.exception.code, "TLS_CA_RENEWAL_BLOCKED")
        self.assertEqual(json.loads(short_err.getvalue().strip())["warning"]["code"], "TLS_CA_EXPIRY_WARNING")
        self.assertFalse((self.root / "tls" / "server.crt").exists())

        # Exact boundary: -days 398 leaves 397 whole days + fraction (< 398) -> blocked;
        # -days 399 leaves 398 whole days + fraction (>= 398) -> allowed.
        b397_root = self.tmp / "boundary-397"
        b397_cert, _ = self._short_ca(398, root=b397_root)
        self.assertEqual(tls_gateway.ca_remaining_days(b397_cert), 397)
        err_buf = io.StringIO()
        with self.assertRaises(sm.Refusal) as b397_caught:
            tls_gateway.ensure_auto_ca(b397_root, "127.0.0.1", stderr=err_buf)
        self.assertEqual(b397_caught.exception.code, "TLS_CA_RENEWAL_BLOCKED")
        b397_warn = json.loads(err_buf.getvalue().strip())
        self.assertEqual(b397_warn["warning"]["code"], "TLS_CA_EXPIRY_WARNING")
        self.assertEqual(b397_warn["warning"]["remaining_days"], 397)

        b398_root = self.tmp / "boundary-398"
        b398_cert, _ = self._short_ca(399, root=b398_root)
        self.assertEqual(tls_gateway.ca_remaining_days(b398_cert), 398)
        ok = tls_gateway.ensure_auto_ca(b398_root, "127.0.0.1")
        self.assertEqual(ok["status"], "issued")

    def test_dl86_leaf_passes_strict_x509_handshake(self):
        hostname = "gateway.example.test"
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", hostname)
        leaf = self.root / "tls" / "server.crt"
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(leaf, self.root / "tls" / "key.pem")
        client = tls_gateway.strict_context(str(self.root / "ca" / "ca.crt"))
        if sys.version_info >= (3, 13):
            self.assertTrue(client.verify_flags & ssl.VERIFY_X509_STRICT)
        client.verify_flags |= ssl.VERIFY_X509_STRICT

        def serve(sock):
            with server.wrap_socket(sock, server_side=True) as conn:
                conn.sendall(b"ok")

        left, right = socket.socketpair()
        with left, right, ThreadPoolExecutor(max_workers=1) as pool:
            left.settimeout(5)
            right.settimeout(5)
            peer = pool.submit(serve, left)
            with client.wrap_socket(right, server_hostname=hostname) as conn:
                self.assertEqual(conn.recv(2), b"ok")
            peer.result()
        profile = _openssl("x509", "-in", str(leaf), "-noout", "-text").stdout
        self.assertIn("X509v3 Authority Key Identifier", profile)
        self.assertIn("X509v3 Subject Key Identifier", profile)

    def test_dl86_leaf_is_issued_for_397_days_verified_san_and_unique_serial(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        leaf = self.root / "tls" / "server.crt"
        leaf_key = self.root / "tls" / "key.pem"
        ca_cert = self.root / "ca" / "ca.crt"
        self.assertTrue(leaf.is_file())
        self.assertEqual(stat.S_IMODE(leaf_key.stat().st_mode), 0o600)
        _openssl("verify", "-purpose", "sslserver", "-CAfile", str(ca_cert), str(leaf))
        decoded = ssl._ssl._test_decode_cert(str(leaf))
        sans = set(decoded.get("subjectAltName", ()))
        self.assertIn(("IP Address", "127.0.0.1"), sans)
        self.assertIn(("DNS", "gateway.example.test"), sans)

        ok = subprocess.run(["openssl", "x509", "-in", str(leaf), "-noout", "-checkend",
                             str(396 * 86400)], capture_output=True)
        self.assertEqual(ok.returncode, 0)
        too_long = subprocess.run(["openssl", "x509", "-in", str(leaf), "-noout", "-checkend",
                                   str(398 * 86400)], capture_output=True)
        self.assertNotEqual(too_long.returncode, 0)
        dates_out = _openssl("x509", "-in", str(leaf), "-noout", "-dates").stdout.splitlines()
        not_before_str = next(line.split("=", 1)[1].strip() for line in dates_out if line.startswith("notBefore="))
        not_after_str = next(line.split("=", 1)[1].strip() for line in dates_out if line.startswith("notAfter="))
        not_before_dt = datetime.strptime(not_before_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        not_after_dt = datetime.strptime(not_after_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        self.assertEqual(int((not_after_dt - not_before_dt).total_seconds()), 397 * 86400)

        first_serial = _openssl("x509", "-in", str(leaf), "-noout", "-serial").stdout.strip()
        first_issuer = _openssl("x509", "-in", str(leaf), "-noout", "-issuer").stdout.strip()
        first_key_bytes = leaf_key.read_bytes()

        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        second_serial = _openssl("x509", "-in", str(leaf), "-noout", "-serial").stdout.strip()
        second_issuer = _openssl("x509", "-in", str(leaf), "-noout", "-issuer").stdout.strip()
        self.assertEqual(first_issuer, second_issuer)
        self.assertNotEqual(first_serial, "serial=01")
        self.assertNotEqual(second_serial, "serial=01")
        self.assertNotEqual(first_serial, second_serial)
        self.assertNotEqual(leaf_key.read_bytes(), first_key_bytes)

    def test_dl86_conflicting_ca_key_and_symlink_paths_fail_closed(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        conflict = self.root / "ca" / "ca.key"
        conflict.write_text("conflict", encoding="utf-8")
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_KEY_CONFLICT")
        conflict.unlink()

        # Dangling ca/ca.key symlink must still fail closed in both dry-run and live modes.
        os.symlink(str(self.tmp / "nonexistent-sibling"), conflict)
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_KEY_CONFLICT")
        conflict.unlink()

        # Symlinked leaf.ext target inside tls/ must fail closed without writing through link.
        ext_target = self.tmp / "outside-leaf.ext"
        os.symlink(str(ext_target), self.root / "tls" / "leaf.ext")
        with self.assertRaises(schema.ConfigError) as sym_leaf:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        self.assertEqual(sym_leaf.exception.code, "UNSAFE_PATH")
        self.assertFalse(ext_target.exists())
        (self.root / "tls" / "leaf.ext").unlink()

        # Symlinked ca/ directory must fail closed without writing outside root.
        sym_root = self.tmp / "sym-gateway"
        sym_root.mkdir(mode=0o700)
        outside_ca = self.tmp / "outside-ca"
        outside_ca.mkdir(mode=0o700)
        os.symlink(str(outside_ca), sym_root / "ca")
        with self.assertRaises(schema.ConfigError) as sym_ca:
            tls_gateway.ensure_auto_ca(sym_root, "127.0.0.1")
        self.assertEqual(sym_ca.exception.code, "UNSAFE_PATH")
        self.assertEqual(list(outside_ca.iterdir()), [])

        # Fresh root with conflicting ca/ca.key must abort before creating .tls-gateway.lock or chmodding root.
        fresh_root = self.tmp / "fresh-conflict-gateway"
        (fresh_root / "ca").mkdir(mode=0o700, parents=True)
        os.chmod(fresh_root, 0o755)
        (fresh_root / "ca" / "ca.key").write_text("conflict", encoding="utf-8")
        with self.assertRaises(sm.Refusal) as fresh_caught:
            tls_gateway.ensure_auto_ca(fresh_root, "127.0.0.1", dry_run=False)
        self.assertEqual(fresh_caught.exception.code, "TLS_CA_KEY_CONFLICT")
        self.assertEqual(sorted(p.name for p in fresh_root.iterdir()), ["ca"])
        self.assertEqual(sorted(p.name for p in (fresh_root / "ca").iterdir()), ["ca.key"])
        self.assertEqual(stat.S_IMODE(fresh_root.stat().st_mode), 0o755)

        # Empty root and invalid bind must be refused cleanly.
        with self.assertRaises(sm.Refusal) as root_err:
            tls_gateway.ensure_auto_ca("", "127.0.0.1")
        self.assertEqual(root_err.exception.code, "TLS_ROOT_REQUIRED")
        with self.assertRaises(sm.Refusal) as bind_err:
            tls_gateway.ensure_auto_ca(self.root, "not-an-ip")
        self.assertEqual(bind_err.exception.code, "TLS_BIND_ADDRESS_INVALID")

    def test_dl86_failed_leaf_signing_preserves_existing_pair_and_cleans_up(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        leaf_cert = self.root / "tls" / "server.crt"
        leaf_key = self.root / "tls" / "key.pem"
        orig_cert = leaf_cert.read_bytes()
        orig_key = leaf_key.read_bytes()

        real_openssl = tls_gateway._openssl
        calls = []

        def fail_on_x509(error_code, *args):
            calls.append(args[0] if args else "")
            if args and args[0] == "x509" and error_code == "TLS_LEAF_CREATE_FAILED":
                raise sm.Refusal("TLS_LEAF_CREATE_FAILED")
            return real_openssl(error_code, *args)

        with patch.object(tls_gateway, "_openssl", side_effect=fail_on_x509):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertIn("req", calls)
        self.assertEqual(leaf_cert.read_bytes(), orig_cert)
        self.assertEqual(leaf_key.read_bytes(), orig_key)
        self.assertEqual(sorted(p.name for p in (self.root / "tls").iterdir()), ["key.pem", "server.crt"])
        self.assertFalse(any(p.name.startswith(".tls-stage-") for p in self.root.iterdir()))

    def test_dl86_dry_run_never_writes_the_persistent_ca_directory(self):
        report = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=True)
        self.assertEqual(report["status"], "would-initialize")
        self.assertFalse((self.root / "ca").exists())
        self.assertFalse(self.root.exists())

        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        ca_snap = {
            p.name: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted((self.root / "ca").iterdir())
        }
        tls_snap = {
            p.name: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted((self.root / "tls").iterdir())
        }
        dry = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=True)
        self.assertEqual(dry["status"], "validated")
        self.assertEqual(
            {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted((self.root / "ca").iterdir())},
            ca_snap,
        )
        self.assertEqual(
            {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted((self.root / "tls").iterdir())},
            tls_snap,
        )

    def test_dl86_cli_and_wizard_dry_run_validate_without_creating_ca(self):
        # Route 1: ./deploy-local.sh --dry-run on an external project with conflicting ca/ca.key.
        deploy_dir = self.tmp / "deploy-root"
        proj_dir = deploy_dir / "secrets" / "mega2"
        (proj_dir / "ca").mkdir(mode=0o700, parents=True)
        (proj_dir / "ca" / "ca.key").write_text("conflict", encoding="utf-8")
        state_file = deploy_dir / "deploy-state.json"
        state = schema.load_state(cli_values={
            "deployment.deploy_dir": str(deploy_dir),
            "deployment.project_name": "mega2",
            "access.scope": "external",
            "access.bind_ip": "192.0.2.24",
            "access.domain": "gateway.example.test",
        })
        schema.save_state(state, state_file)

        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_DIR": str(deploy_dir),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        cli_conflict = subprocess.run(
            [str(DEPLOY), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(cli_conflict.returncode, 2, cli_conflict.stderr)
        self.assertEqual(json.loads(cli_conflict.stderr)["error"]["code"], "TLS_CA_KEY_CONFLICT")
        self.assertFalse((proj_dir / "ca" / "ca.crt").exists())

        cli_print_conflict = subprocess.run(
            [str(DEPLOY), "--print-config", "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(cli_print_conflict.returncode, 2, cli_print_conflict.stderr)
        self.assertEqual(json.loads(cli_print_conflict.stderr)["error"]["code"], "TLS_CA_KEY_CONFLICT")
        self.assertFalse((proj_dir / "ca" / "ca.crt").exists())

        # Remove conflict: ./deploy-local.sh --dry-run succeeds and still writes nothing to ca/.
        (proj_dir / "ca" / "ca.key").unlink()
        cli_ok = subprocess.run(
            [str(DEPLOY), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr)
        cli_ok_doc = json.loads(cli_ok.stdout)
        self.assertEqual(cli_ok_doc["auto_ca_status"], "would-initialize")
        self.assertFalse((proj_dir / "ca" / "ca.crt").exists())
        self.assertFalse((proj_dir / "tls").exists())

        tls_gateway.ensure_auto_ca(proj_dir, "192.0.2.24", "gateway.example.test")
        cli_validated = subprocess.run(
            [str(DEPLOY), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(cli_validated.returncode, 0, cli_validated.stderr)
        self.assertEqual(json.loads(cli_validated.stdout)["auto_ca_status"], "validated")

        # Short-lived CA under ./deploy-local.sh --dry-run and --print-config --dry-run
        # emits TLS_CA_EXPIRY_WARNING, refuses with TLS_CA_RENEWAL_BLOCKED (rc 2), and leaves ca/ untouched.
        short_deploy = self.tmp / "short-deploy-root"
        short_proj = short_deploy / "secrets" / "mega2"
        self._short_ca(30, root=short_proj)
        short_state_file = short_deploy / "deploy-state.json"
        short_state = schema.load_state(cli_values={
            "deployment.deploy_dir": str(short_deploy),
            "deployment.project_name": "mega2",
            "access.scope": "external",
            "access.bind_ip": "192.0.2.24",
            "access.domain": "gateway.example.test",
        })
        schema.save_state(short_state, short_state_file)
        short_env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_DIR": str(short_deploy),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        ca_before = {
            p.name: p.read_bytes()
            for p in sorted((short_proj / "ca").iterdir())
        }
        for args in (["--dry-run"], ["--print-config", "--dry-run"]):
            with self.subTest(args=args):
                proc = subprocess.run(
                    [str(DEPLOY), *args],
                    env=short_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("TLS_CA_EXPIRY_WARNING", proc.stderr)
                self.assertIn("TLS_CA_RENEWAL_BLOCKED", proc.stderr)
                ca_after = {
                    p.name: p.read_bytes()
                    for p in sorted((short_proj / "ca").iterdir())
                }
                self.assertEqual(ca_after, ca_before)
                self.assertFalse((short_proj / "tls").exists())

        # Route 2: wizard apply_stack with MEGA2_TLS_MODE=auto-ca MEGA2_TLS_DRY_RUN=1 stops before signer.
        wiz_gw = self.tmp / "wiz-dry-gateway"
        wiz_env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
            "MEGA2_TLS_DRY_RUN": "1",
        })
        wiz_script = (
            'source "$1"; make_tmp; '
            'ACCESS=external; GATEWAY_DIR="$2"; BIND_IP=192.0.2.24; DOMAIN=gateway.example.test; '
            'GW_WEB=8443; GW_GIT=9443; GW_S3=10443; '
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack'
        )
        wiz_dry = subprocess.run(
            ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(wiz_gw)],
            env=wiz_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(wiz_dry.returncode, 0, wiz_dry.stderr)
        self.assertEqual(json.loads(wiz_dry.stdout.strip())["status"], "would-initialize")
        self.assertFalse(wiz_gw.exists())

        # Short-lived CA under wizard MEGA2_TLS_DRY_RUN=1 surfaces explicit 398-day warning.
        self._short_ca(30, root=wiz_gw)
        wiz_short = subprocess.run(
            ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(wiz_gw)],
            env=wiz_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(wiz_short.returncode, 0)
        self.assertIn("TLS_CA_EXPIRY_WARNING", wiz_short.stderr)
        localized = [
            line for line in wiz_short.stderr.splitlines()
            if line.strip() and not line.strip().startswith("{")
        ]
        self.assertTrue(
            any("less than 398 days remaining" in line and "398" in line for line in localized),
            wiz_short.stderr,
        )
        self.assertFalse((wiz_gw / "tls").exists())

        # Codex P2-2: wizard dry-run and prelock must never write dl86-gate.*/dl86-prelock.* into $GATEWAY_DIR/ca when TMPDIR overlaps.
        wiz_overlap = self.tmp / "wiz-dry-overlap"
        wiz_overlap_ca = wiz_overlap / "ca"
        wiz_overlap_ca.mkdir(mode=0o700, parents=True)
        overlap_script = (
            'source "$1"; make_tmp; '
            'ACCESS=external; GATEWAY_DIR="$2"; BIND_IP=192.0.2.24; DOMAIN=gateway.example.test; '
            'GW_WEB=8443; GW_GIT=9443; GW_S3=10443; '
            'export TMPDIR="$GATEWAY_DIR/ca"; '
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack'
        )
        wiz_overlap_proc = subprocess.run(
            ["bash", "-c", overlap_script, "bash", str(DEPLOY), str(wiz_overlap)],
            env=wiz_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(wiz_overlap_proc.returncode, 0, wiz_overlap_proc.stderr)
        self.assertEqual(json.loads(wiz_overlap_proc.stdout.strip())["status"], "would-initialize")
        self.assertEqual(list(wiz_overlap_ca.iterdir()), [])
        self.assertEqual(stat.S_IMODE(wiz_overlap_ca.stat().st_mode), 0o700)

        # Also check direct gate/prelock invocation without prior make_tmp when TMPDIR="$GATEWAY_DIR/ca".
        direct_env = _clean_env({
            "TMPDIR": str(wiz_overlap_ca),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        direct_script = (
            'source "$1"; '
            'ACCESS=external; GATEWAY_DIR="$2"; BIND_IP=192.0.2.24; DOMAIN=gateway.example.test; '
            '_dl86_check_conflict_prelock "$GATEWAY_DIR"; '
            '_dl86_run_auto_ca_gate "$GATEWAY_DIR" "$BIND_IP" "$DOMAIN" 1'
        )
        direct_proc = subprocess.run(
            ["bash", "-c", direct_script, "bash", str(DEPLOY), str(wiz_overlap)],
            env=direct_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(direct_proc.returncode, 0, direct_proc.stderr)
        self.assertEqual(json.loads(direct_proc.stdout.strip())["status"], "would-initialize")
        self.assertEqual(list(wiz_overlap_ca.iterdir()), [])

    def test_dl86_bundled_auto_ca_wiring_and_single_gateway_mount(self):
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        script = 'source "$1"; dl86_auto_ca "$2" 127.0.0.1 gateway.example.test "$3"'
        ok = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(self.root), ""],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        payload = json.loads(ok.stdout)
        self.assertEqual(payload["status"], "issued")
        self.assertTrue((self.root / "tls" / "server.crt").is_file())

        dry_root = self.tmp / "gateway-dry"
        dry = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(dry_root), "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["status"], "would-initialize")
        self.assertFalse(dry_root.exists())

        # Single verified issuance feeds the actual /etc/mega-tls mount in gateway.json.
        ext_gw = self.tmp / "ext-gateway"
        eff_json = self.tmp / "effective.json"
        gw_json = self.tmp / "gateway.json"
        eff_json.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"published": 15433, "target": 5432}]},
                "redis": {"ports": [{"published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"published": 29000, "target": 9000}]},
                "mega2": {
                    "network_mode": "host",
                    "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"],
                    "environment": {},
                },
            }
        }), encoding="utf-8")
        gw_script = (
            'source "$1"; make_tmp; TUI_LOG="$TMP_DIR/tui.log"; '
            '_dl86_run_auto_ca_gate "$2" 192.0.2.24 gateway.example.test ""; '
            'DL86_GATEWAY_PREISSUED=1 run_py gateway "$3" "$4" "$2" 192.0.2.24 gateway.example.test 8443 9443 10443'
        )
        gw_run = subprocess.run(
            ["bash", "-c", gw_script, "bash", str(DEPLOY), str(ext_gw), str(eff_json), str(gw_json)],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(gw_run.returncode, 0, gw_run.stderr)
        gw_doc = json.loads(gw_json.read_text(encoding="utf-8"))
        tls_mounts = [m for m in gw_doc["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"]
        self.assertEqual(len(tls_mounts), 1)
        mount_src = Path(tls_mounts[0]["source"]).resolve()
        self.assertEqual(mount_src.parent, (ext_gw / "tls-releases").resolve())
        self.assertTrue((mount_src / "server.crt").is_file())
        self.assertEqual((mount_src / "server.crt").read_bytes(), (ext_gw / "tls" / "server.crt").read_bytes())
        self.assertEqual(stat.S_IMODE((mount_src / "key.pem").stat().st_mode), 0o600)
        ext_gw_resolved = ext_gw.resolve()
        certs = sorted(p.resolve() for p in ext_gw_resolved.rglob("server.crt"))
        self.assertEqual(
            certs,
            sorted([(ext_gw_resolved / "tls" / "server.crt").resolve(), (mount_src / "server.crt").resolve()]),
        )
        _openssl("verify", "-purpose", "sslserver", "-CAfile", str(ext_gw / "ca" / "ca.crt"), str(mount_src / "server.crt"))

    def test_dl86_concurrent_writers_serialize_cleanly(self):
        race_root = self.tmp / "race-gateway"
        py_code = "import os, sys; sys.path.insert(0, os.getcwd()); from deploy_local.py import tls_gateway; sys.exit(tls_gateway.main(sys.argv[1:]))"
        p1 = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", py_code, "auto-ca", "--root", str(race_root), "--bind", "127.0.0.1"],
            cwd=str(ROOT / "scripts"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", py_code, "auto-ca", "--root", str(race_root), "--bind", "127.0.0.1"],
            cwd=str(ROOT / "scripts"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out1, err1 = p1.communicate(timeout=120)
        out2, err2 = p2.communicate(timeout=120)
        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        self.assertEqual(json.loads(out1)["status"], "issued")
        self.assertEqual(json.loads(out2)["status"], "issued")
        _openssl("verify", "-purpose", "sslserver", "-CAfile", str(race_root / "ca" / "ca.crt"), str(race_root / "tls" / "server.crt"))

    def _assert_live_pair(self, root):
        cert = root / "tls" / "server.crt"
        key = root / "tls" / "key.pem"
        public = _openssl("x509", "-in", str(cert), "-noout", "-pubkey").stdout
        derived = _openssl("pkey", "-in", str(key), "-passin", "pass:", "-pubout").stdout
        self.assertEqual(public, derived)
        self.assertEqual(sorted(p.name for p in (root / "tls").iterdir()), ["key.pem", "server.crt"])
        return cert.read_bytes(), key.read_bytes()

    def test_dl86_leaf_switch_failures_restore_previous_pair(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_swap = tls_gateway._swap_tls_generation
        tls_cert = self.root / "tls" / "server.crt"

        def fail_swap(left, right):
            self.assertTrue(tls_cert.is_file())
            raise OSError("injected swap failure")

        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=fail_swap):
            with self.assertRaises(OSError):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        cert, key = self._assert_live_pair(self.root)
        self.assertEqual(cert, orig_cert)
        self.assertEqual(key, orig_key)
        self.assertTrue(tls_cert.is_file())

        def swap_then_observe(left, right):
            self.assertTrue(tls_cert.is_file())
            real_swap(left, right)
            self.assertTrue(tls_cert.is_file())

        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=swap_then_observe):
            report = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(report["status"], "issued")
        self.assertTrue(tls_cert.is_file())
        orig_cert, orig_key = self._assert_live_pair(self.root)

        def fail_after(root_path, published_tls):
            self.assertTrue((Path(published_tls) / "server.crt").is_file())
            raise OSError("injected post-publication failure")

        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=fail_after):
            with self.assertRaises(OSError):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        cert, key = self._assert_live_pair(self.root)
        self.assertEqual(cert, orig_cert)
        self.assertEqual(key, orig_key)
        self.assertTrue(tls_cert.is_file())

    def test_dl86_symlinked_home_dry_run_resolves_ancestors(self):
        real_home = self.tmp / "real-home"
        real_home.mkdir()
        link_home = self.tmp / "link-home"
        link_home.symlink_to(real_home)
        root = link_home / ".mega2" / "secrets" / "mega2"
        report = tls_gateway.ensure_auto_ca(root, "192.0.2.10", dry_run=True)
        self.assertEqual(report["status"], "would-initialize")
        self.assertFalse((real_home / ".mega2" / "secrets" / "mega2" / "ca").exists())

        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(link_home),
            "MEGA2_DEPLOY_DIR": str(link_home / ".mega2"),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        proc = subprocess.run(
            [str(DEPLOY), "--set", "access.scope=external", "--set", "access.bind_ip=192.0.2.10", "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["auto_ca_status"], "would-initialize")
        self.assertFalse((real_home / ".mega2" / "secrets" / "mega2" / "ca").exists())

        project = real_home / "project-real"
        project.mkdir(mode=0o700)
        linked_project = real_home / "project-link"
        linked_project.symlink_to(project)
        with self.assertRaises(schema.ConfigError) as caught:
            tls_gateway.ensure_auto_ca(linked_project, "192.0.2.10", dry_run=True)
        self.assertEqual(caught.exception.code, "UNSAFE_PATH")

    def test_dl86_apply_stack_live_gate_and_preissued_san(self):
        gw_dir = self.tmp / "apply-auto-gw"
        tmp_dir = self.tmp / "apply-auto-tmp"
        tmp_dir.mkdir(mode=0o700)
        state = schema.load_state(
            cli_values={
                "deployment.mode": "storage-only",
                "deployment.platform": "linux",
                "deployment.project_name": "p1",
                "deployment.deploy_dir": str(self.tmp / "deploy-storage"),
            }
        )
        model = compose_gen.build_model(state)
        for service, spec in model["services"].items():
            spec.setdefault("image", f"fixture/{service}:1")
        model["services"]["mega2"].setdefault("environment", {}).update({"MEGA_RUSTFS__S3_PORT": "9000"})
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"].setdefault("rustfs", {}).setdefault(
            "ports", [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}]
        )
        effective_path = tmp_dir / "effective-fixture.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.tmp / "apply-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; printf 'services: {{}}\\n' >"$DL06_LABELS_FILE"; }}
dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' >"$DLWB_OVERRIDE_FILE"; }}
dl08_cedar_install_guard() {{ :; }}
run_builder() {{ echo unchanged; }}
dl_credentials() {{
  if [[ -n "${{ACTIVE_GATEWAY:-}}" && -f "${{ACTIVE_GATEWAY:-}}" ]]; then
    cp "$ACTIVE_GATEWAY" "$TMP_DIR/deploy-local.compose.yml.candidate"
  else
    printf 'services: {{}}\\n' >"$TMP_DIR/deploy-local.compose.yml.candidate"
  fi
  if [[ "${{1:-}}" == stage-candidate && -n "${{10:-}}" ]]; then
    cp "$TMP_DIR/deploy-local.compose.yml.candidate" "${{10}}/live-compose.json"
    python3 -I -B -c 'import hashlib, json, pathlib, sys; d=pathlib.Path(sys.argv[1]).read_bytes(); h=hashlib.sha256(d).hexdigest(); pathlib.Path(sys.argv[2]).write_text(json.dumps({{"live_compose_sha256": h}}), encoding="utf-8")' "${{10}}/live-compose.json" "${{10}}/stage-meta.json"
  fi
  return 0
}}
prepare_host_volume_dirs() {{ :; }}
remove_our_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{effective_path}"
    return 0
  fi
  return 0
}}
curl() {{
  if [[ "$*" == *"/api/openapi.json"* ]]; then
    printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'
    return 0
  fi
  return 0
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        ok = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        self.assertTrue((gw_dir / "ca" / "ca.crt").is_file())
        self._assert_live_pair(gw_dir)
        overlay = json.loads((tmp_dir / "gateway.json").read_text(encoding="utf-8"))
        mounts = [m for m in overlay["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"]
        self.assertEqual(len(mounts), 1)
        mount_src = Path(mounts[0]["source"]).resolve()
        self.assertEqual(mount_src.parent, (gw_dir / "tls-releases").resolve())
        self.assertEqual((mount_src / "server.crt").read_bytes(), (gw_dir / "tls" / "server.crt").read_bytes())
        issued_serial = _openssl("x509", "-in", str(gw_dir / "tls" / "server.crt"), "-noout", "-serial").stdout.strip()

        refused_dir = self.tmp / "apply-short-gw"
        refused_tmp = self.tmp / "apply-short-tmp"
        refused_tmp.mkdir(mode=0o700)
        self._short_ca(30, root=refused_dir)
        refused_script = str(refused_dir).join(script.split(str(gw_dir)))
        refused_script = str(refused_tmp).join(refused_script.split(str(tmp_dir)))
        refused_script = str(refused_tmp / "effective-fixture.json").join(refused_script.split(str(effective_path)))
        (refused_tmp / "effective-fixture.json").write_text(json.dumps(model), encoding="utf-8")
        refused = subprocess.run(["bash", "-c", refused_script], env=env, capture_output=True, text=True, timeout=180)
        self.assertNotEqual(refused.returncode, 0)
        localized = [
            line for line in refused.stderr.splitlines()
            if line.strip() and not line.strip().startswith("{")
        ]
        self.assertTrue(
            any("less than 398 days remaining" in line and "398" in line for line in localized),
            refused.stderr,
        )
        self.assertFalse((refused_dir / "tls" / "server.crt").exists())

        wrong = self.tmp / "wrong-san-gw"
        tls_gateway.ensure_auto_ca(wrong, "192.0.2.10", "gateway.example.test")
        wrong_serial = _openssl("x509", "-in", str(wrong / "tls" / "server.crt"), "-noout", "-serial").stdout.strip()
        gw_json = self.tmp / "wrong-san-gateway.json"
        gw_env = dict(env)
        gw_env["DL86_GATEWAY_PREISSUED"] = "1"
        gw_script = (
            'source "$1"; make_tmp; TUI_LOG="$TMP_DIR/tui.log"; '
            'DL86_GATEWAY_PREISSUED=1 run_py gateway "$2" "$3" "$4" 192.0.2.99 gateway.example.test 8443 9443 10443'
        )
        rerun = subprocess.run(
            ["bash", "-c", gw_script, "bash", str(DEPLOY), str(effective_path), str(gw_json), str(wrong)],
            env=gw_env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        new_serial = _openssl("x509", "-in", str(wrong / "tls" / "server.crt"), "-noout", "-serial").stdout.strip()
        self.assertNotEqual(new_serial, wrong_serial)
        decoded = ssl._ssl._test_decode_cert(str(wrong / "tls" / "server.crt"))
        self.assertIn(("IP Address", "192.0.2.99"), set(decoded.get("subjectAltName", ())))
        self.assertNotEqual(issued_serial, "")

    def test_dl86_nonempty_ca_dir_without_pair_refuses_dry_run_and_live(self):
        ca_dir = self.root / "ca"
        ca_dir.mkdir(mode=0o700, parents=True)
        os.chmod(self.root, 0o700)
        os.chmod(ca_dir, 0o700)
        notes = ca_dir / "notes.txt"
        notes.write_text("keep-me", encoding="utf-8")
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_INVALID")
            self.assertEqual(notes.read_text(encoding="utf-8"), "keep-me")
            self.assertFalse((ca_dir / "ca.crt").exists())
            self.assertFalse((self.root / "tls").exists())

    def test_dl86_legacy_0644_ca_key_is_refused_until_tightened(self):
        ca = self.root / "ca"
        ca.mkdir(mode=0o700, parents=True)
        os.chmod(self.root, 0o700)
        os.chmod(ca, 0o700)
        config = ca / "ca.cnf"
        config.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
            "[dn]\nCN=Legacy CA\n[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\n",
            encoding="utf-8",
        )
        key = ca / "key.pem"
        cert = ca / "ca.crt"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "800",
             "-config", str(config), "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )
        config.unlink()
        os.chmod(cert, 0o644)
        os.chmod(key, 0o644)
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_CA_KEY_PERMISSIONS")
            self.assertIn("chmod 600", str(caught.exception))
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o644)
        os.chmod(key, 0o600)
        report = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        self.assertEqual(report["status"], "issued")
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)

    def test_dl86_print_config_stays_read_only_and_dry_run_stdout_is_json(self):
        home = self.tmp / "print-home"
        home.mkdir()
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(home),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        printed = subprocess.run(
            [str(DEPLOY), "--print-config"],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(printed.returncode, 0, printed.stderr)
        json.loads(printed.stdout)
        self.assertFalse((home / ".mega2" / "secrets" / "mega2").exists())

        dry = subprocess.run(
            [str(DEPLOY), "--set", "access.scope=external", "--set", "access.bind_ip=192.0.2.10", "--dry-run"],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_doc = json.loads(dry.stdout)
        self.assertEqual(dry_doc["auto_ca_status"], "would-initialize")
        self.assertFalse((home / ".mega2" / "secrets" / "mega2" / "ca").exists())

        printed_dry = subprocess.run(
            [str(DEPLOY), "--print-config", "--dry-run", "--set", "access.scope=external", "--set", "access.bind_ip=192.0.2.10"],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(printed_dry.returncode, 0, printed_dry.stderr)
        self.assertEqual(json.loads(printed_dry.stdout)["auto_ca_status"], "would-initialize")

        # Plain --print-config with symlinked HOME (without --dry-run) stays read-only.
        real_sym_home = self.tmp / "print-real-home"
        real_sym_home.mkdir()
        link_sym_home = self.tmp / "print-link-home"
        link_sym_home.symlink_to(real_sym_home)
        sym_env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(link_sym_home),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })
        sym_printed = subprocess.run(
            [str(DEPLOY), "--print-config"],
            env=sym_env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(sym_printed.returncode, 0, sym_printed.stderr)
        json.loads(sym_printed.stdout)
        self.assertFalse((real_sym_home / ".mega2" / "secrets" / "mega2").exists())

    def test_dl86_interrupted_publication_keeps_tls_visible_and_surfaces_restore_failure(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        tls_cert = self.root / "tls" / "server.crt"

        def interrupt_after_activation(root_path, published_tls):
            self.assertTrue(tls_cert.is_file())
            raise OSError("injected interrupt after activation")

        with patch.object(tls_gateway, "_after_tls_activation", side_effect=interrupt_after_activation):
            with self.assertRaises(OSError):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        cert, key = self._assert_live_pair(self.root)
        self.assertEqual(cert, orig_cert)
        self.assertEqual(key, orig_key)
        self.assertTrue(tls_cert.is_file())

        def fail_restore(left, right):
            raise OSError("injected restore failure")

        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("post-publication")):
            with patch.object(tls_gateway, "_restore_previous_tls", side_effect=fail_restore):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertIn("could not be restored", str(caught.exception))
        self.assertTrue((self.root / tls_gateway._PENDING_AUTO_CA_NAME).is_file())
        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)

        # Retrying ensure_auto_ca without mocks refuses new issuance and preserves the displaced pair.
        with self.assertRaises(sm.Refusal) as retry_err:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(retry_err.exception.code, "TLS_ACTIVATION_PENDING")
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)

        # Explicit recovery restores orig pair, cleans pending record, and unblocks issuance.
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        self.assertFalse((self.root / tls_gateway._PENDING_AUTO_CA_NAME).exists())
        self.assertFalse(displaced_dirs[0].exists())
        cert_rec, key_rec = self._assert_live_pair(self.root)
        self.assertEqual(cert_rec, orig_cert)
        self.assertEqual(key_rec, orig_key)
        resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed["status"], "issued")

    def test_dl86_prelock_conflict_check_writes_no_lock_or_chmod_on_both_entrypoints(self):
        eff = self.tmp / "apply-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        env = _clean_env({"TMPDIR": str(self.tmp), "HOME": str(self.tmp), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1", "MEGA2_TLS_MODE": "auto-ca"})

        for kind in ("regular", "dangling_symlink"):
            with self.subTest(kind=kind):
                apply_gw = self.tmp / f"apply-conflict-gw-{kind}"
                (apply_gw / "ca").mkdir(mode=0o755, parents=True)
                os.chmod(apply_gw, 0o755)
                apply_conflict = apply_gw / "ca" / "ca.key"
                if kind == "regular":
                    apply_conflict.write_text("legacy", encoding="utf-8")
                else:
                    apply_conflict.symlink_to(self.tmp / f"missing-apply-ca-key-{kind}")
                tmp_dir = self.tmp / f"apply-conflict-tmp-{kind}"
                tmp_dir.mkdir(mode=0o700)
                apply_script = (
                    f'source "{DEPLOY}"; '
                    f'TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; GATEWAY_DIR="{apply_gw}"; '
                    'ACCESS="external"; MODE="storage"; PLATFORM="linux"; HOST_OS="linux"; '
                    'BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"; GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; '
                    'dl27_check_wizard_external_topology() { :; }; dl83_require_active_endpoints() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack'
                )
                res = subprocess.run(["bash", "-c", apply_script], env=env, capture_output=True, text=True, timeout=120)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("TLS_CA_KEY_CONFLICT", res.stderr)
                self.assertFalse((apply_gw / "install.lock").exists())
                self.assertFalse((apply_gw / ".tls-gateway.lock").exists())
                self.assertEqual(stat.S_IMODE(apply_gw.stat().st_mode), 0o755)
                self.assertEqual(list(apply_gw.glob("gateway-*")), [])

                direct_gw = self.tmp / f"direct-conflict-gw-{kind}"
                (direct_gw / "ca").mkdir(mode=0o755, parents=True)
                os.chmod(direct_gw, 0o755)
                direct_conflict = direct_gw / "ca" / "ca.key"
                if kind == "regular":
                    direct_conflict.write_text("legacy", encoding="utf-8")
                else:
                    direct_conflict.symlink_to(self.tmp / f"missing-direct-ca-key-{kind}")
                direct_out = self.tmp / f"direct-gw-{kind}.json"
                direct_res = subprocess.run(
                    ["bash", "-c", 'source "$1"; run_py gateway "$2" "$3" "$4" 192.0.2.10 gateway.example.test 8443 9443 10443',
                     "bash", str(DEPLOY), str(eff), str(direct_out), str(direct_gw)],
                    env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertNotEqual(direct_res.returncode, 0)
                self.assertIn("TLS_CA_KEY_CONFLICT", direct_res.stderr)
                self.assertFalse((direct_gw / ".tls-gateway.lock").exists())
                self.assertEqual(stat.S_IMODE(direct_gw.stat().st_mode), 0o755)
                self.assertEqual(list(direct_gw.glob("gateway-*")), [])
                self.assertFalse(direct_out.exists())

    def test_dl86_tls_releases_symlink_and_regular_file_refused_dry_and_live(self):
        sibling = self.tmp / "outside-releases"
        sibling.mkdir(mode=0o755)
        os.chmod(sibling, 0o755)
        sym_root = self.tmp / "sym-rel-root"
        sym_root.mkdir(mode=0o700)
        os.symlink(str(sibling), sym_root / "tls-releases")
        for dry in (True, False):
            with self.assertRaises(schema.ConfigError) as caught:
                tls_gateway.ensure_auto_ca(sym_root, "192.0.2.10", dry_run=dry)
            self.assertEqual(caught.exception.code, "UNSAFE_PATH")
            self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o755)
            self.assertEqual(list(sibling.iterdir()), [])
            self.assertFalse((sym_root / "tls").exists())

        file_root = self.tmp / "file-rel-root"
        file_root.mkdir(mode=0o700)
        rel_file = file_root / "tls-releases"
        rel_file.write_text("not-a-dir", encoding="utf-8")
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(file_root, "192.0.2.10", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
            self.assertEqual(rel_file.read_text(encoding="utf-8"), "not-a-dir")
            self.assertFalse((file_root / "tls").exists())

        cli = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/tls_gateway.py"),
             "auto-ca", "--root", str(file_root), "--bind", "192.0.2.10"],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(cli.returncode, 2)
        self.assertEqual(json.loads(cli.stderr)["error"]["code"], "TLS_LEAF_CREATE_FAILED")

    def test_dl86_unowned_tls_dir_entries_refused_preserving_custom_to_auto(self):
        root_keep = self.tmp / "unowned-tls"
        tls_gateway.ensure_auto_ca(root_keep, "192.0.2.10")
        keep = root_keep / "tls" / "keep.txt"
        keep.write_text("do-not-delete", encoding="utf-8")
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(root_keep, "192.0.2.10", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
            self.assertEqual(keep.read_text(encoding="utf-8"), "do-not-delete")

        empty_tls = self.tmp / "empty-tls-root"
        (empty_tls / "tls").mkdir(mode=0o700, parents=True)
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(empty_tls, "192.0.2.10", dry_run=dry)
            self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")

        # Valid custom-mode tls/ (server.crt + key.pem + ca.crt) transitions cleanly to auto-ca.
        trans = self.tmp / "custom-to-auto"
        tls_gateway.ensure_auto_ca(trans, "192.0.2.10")
        (trans / "tls" / "ca.crt").write_bytes((trans / "ca" / "ca.crt").read_bytes())
        dry_rep = tls_gateway.ensure_auto_ca(trans, "192.0.2.10", dry_run=True)
        self.assertEqual(dry_rep["status"], "validated")
        live_rep = tls_gateway.ensure_auto_ca(trans, "192.0.2.10", dry_run=False)
        self.assertEqual(live_rep["status"], "issued")
        self.assertEqual(sorted(p.name for p in (trans / "tls").iterdir()), ["key.pem", "server.crt"])

    def test_dl86_cli_oserror_and_wizard_gate_report_actual_failure_code(self):
        tls_gateway.ensure_auto_ca(self.root, "192.0.2.10")
        runner = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from deploy_local.py import tls_gateway; "
            "tls_gateway._swap_tls_generation = lambda l, r: (_ for _ in ()).throw(OSError('injected exchange fail')); "
            "raise SystemExit(tls_gateway.main(['auto-ca', '--root', sys.argv[2], '--bind', '192.0.2.10']))"
        )
        cli = subprocess.run(
            [sys.executable, "-I", "-B", "-c", runner, str(ROOT / "scripts"), str(self.root)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(cli.returncode, 2)
        self.assertEqual(json.loads(cli.stderr)["error"]["code"], "TLS_LEAF_CREATE_FAILED")

        file_root = self.tmp / "wiz-gate-file-rel"
        file_root.mkdir(mode=0o700)
        (file_root / "tls-releases").write_text("blocker", encoding="utf-8")
        env = _clean_env({"TMPDIR": str(self.tmp), "HOME": str(self.tmp), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1", "MEGA2_TLS_MODE": "auto-ca"})
        wiz = subprocess.run(
            ["bash", "-c", 'source "$1"; make_tmp; TUI_LOG="$TMP_DIR/tui.log"; _dl86_run_auto_ca_gate "$2" 192.0.2.10 "" ""',
             "bash", str(DEPLOY), str(file_root)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(wiz.returncode, 0)
        self.assertIn("TLS_LEAF_CREATE_FAILED", wiz.stderr)
        self.assertNotIn("TLS_CA_INVALID", wiz.stderr)

    def test_dl86_immutable_overlay_pinning_survives_subsequent_issuances_and_prune(self):
        eff = self.tmp / "pin-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "overlay-a.json"
        ov_c = self.tmp / "overlay-c.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        src_a = Path([m for m in json.loads(ov_a.read_text())["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"][0]["source"]).resolve()
        self.assertEqual(src_a.parent, (self.root / "tls-releases").resolve())
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)

        # Failed / uncommitted issuance B
        rep_b = tls_gateway.ensure_auto_ca(self.root, "192.0.2.99")
        src_b = Path(rep_b["release_dir"]).resolve()
        # Overlay A's pinned release must still carry 192.0.2.10 even after live tls/ switched to .99.
        decoded_a = ssl._ssl._test_decode_cert(str(src_a / "server.crt"))
        self.assertIn(("IP Address", "192.0.2.10"), set(decoded_a.get("subjectAltName", ())))
        self.assertNotIn(("IP Address", "192.0.2.99"), set(decoded_a.get("subjectAltName", ())))

        # Committed issuance C + prune keeps A (previous committed) and C (active), removing B.
        app.gateway_overlay(str(eff), str(ov_c), str(self.root), "192.0.2.50", "", "8443", "9443", "10443")
        src_c = Path([m for m in json.loads(ov_c.read_text())["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"][0]["source"]).resolve()
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_c, commit=True)
        self.assertTrue((src_a / "server.crt").is_file())
        self.assertTrue((src_c / "server.crt").is_file())
        self.assertFalse(src_b.exists())

    def test_dl86_ca_fsync_order_and_injected_fsync_failure(self):
        synced = []
        real_fsync = tls_gateway._fsync_path

        def record_fsync(path):
            synced.append(Path(path))
            return real_fsync(path)

        with patch.object(tls_gateway, "_fsync_path", side_effect=record_fsync):
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1")
        names = [p.name for p in synced]
        self.assertIn("key.pem", names)
        self.assertIn("ca.crt", names)
        key_idx = names.index("key.pem")
        cert_idx = names.index("ca.crt")
        stage_idx = next(i for i, p in enumerate(synced) if p.name.startswith(".ca-stage-"))
        self.assertLess(key_idx, stage_idx)
        self.assertLess(cert_idx, stage_idx)

        fail_root = self.tmp / "ca-fsync-fail"
        def fail_on_ca_cert(path):
            if Path(path).name == "ca.crt" and Path(path).parent.name.startswith(".ca-stage-"):
                raise OSError("injected ca.crt fsync error")
            return real_fsync(path)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_on_ca_cert):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(fail_root, "127.0.0.1")
        self.assertEqual(caught.exception.code, "TLS_CA_CREATE_FAILED")
        self.assertFalse((fail_root / "ca").exists())
        self.assertEqual([p for p in fail_root.iterdir() if p.name.startswith(".ca-stage-")], [])

    def test_dl86_mutation_killers_m16_m21_m24(self):
        # M16: exact serial equality between _dl86_run_auto_ca_gate and DL86_GATEWAY_PREISSUED=1 run_py gateway
        m16_gw = self.tmp / "m16-gw"
        eff = self.tmp / "m16-eff.json"
        gw_out = self.tmp / "m16-gw.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        env = _clean_env({"TMPDIR": str(self.tmp), "HOME": str(self.tmp), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1", "MEGA2_TLS_MODE": "auto-ca"})
        m16_script = (
            'source "$1"; make_tmp; TUI_LOG="$TMP_DIR/tui.log"; '
            '_dl86_run_auto_ca_gate "$2" 192.0.2.24 gateway.example.test ""; '
            'openssl x509 -in "$2/tls/server.crt" -noout -serial > "$TMP_DIR/s1"; '
            'DL86_GATEWAY_PREISSUED=1 run_py gateway "$3" "$4" "$2" 192.0.2.24 gateway.example.test 8443 9443 10443; '
            'openssl x509 -in "$2/tls/server.crt" -noout -serial > "$TMP_DIR/s2"; '
            'cat "$TMP_DIR/s1"; echo "---"; cat "$TMP_DIR/s2"'
        )
        m16 = subprocess.run(["bash", "-c", m16_script, "bash", str(DEPLOY), str(m16_gw), str(eff), str(gw_out)], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(m16.returncode, 0, m16.stderr)
        s1, s2 = [part.strip() for part in m16.stdout.split("---", 1)]
        self.assertEqual(s1, s2)
        mount_src = Path([m for m in json.loads(gw_out.read_text())["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"][0]["source"]).resolve()
        s_mount = _openssl("x509", "-in", str(mount_src / "server.crt"), "-noout", "-serial").stdout.strip()
        self.assertEqual(s_mount, s1)

        # M24: custom mode --dry-run ignores conflicting ca/ca.key and omits auto_ca_status
        deploy_dir = self.tmp / "m24-deploy"
        sec_dir = deploy_dir / "secrets" / "mega2"
        (sec_dir / "ca").mkdir(mode=0o700, parents=True)
        (sec_dir / "ca" / "ca.key").write_text("stale", encoding="utf-8")
        c_key = self.tmp / "custom.key"
        c_crt = self.tmp / "custom.crt"
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", "/CN=custom", "-keyout", str(c_key), "-out", str(c_crt))
        os.chmod(c_key, 0o600)
        m24 = subprocess.run(
            [str(DEPLOY), "--print-config", "--dry-run", "--set", f"deployment.deploy_dir={deploy_dir}",
             "--set", "access.scope=external", "--set", "access.bind_ip=192.0.2.10",
             "--set", "tls.mode=custom", "--set", f"tls.cert_file={c_crt}", "--set", f"tls.key_file={c_key}"],
            env=_clean_env({"TMPDIR": str(self.tmp), "HOME": str(self.tmp)}), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(m24.returncode, 0, m24.stderr)
        m24_doc = json.loads(m24.stdout)
        self.assertNotIn("auto_ca_status", m24_doc)

        # M21: DL45_DRY_RUN=1 in apply_stack prints status and leaves zero locks or dirs
        m21_gw = self.tmp / "m21-gw"
        m21_tmp = self.tmp / "m21-tmp"
        m21_tmp.mkdir(mode=0o700)
        m21_script = (
            f'source "{DEPLOY}"; TMP_DIR="{m21_tmp}"; TUI_LOG="{m21_tmp}/tui.log"; GATEWAY_DIR="{m21_gw}"; '
            'ACCESS="external"; MODE="storage"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"; '
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack'
        )
        m21 = subprocess.run(["bash", "-c", m21_script], env=_clean_env({"TMPDIR": str(self.tmp), "HOME": str(self.tmp), "DL45_DRY_RUN": "1", "MEGA2_TLS_MODE": "auto-ca"}), capture_output=True, text=True, timeout=120)
        self.assertEqual(m21.returncode, 0, m21.stderr)
        self.assertEqual(json.loads(m21.stdout)["status"], "would-initialize")
        self.assertFalse(m21_gw.exists())

    def test_dl86_interleaved_preissued_writer_revalidates_and_reissues_under_lock(self):
        eff = self.tmp / "interleave-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        tls_gateway.ensure_auto_ca(self.root, "192.0.2.10")
        ov_a = self.tmp / "interleave-a.json"
        orig_preissued = app._preissued_leaf_matches

        def pause_and_swap_with_b(root, bind, domain):
            matched = orig_preissued(root, bind, domain)
            self.assertTrue(matched)
            # Process B acquires lock and swaps live tls/ to .99 before Process A takes lock.
            tls_gateway.ensure_auto_ca(root, "192.0.2.99")
            return matched

        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "1"}), \
             patch.object(app, "_preissued_leaf_matches", side_effect=pause_and_swap_with_b):
            app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")

        mount_a = Path([m for m in json.loads(ov_a.read_text())["services"]["nginx"]["volumes"] if m["target"] == "/etc/mega-tls"][0]["source"]).resolve()
        _openssl("verify", "-purpose", "sslserver", "-CAfile", str(self.root / "ca" / "ca.crt"), str(mount_a / "server.crt"))
        decoded = ssl._ssl._test_decode_cert(str(mount_a / "server.crt"))
        self.assertIn(("IP Address", "192.0.2.10"), set(decoded.get("subjectAltName", ())))
        self.assertNotIn(("IP Address", "192.0.2.99"), set(decoded.get("subjectAltName", ())))

    def test_dl86_cli_strict_flag_validation_before_touching_disk(self):
        nonexistent = self.tmp / "never-created-root"
        for argv in (
            ["auto-ca", "--root", str(nonexistent), "--bind", "127.0.0.1", "--extra", "--dry-run"],
            ["auto-ca", "--root", str(nonexistent), "--bind", "--dry-run"],
            ["auto-ca", "--root", str(nonexistent), "--root", str(nonexistent)],
            ["auto-ca", "--root", str(nonexistent), "--bind"],
            ["auto-ca", "--root", str(nonexistent), "--bind=127.0.0.1"],
        ):
            with self.subTest(argv=argv):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/tls_gateway.py"), *argv],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                self.assertFalse(nonexistent.exists())

    def test_dl86_prune_only_removes_managed_releases_and_preserves_unmanaged_files(self):
        eff = self.tmp / "prune-safe-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "prune-safe-a.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        releases_dir = self.root / "tls-releases"
        notes = releases_dir / "notes.txt"
        notes.write_text("keep-me\n", encoding="utf-8")
        archive_keep = releases_dir / "archive" / "keep.txt"
        archive_keep.parent.mkdir(mode=0o700)
        archive_keep.write_text("archive-keep\n", encoding="utf-8")

        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(notes.read_text(encoding="utf-8"), "keep-me\n")
        self.assertEqual(archive_keep.read_text(encoding="utf-8"), "archive-keep\n")

    def test_dl86_post_commit_cleanup_oserror_returns_warning_not_failure(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert = (self.root / "tls" / "server.crt").read_bytes()
        orig_serial = _openssl("x509", "-in", str(self.root / "tls" / "server.crt"), "-noout", "-serial").stdout.strip()

        runner = (
            "import json, shutil, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from deploy_local.py import tls_gateway\n"
            "real_rmtree = shutil.rmtree\n"
            "injected = [False]\n"
            "def fail_once(path, *a, **kw):\n"
            "    if not injected[0] and Path(path).name.startswith('.tls-next-'):\n"
            "        injected[0] = True\n"
            "        raise OSError('simulated post-commit cleanup')\n"
            "    return real_rmtree(path, *a, **kw)\n"
            "tls_gateway.shutil.rmtree = fail_once\n"
            "raise SystemExit(tls_gateway.main(['auto-ca', '--root', sys.argv[2], '--bind', '127.0.0.1', '--domain', 'gateway.example.test']))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", runner, str(ROOT / "scripts"), str(self.root)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "issued")
        self.assertTrue(any(w.get("code") == "TLS_CLEANUP_WARNING" for w in doc.get("warnings", [])))
        new_cert = (self.root / "tls" / "server.crt").read_bytes()
        new_serial = _openssl("x509", "-in", str(self.root / "tls" / "server.crt"), "-noout", "-serial").stdout.strip()
        self.assertNotEqual(new_cert, orig_cert)
        self.assertNotEqual(new_serial, orig_serial)

    def test_dl86_tui_log_writes_only_allowlisted_fields(self):
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        ext_gw = self.tmp / "tui-log-gw"
        tui_log = self.tmp / "install.tui.log"
        script = (
            'source "$1"; make_tmp; TUI_LOG="$3"; : >"$TUI_LOG"; '
            '_dl86_run_auto_ca_gate "$2" 192.0.2.24 gateway.example.test ""'
        )
        proc = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(ext_gw), str(tui_log)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_text = tui_log.read_text(encoding="utf-8")
        for forbidden in (
            "ca_dir", "leaf_key", "leaf_cert", "release_dir", str(ext_gw), "/tls-releases/", "/ca/",
            "status", "leaf_days", "action", "dry_run", "mode", "ca_remaining_days", "warnings", "error",
            "BEGIN RSA PRIVATE KEY", "BEGIN PRIVATE KEY",
        ):
            self.assertNotIn(forbidden, log_text)
        entries = [json.loads(ln) for ln in log_text.splitlines() if ln.strip()]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(set(entry), {"fingerprint", "expiry"})
        self.assertTrue(entry["fingerprint"])
        self.assertTrue(entry["expiry"])

        # CLI stdout still carries operational fields while persistent log on short-CA failure stays allowlist-only.
        cli_gw = self.tmp / "cli-log-gw"
        cli = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/tls_gateway.py"),
             "auto-ca", "--root", str(cli_gw), "--bind", "192.0.2.24", "--domain", "gateway.example.test"],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        cli_doc = json.loads(cli.stdout)
        self.assertEqual(cli_doc["status"], "issued")
        self.assertEqual(cli_doc["leaf_days"], 397)

        short_gw = self.tmp / "short-tui-gw"
        self._short_ca(397, root=short_gw)
        short_log = self.tmp / "short.tui.log"
        short_proc = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(short_gw), str(short_log)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(short_proc.returncode, 0)
        self.assertIn("TLS_CA_EXPIRY_WARNING", short_proc.stderr)
        self.assertIn("TLS_CA_RENEWAL_BLOCKED", short_proc.stderr)
        self.assertEqual(short_log.read_text(encoding="utf-8").strip(), "")

    def test_dl86_wizard_auto_ca_prunes_old_releases_across_three_runs(self):
        wiz_gw = self.tmp / "wiz-prune-gw"
        wiz_gw.mkdir(mode=0o700)
        eff = self.tmp / "wiz-prune-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"image": "fixture/postgres:1", "ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"image": "fixture/redis:1", "ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"image": "fixture/rustfs:1", "ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"image": "fixture/mega2:1", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        compose_file = self.tmp / "compose.yml"
        compose_file.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        for run_idx in range(3):
            tmp_run = self.tmp / f"wiz-run-{run_idx}"
            tmp_run.mkdir(mode=0o700)
            script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_run}"; TUI_LOG="{tmp_run}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{wiz_gw}"; AUTHORITY_ROOT="{wiz_gw}"; STATE_DIR="{self.tmp / "wp-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets"
OVERRIDE_FILE="{wiz_gw}/deploy-local.compose.yml"; COMPOSE_FILE="{compose_file}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.24"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; printf 'services: {{}}\\n' >"$DL06_LABELS_FILE"; }}
dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}; dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' >"$DLWB_OVERRIDE_FILE"; }}
dl08_cedar_install_guard() {{ :; }}; run_builder() {{ echo unchanged; }}
dl_credentials() {{
  if [[ -n "${{ACTIVE_GATEWAY:-}}" && -f "${{ACTIVE_GATEWAY:-}}" ]]; then
    cp "$ACTIVE_GATEWAY" "$TMP_DIR/deploy-local.compose.yml.candidate"
  else
    printf 'services: {{}}\\n' >"$TMP_DIR/deploy-local.compose.yml.candidate"
  fi
  if [[ "${{1:-}}" == stage-candidate && -n "${{10:-}}" ]]; then
    cp "$TMP_DIR/deploy-local.compose.yml.candidate" "${{10}}/live-compose.json"
    python3 -I -B -c 'import hashlib, json, pathlib, sys; d=pathlib.Path(sys.argv[1]).read_bytes(); h=hashlib.sha256(d).hexdigest(); pathlib.Path(sys.argv[2]).write_text(json.dumps({{"live_compose_sha256": h}}), encoding="utf-8")' "${{10}}/live-compose.json" "${{10}}/stage-meta.json"
  fi
  return 0
}}
prepare_host_volume_dirs() {{ :; }}; remove_our_gateway() {{ :; }}; start_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then cat "{eff}"; return 0; fi
  return 0
}}
curl() {{
  if [[ "$*" == *"/api/openapi.json"* ]]; then
    printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'
    return 0
  fi
  return 0
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
            proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        managed_dirs = [
            d for d in (wiz_gw / "tls-releases").iterdir()
            if d.is_dir() and (d / ".tls-release.json").is_file()
        ]
        self.assertEqual(len(managed_dirs), 2)

    def test_dl86_live_auto_ca_refuses_pending_custom_activation_under_lock(self):
        from deploy_local.py import app as app_mod
        from deploy_local.py import secrets_mgr as sm

        ca_dir = self.tmp / "custom-ca"
        ca_dir.mkdir(mode=0o700)
        ca_key = ca_dir / "ca.key"
        ca_cert = ca_dir / "ca.crt"
        _openssl("genrsa", "-out", str(ca_key), "2048")
        _openssl(
            "req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", "3650",
            "-subj", "/CN=Custom Test CA", "-out", str(ca_cert),
        )

        def issue_custom(label):
            k = self.tmp / f"cust-{label}.key"
            c = self.tmp / f"cust-{label}.crt"
            csr = self.tmp / f"cust-{label}.csr"
            ext = self.tmp / f"cust-{label}.ext"
            _openssl("genrsa", "-out", str(k), "2048")
            os.chmod(k, 0o600)
            _openssl("req", "-new", "-key", str(k), "-subj", f"/CN={label}.example.test", "-out", str(csr))
            ext.write_text(
                "basicConstraints=CA:FALSE\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\n"
                "extendedKeyUsage=serverAuth\n",
                encoding="utf-8",
            )
            _openssl(
                "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(c), "-days", "90", "-sha256", "-extfile", str(ext),
            )
            return k, c

        eff = self.tmp / "pending-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        key_a, cert_a = issue_custom("a")
        gw_dir = self.tmp / "gw-pending-auto"
        gw_dir.mkdir(mode=0o700)
        tmp_overlay = self.tmp / "pending-tmp-overlay.json"
        durable = gw_dir / "durable.json"
        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            tls_gateway.custom_gateway_overlay(
                eff, tmp_overlay, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a, ca_file=ca_cert,
                defer_finalize=True, durable_dest=durable,
            )
            self.assertTrue((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).is_file())
            self.assertFalse(durable.exists())

            # 1. ensure_auto_ca must refuse before creating ca/ or mutating tls/.
            with self.assertRaises(sm.Refusal) as e1:
                tls_gateway.ensure_auto_ca(gw_dir, "192.0.2.10")
            self.assertEqual(e1.exception.code, "TLS_ACTIVATION_PENDING")
            self.assertFalse((gw_dir / "ca").exists())

            # 2. app.gateway_overlay / resolve_or_issue_auto_ca_release must also refuse before any write or preissued reuse.
            gw_out = self.tmp / "auto-overlay.json"
            with self.assertRaises(sm.Refusal) as e2:
                app_mod.gateway_overlay(
                    str(eff), str(gw_out), str(gw_dir),
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                )
            self.assertEqual(e2.exception.code, "TLS_ACTIVATION_PENDING")
            self.assertFalse((gw_dir / "ca").exists())
            self.assertFalse(gw_out.exists())

            with self.assertRaises(sm.Refusal) as e3:
                tls_gateway.resolve_or_issue_auto_ca_release(gw_dir, "192.0.2.10", "gateway.example.test", preissued=True)
            self.assertEqual(e3.exception.code, "TLS_ACTIVATION_PENDING")

            # Subsequent recover_pending_tls_activation cleanly rolls back the unfinalized custom activation,
            # leaving no auto-CA issuance orphaned or deleted.
            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
            self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
            self.assertFalse((gw_dir / "tls").exists())

        # Also verify acknowledged auto-CA issuance before deferred custom transition survives pending refusal & rollback.
        acked_gw = self.tmp / "gw-acked-auto"
        acked_gw.mkdir(mode=0o700)
        auto_rep = tls_gateway.ensure_auto_ca(acked_gw, "192.0.2.10", "gateway.example.test")
        acked_cert = (acked_gw / "tls" / "server.crt").read_bytes()
        acked_key = (acked_gw / "tls" / "key.pem").read_bytes()
        self.assertEqual(auto_rep["status"], "issued")

        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            tls_gateway.custom_gateway_overlay(
                eff, self.tmp / "acked-tmp.json", acked_gw,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a, ca_file=ca_cert,
                defer_finalize=True, durable_dest=acked_gw / "durable.json",
            )
            with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "1"}):
                with self.assertRaises(sm.Refusal) as e4:
                    app_mod.gateway_overlay(
                        str(eff), str(self.tmp / "acked-auto-ov.json"), str(acked_gw),
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    )
                self.assertEqual(e4.exception.code, "TLS_ACTIVATION_PENDING")
            rec2 = tls_gateway.recover_pending_tls_activation(acked_gw)
            self.assertEqual(rec2, {"recovered": True, "action": "rolled_back"})
            self.assertEqual((acked_gw / "tls" / "server.crt").read_bytes(), acked_cert)
            self.assertEqual((acked_gw / "tls" / "key.pem").read_bytes(), acked_key)

    def test_dl86_custom_rotation_prunes_completed_prev_backups_and_preserves_unrelated(self):
        ca_dir = self.tmp / "rot-ca"
        ca_dir.mkdir(mode=0o700)
        ca_key = ca_dir / "ca.key"
        ca_cert = ca_dir / "ca.crt"
        _openssl("genrsa", "-out", str(ca_key), "2048")
        _openssl(
            "req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", "3650",
            "-subj", "/CN=Custom Rot CA", "-out", str(ca_cert),
        )

        def issue_leaf(label):
            k = self.tmp / f"rot-{label}.key"
            c = self.tmp / f"rot-{label}.crt"
            csr = self.tmp / f"rot-{label}.csr"
            ext = self.tmp / f"rot-{label}.ext"
            _openssl("genrsa", "-out", str(k), "2048")
            os.chmod(k, 0o600)
            _openssl("req", "-new", "-key", str(k), "-subj", f"/CN={label}.example.test", "-out", str(csr))
            ext.write_text(
                "basicConstraints=CA:FALSE\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\n"
                "extendedKeyUsage=serverAuth\n",
                encoding="utf-8",
            )
            _openssl(
                "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(c), "-days", "90", "-sha256", "-extfile", str(ext),
            )
            return k, c

        eff = self.tmp / "rot-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        key_a, cert_a = issue_leaf("a")
        key_b, cert_b = issue_leaf("b")
        key_c, cert_c = issue_leaf("c")
        gw_dir = self.tmp / "gw-rot"
        gw_json = self.tmp / "gw-rot.json"
        unrelated = gw_dir / "tls-releases" / "manual-keep"
        unrelated.mkdir(parents=True, mode=0o700)
        (unrelated / "key.pem").write_text("manual-unrelated-key\n", encoding="utf-8")

        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            for k, c in ((key_a, cert_a), (key_b, cert_b), (key_c, cert_c)):
                tls_gateway.custom_gateway_overlay(
                    eff, gw_json, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=c, key_file=k, ca_file=ca_cert,
                )
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)

        self.assertEqual(list((gw_dir / "tls-releases").glob("prev-*")), [])
        self.assertEqual((unrelated / "key.pem").read_text(encoding="utf-8"), "manual-unrelated-key\n")
        retained_keys = [
            p for p in gw_dir.rglob("key.pem")
            if p.parent != unrelated
        ]
        self.assertEqual(len(retained_keys), 3)
        key_a_bytes = key_a.read_bytes()
        for kp in retained_keys:
            self.assertNotEqual(kp.read_bytes(), key_a_bytes)

    def test_dl86_custom_transition_refuses_unowned_tls_and_preserves_tampered_prev_backup(self):
        # Codex P1-1: unowned files in tls/ must be refused before moving to prev-<id>, and
        # tampered/unverified prev-<id> directories must be preserved and retired from cleanup with a warning.
        ca_dir = self.tmp / "p11-ca"
        ca_dir.mkdir(mode=0o700)
        ca_key = ca_dir / "ca.key"
        ca_cert = ca_dir / "ca.crt"
        _openssl("genrsa", "-out", str(ca_key), "2048")
        _openssl(
            "req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", "3650",
            "-subj", "/CN=P11 Rot CA", "-out", str(ca_cert),
        )

        def issue_leaf(label):
            k = self.tmp / f"p11-{label}.key"
            c = self.tmp / f"p11-{label}.crt"
            csr = self.tmp / f"p11-{label}.csr"
            ext = self.tmp / f"p11-{label}.ext"
            _openssl("genrsa", "-out", str(k), "2048")
            os.chmod(k, 0o600)
            _openssl("req", "-new", "-key", str(k), "-subj", f"/CN={label}.example.test", "-out", str(csr))
            ext.write_text(
                "basicConstraints=CA:FALSE\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\n"
                "extendedKeyUsage=serverAuth\n",
                encoding="utf-8",
            )
            _openssl(
                "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(c), "-days", "90", "-sha256", "-extfile", str(ext),
            )
            return k, c

        eff = self.tmp / "p11-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        key_a, cert_a = issue_leaf("a")
        key_b, cert_b = issue_leaf("b")
        gw_dir = self.tmp / "gw-p11"
        gw_json = self.tmp / "gw-p11.json"

        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            tls_gateway.custom_gateway_overlay(
                eff, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a, ca_file=ca_cert,
            )
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)

            # 1. Unowned keep.txt in tls/ refuses before creating prev-* or moving tls/, and survives prune.
            keep_file = gw_dir / "tls" / "keep.txt"
            keep_file.write_text("preserve", encoding="utf-8")
            with self.assertRaises(sm.Refusal) as unowned_err:
                tls_gateway.custom_gateway_overlay(
                    eff, gw_json, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_b, key_file=key_b, ca_file=ca_cert,
                )
            self.assertEqual(unowned_err.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual(list((gw_dir / "tls-releases").glob("prev-*")), [])
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)
            self.assertTrue(keep_file.is_file())
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "preserve")
            self.assertEqual([p.read_text(encoding="utf-8") for p in gw_dir.rglob("keep.txt")], ["preserve"])

            # Also verify auto-to-custom transition refuses unowned tls/keep.txt before moving tls/.
            auto_gw = self.tmp / "gw-auto-p11"
            auto_ov = self.tmp / "ov-auto-p11.json"
            app.gateway_overlay(str(eff), str(auto_ov), str(auto_gw), "192.0.2.10", "gateway.example.test", "8443", "9443", "10443")
            tls_gateway.prune_tls_releases(auto_gw, overlay_path=auto_ov)
            (auto_gw / "tls" / "keep.txt").write_text("preserve-auto", encoding="utf-8")
            with self.assertRaises(sm.Refusal) as auto_unowned_err:
                tls_gateway.custom_gateway_overlay(
                    eff, auto_ov, auto_gw,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_b, key_file=key_b, ca_file=ca_cert,
                )
            self.assertEqual(auto_unowned_err.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual((auto_gw / "tls" / "keep.txt").read_text(encoding="utf-8"), "preserve-auto")
            self.assertEqual(list((auto_gw / "tls-releases").glob("prev-*")), [])

            # 2. Removing keep.txt lets second custom issuance succeed and record verified backup digests.
            keep_file.unlink()
            tls_gateway.custom_gateway_overlay(
                eff, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b, ca_file=ca_cert,
            )
            prev_dirs = list((gw_dir / "tls-releases").glob("prev-*"))
            self.assertEqual(len(prev_dirs), 1)
            prev_dir = prev_dirs[0]
            committed_raw = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(set(committed_raw.keys()), {"current", "previous", "replaced_sources"})
            backups = tls_gateway._load_completed_backups(gw_dir)
            self.assertEqual(len(backups), 1)
            recorded_backup = backups[0]
            self.assertEqual(recorded_backup["name"], prev_dir.name)
            self.assertEqual(
                recorded_backup["digests"]["server.crt"],
                hashlib.sha256(cert_a.read_bytes()).hexdigest(),
            )

            # 3. Tampering prev-<id> (unexpected file) preserves it and retires ownership.
            tamper_file = prev_dir / "keep.txt"
            tamper_file.write_text("tampered-preserve", encoding="utf-8")
            ledger = gw_dir / tls_gateway._COMPLETED_BACKUPS_NAME
            verified_ledger = ledger.read_bytes()
            warnings = io.StringIO()
            with contextlib.redirect_stderr(warnings):
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)
            self.assertIn(f"TLS_CLEANUP_WARNING: preserved tampered or unverified backup directory {prev_dir.resolve()}", warnings.getvalue())
            self.assertTrue(tamper_file.is_file())
            self.assertEqual(tamper_file.read_text(encoding="utf-8"), "tampered-preserve")
            self.assertEqual(tls_gateway._load_completed_backups(gw_dir), [])

            # 4. Replay the verified ledger with a symlink replacing the backup.
            ledger.write_bytes(verified_ledger)
            ledger.chmod(0o600)
            tamper_file.unlink()
            ext_target = self.tmp / "ext-symlink-target"
            ext_target.mkdir(mode=0o700)
            (ext_target / "keep.txt").write_text("symlink-target-intact", encoding="utf-8")
            shutil.rmtree(prev_dir)
            prev_dir.symlink_to(ext_target)
            warnings = io.StringIO()
            with contextlib.redirect_stderr(warnings):
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)
            self.assertIn(f"TLS_CLEANUP_WARNING: preserved unverified backup path {prev_dir.parent.resolve() / prev_dir.name}", warnings.getvalue())
            self.assertEqual(tls_gateway._load_completed_backups(gw_dir), [])
            self.assertTrue(prev_dir.is_symlink())
            self.assertEqual((ext_target / "keep.txt").read_text(encoding="utf-8"), "symlink-target-intact")

            # 5. Unverified string-only completed_backups entry in sidecar refuses and preserves directory.
            prev_dir.unlink()
            prev_dir.mkdir(mode=0o700)
            (prev_dir / "keep.txt").write_text("unverified-preserve", encoding="utf-8")
            backups_path = gw_dir / tls_gateway._COMPLETED_BACKUPS_NAME
            backups_path.write_text(json.dumps({"completed_backups": [str(prev_dir)]}), encoding="utf-8")
            with self.assertRaises(sm.Refusal) as unverified_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)
            self.assertEqual(unverified_err.exception.code, "TLS_COMMITTED_STATE_INVALID")
            self.assertEqual((prev_dir / "keep.txt").read_text(encoding="utf-8"), "unverified-preserve")

    def test_dl86_preissued_reuse_requires_clean_managed_auto_ca_generation(self):
        eff = self.tmp / "preissued-strict-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        rep = tls_gateway.ensure_auto_ca(self.root, "192.0.2.10")
        issued_dir = Path(rep["release_dir"]).resolve()

        # Regression 1: newer tls-releases/archive with private-note.txt must never be mounted.
        archive_dir = self.root / "tls-releases" / "archive"
        shutil.copytree(self.root / "tls", archive_dir)
        os.chmod(archive_dir, 0o700)
        os.chmod(archive_dir / "server.crt", 0o644)
        os.chmod(archive_dir / "key.pem", 0o600)
        (archive_dir / "private-note.txt").write_text("secret-note\n", encoding="utf-8")
        newer_ts = issued_dir.stat().st_mtime + 2.0
        os.utime(archive_dir, (newer_ts, newer_ts))

        ov_clean = self.tmp / "preissued-clean.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "1"}):
            app.gateway_overlay(str(eff), str(ov_clean), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        mount_clean = Path([
            m for m in json.loads(ov_clean.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        self.assertEqual(mount_clean, issued_dir)
        self.assertFalse((mount_clean / "private-note.txt").exists())

        # Regression 2: extra file inside a marked generation invalidates preissued reuse and reissues cleanly.
        (issued_dir / "extra-leak.txt").write_text("unexpected\n", encoding="utf-8")
        ov_reissued = self.tmp / "preissued-reissued.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "1"}):
            app.gateway_overlay(str(eff), str(ov_reissued), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        mount_reissued = Path([
            m for m in json.loads(ov_reissued.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        self.assertNotEqual(mount_reissued, issued_dir)
        self.assertEqual({p.name for p in mount_reissued.iterdir()}, {"server.crt", "key.pem", ".tls-release.json"})

    def test_dl86_inflight_reservation_protects_generation_across_prune_boundary(self):
        eff = self.tmp / "reserve-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "reserve-a.json"
        ov_b = self.tmp / "reserve-b.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)

        orig_resolve = tls_gateway.resolve_or_issue_auto_ca_release
        at_return_boundary = threading.Event()
        resume_b = threading.Event()
        b_errors = []

        def pause_after_resolve(*args, **kwargs):
            selected = orig_resolve(*args, **kwargs)
            at_return_boundary.set()
            if not resume_b.wait(timeout=30):
                raise TimeoutError("barrier timed out")
            return selected

        def run_b():
            try:
                with patch.object(tls_gateway, "resolve_or_issue_auto_ca_release", side_effect=pause_after_resolve):
                    app.gateway_overlay(str(eff), str(ov_b), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
            except BaseException as exc:
                b_errors.append(exc)

        thread_b = threading.Thread(target=run_b)
        thread_b.start()
        self.assertTrue(at_return_boundary.wait(timeout=30))
        try:
            # Side 1: prune while B is still inside gateway_overlay rendering.
            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        finally:
            resume_b.set()
            thread_b.join(timeout=30)

        self.assertEqual(b_errors, [])
        # Side 2: prune A AFTER gateway_overlay(ov_b) has returned, BEFORE reading B's mount.
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        self.assertEqual(len(list(res_dir.iterdir())), 1)

        mount_b = Path([
            m for m in json.loads(ov_b.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        self.assertTrue((mount_b / "server.crt").is_file())
        self.assertTrue((mount_b / "key.pem").is_file())
        decoded_b = ssl._ssl._test_decode_cert(str(mount_b / "server.crt"))
        self.assertIn(("IP Address", "192.0.2.99"), set(decoded_b.get("subjectAltName", ())))

        # Commit B clears B's reservation.
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_b, commit=True)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # Child CLI process with DL86_GATEWAY_OWNER_PID=parent PID retains reservation past child exit,
        # and explicit release-reservation / rollback cleans it up and allows pruning.
        ov_c = self.tmp / "reserve-c.json"
        c_res_id = "abcdef0123456789abcdef0123456789"
        child_env = dict(
            os.environ,
            DL86_GATEWAY_RESERVATION_ID=c_res_id,
            DL86_GATEWAY_OWNER_PID=str(os.getpid()),
            TMPDIR=str(self.tmp),
        )
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); from deploy_local.py import app; raise SystemExit(app.main(sys.argv[2:]))",
                str(ROOT / "scripts"),
                "gateway", str(eff), str(ov_c), str(self.root), "192.0.2.100", "", "8443", "9443", "10443",
            ],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        mount_c = Path([
            m for m in json.loads(ov_c.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_b, commit=True)
        self.assertTrue((mount_c / "server.crt").is_file())
        self.assertTrue((res_dir / f"{c_res_id}.json").is_file())

        tls_gateway.release_auto_ca_reservation(self.root, c_res_id)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_b, commit=True)
        self.assertFalse(mount_c.exists())

    def test_dl86_issuance_sweeps_stale_staging_dirs_and_dry_run_emits_explicit_status(self):
        rep_a = tls_gateway.ensure_auto_ca(self.root, "192.0.2.10")
        rel_a = Path(rep_a["release_dir"]).resolve()
        stale_ca = self.root / ".ca-stage-leftover"
        stale_tls = self.root / ".tls-stage-leftover"
        stale_next = self.root / "tls-releases" / ".tls-next-leftover"
        manual_next = self.root / "tls-releases" / ".tls-next-manual"
        for d in (stale_ca, stale_tls, stale_next):
            d.mkdir(mode=0o700, parents=True)
            (d / "key.pem").write_text("stale-key\n", encoding="utf-8")
            tls_gateway._mark_disposable_staging_dir(d)
        manual_next.mkdir(mode=0o700, parents=True)
        (manual_next / "keep.txt").write_text("keep-me\n", encoding="utf-8")

        tls_gateway._record_auto_ca_reservation(self.root, rel_a, "0123456789abcdef0123456789abcdef")
        try:
            tls_gateway.ensure_auto_ca(self.root, "192.0.2.20")
            self.assertTrue((rel_a / "server.crt").is_file())
        finally:
            tls_gateway.release_auto_ca_reservation(self.root, "0123456789abcdef0123456789abcdef")
        self.assertFalse(stale_ca.exists())
        self.assertFalse(stale_tls.exists())
        self.assertFalse(stale_next.exists())
        self.assertEqual((manual_next / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")

        # MEGA2_TLS_DRY_RUN=1 emits explicit status JSON for local and custom scopes (never silent empty exit 0).
        for access, tls_mode in (("local", "auto-ca"), ("external", "custom")):
            with self.subTest(access=access, tls_mode=tls_mode):
                gw = self.tmp / f"dry-{access}-{tls_mode}"
                td = self.tmp / f"dry-tmp-{access}-{tls_mode}"
                td.mkdir(mode=0o700)
                extra = {
                    "TMPDIR": str(self.tmp),
                    "HOME": str(self.tmp),
                    "MEGA2_TLS_DRY_RUN": "1",
                    "MEGA2_TLS_MODE": tls_mode,
                }
                if tls_mode == "custom":
                    c_key = self.tmp / f"dry-{access}.key"
                    c_crt = self.tmp / f"dry-{access}.crt"
                    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
                             "-subj", "/CN=dry", "-keyout", str(c_key), "-out", str(c_crt))
                    os.chmod(c_key, 0o600)
                    extra["MEGA2_TLS_CERT_FILE"] = str(c_crt)
                    extra["MEGA2_TLS_KEY_FILE"] = str(c_key)
                script = (
                    f'source "{DEPLOY}"; TMP_DIR="{td}"; TUI_LOG="{td}/tui.log"; GATEWAY_DIR="{gw}"; '
                    f'ACCESS="{access}"; MODE="storage"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack'
                )
                proc = subprocess.run(
                    ["bash", "-c", script],
                    env=_clean_env(extra),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                doc = json.loads(proc.stdout)
                self.assertTrue(doc["dry_run"])
                self.assertEqual(doc["status"], "dry-run-noop")
                self.assertEqual(doc["access"], access)
                self.assertEqual(doc["tls_mode"], tls_mode)
                self.assertFalse((gw / "ca").exists())

    def test_dl86_legacy_unmarked_custom_releases_adopted_and_pruned_while_foreign_untouched(self):
        ca_dir = self.tmp / "leg-ca"
        ca_dir.mkdir(mode=0o700)
        ca_key = ca_dir / "ca.key"
        ca_cert = ca_dir / "ca.crt"
        _openssl("genrsa", "-out", str(ca_key), "2048")
        _openssl(
            "req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", "3650",
            "-subj", "/CN=Legacy Custom CA", "-out", str(ca_cert),
        )

        def issue_leaf(label):
            k = self.tmp / f"leg-{label}.key"
            c = self.tmp / f"leg-{label}.crt"
            csr = self.tmp / f"leg-{label}.csr"
            ext = self.tmp / f"leg-{label}.ext"
            _openssl("genrsa", "-out", str(k), "2048")
            os.chmod(k, 0o600)
            _openssl("req", "-new", "-key", str(k), "-subj", f"/CN={label}.example.test", "-out", str(csr))
            ext.write_text(
                "basicConstraints=CA:FALSE\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\n"
                "extendedKeyUsage=serverAuth\n",
                encoding="utf-8",
            )
            _openssl(
                "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                "-CAcreateserial", "-out", str(c), "-days", "90", "-sha256", "-extfile", str(ext),
            )
            return k, c

        eff = self.tmp / "leg-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        gw_dir = self.tmp / "gw-legacy"
        releases = gw_dir / "tls-releases"
        legacy_1 = releases / "11111111111111111111111111111111"
        legacy_1.mkdir(parents=True, mode=0o700)
        key_1, cert_1 = issue_leaf("1")
        (legacy_1 / "server.crt").write_bytes(cert_1.read_bytes())
        (legacy_1 / "key.pem").write_bytes(key_1.read_bytes())
        os.chmod(legacy_1 / "key.pem", 0o600)
        (legacy_1 / "ca.crt").write_bytes(ca_cert.read_bytes())
        tls_dir = gw_dir / "tls"
        tls_dir.mkdir(parents=True, mode=0o700)
        (tls_dir / "server.crt").write_bytes(cert_1.read_bytes())
        (tls_dir / "key.pem").write_bytes(key_1.read_bytes())
        os.chmod(tls_dir / "key.pem", 0o600)
        (tls_dir / "ca.crt").write_bytes(ca_cert.read_bytes())
        (gw_dir / tls_gateway._COMMITTED_STATE_NAME).write_text(
            json.dumps({"current": str(legacy_1.resolve()), "previous": None, "replaced_sources": []}),
            encoding="utf-8",
        )
        foreign_hex = releases / "22222222222222222222222222222222"
        foreign_hex.mkdir(parents=True, mode=0o700)
        (foreign_hex / "foreign.txt").write_text("do-not-delete\n", encoding="utf-8")

        gw_json = self.tmp / "gw-legacy.json"
        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            for label in ("2", "3", "4"):
                k, c = issue_leaf(label)
                tls_gateway.custom_gateway_overlay(
                    eff, gw_json, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=c, key_file=k, ca_file=ca_cert,
                )
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_json)

        self.assertFalse(legacy_1.exists())
        self.assertEqual((foreign_hex / "foreign.txt").read_text(encoding="utf-8"), "do-not-delete\n")
        managed_dirs = [p for p in releases.iterdir() if tls_gateway._is_managed_release_dir(p)]
        self.assertEqual(len(managed_dirs), 2)

    def test_dl86_keyboard_interrupt_right_after_swap_restores_old_pair(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_swap = tls_gateway._swap_tls_generation

        # 1. One-shot KeyboardInterrupt immediately after forward _swap_tls_generation restores old pair and cleans journal.
        swap_calls = [0]

        def swap_once_then_interrupt(left, right):
            swap_calls[0] += 1
            real_swap(left, right)
            if swap_calls[0] == 1:
                raise KeyboardInterrupt()

        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=swap_once_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        cert, key = self._assert_live_pair(self.root)
        self.assertEqual(cert, orig_cert)
        self.assertEqual(key, orig_key)
        self.assertFalse((self.root / tls_gateway._PENDING_AUTO_CA_NAME).exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

        # 2. Persistent _swap_tls_generation wrapper (real_swap + raise KeyboardInterrupt) still raises KeyboardInterrupt
        # cleanly, restores old live bytes, and keeps recovery journal/dirs intact without silent activation.
        def swap_always_interrupt(left, right):
            real_swap(left, right)
            raise KeyboardInterrupt()

        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=swap_always_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        cert2, key2 = self._assert_live_pair(self.root)
        self.assertEqual(cert2, orig_cert)
        self.assertEqual(key2, orig_key)
        self.assertTrue((self.root / tls_gateway._PENDING_AUTO_CA_NAME).is_file())
        rec_int = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_int, {"recovered": True, "action": "rolled_back"})
        self.assertFalse((self.root / tls_gateway._PENDING_AUTO_CA_NAME).exists())

        # 3. If restoration itself fails after KeyboardInterrupt, preserve journal and both generations.
        def noop_restore(tls_dir, previous, activated):
            return None

        swap_calls[0] = 0
        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=swap_once_then_interrupt):
            with patch.object(tls_gateway, "_restore_previous_tls", side_effect=noop_restore):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertTrue((self.root / tls_gateway._PENDING_AUTO_CA_NAME).is_file())
        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)
        managed_dirs = [p for p in (self.root / "tls-releases").iterdir() if tls_gateway._is_managed_auto_ca_release_dir(p)]
        self.assertEqual(len(managed_dirs), 2)

        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        cert_rec, key_rec = self._assert_live_pair(self.root)
        self.assertEqual(cert_rec, orig_cert)
        self.assertEqual(key_rec, orig_key)
        resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed["status"], "issued")

    def test_dl86_post_commit_journal_unlink_oserror_warns_preserves_rollback_and_allows_reissue(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME

        def fail_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise OSError("injected journal unlink error")
            return real_unlink(path_self, *args, **kwargs)

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink):
            with patch.object(sys, "stdout", stdout_buf), patch.object(sys, "stderr", stderr_buf):
                rc = tls_gateway.main(["auto-ca", "--root", str(self.root), "--bind", "127.0.0.1", "--domain", "gateway.example.test"])
        self.assertEqual(rc, 0, stderr_buf.getvalue())
        doc = json.loads(stdout_buf.getvalue())
        self.assertEqual(doc["status"], "issued")
        self.assertTrue(
            any(
                w.get("code") == "TLS_CLEANUP_WARNING"
                and w.get("recovery_status") == "committed_journal_pending"
                and "recover-gateway" in w.get("recovery_command", "")
                for w in doc.get("warnings", [])
            ),
            doc,
        )
        new_cert, new_key = self._assert_live_pair(self.root)
        self.assertNotEqual(new_cert, orig_cert)
        self.assertTrue((self.root / pending_name).is_file())
        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)

        # Dry-run and subsequent issuance are not blocked by TLS_ACTIVATION_PENDING when live tls/ matches the committed journal.
        dry = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test", dry_run=True)
        self.assertEqual(dry["status"], "validated")
        reissued = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(reissued["status"], "issued")
        self.assertFalse((self.root / pending_name).exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

    def test_dl86_r72_codex_p1_committed_first_issuance_refuses_transient_release_eio_and_finalizes_on_retry(self):
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME
        pending_path = self.root / pending_name

        def fail_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise OSError("injected journal unlink error")
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink):
            result = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertEqual(result["status"], "issued")
        self.assertTrue(pending_path.is_file())
        journal = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertIs(journal["pre_exists"], False)
        self.assertEqual(journal["phase"], "committed")

        orig_cert, orig_key = self._assert_live_pair(self.root)
        release = Path(result["release_dir"])
        self.assertEqual((release / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((release / "key.pem").read_bytes(), orig_key)
        expected_cert_sha = hashlib.sha256(orig_cert).hexdigest()
        expected_key_sha = hashlib.sha256(orig_key).hexdigest()

        real_iterdir = Path.iterdir
        tripped = [False]

        def fail_once_release_iterdir(path_self, *args, **kwargs):
            if not tripped[0] and path_self == release:
                tripped[0] = True
                raise OSError(errno.EIO, "once")
            return real_iterdir(path_self, *args, **kwargs)

        with patch.object(Path, "iterdir", autospec=True, side_effect=fail_once_release_iterdir):
            with self.assertRaises(sm.Refusal) as rec_err:
                tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_err.exception.code, "TLS_FILE_UNREADABLE")
        self.assertTrue(tripped[0])

        # Committed intent, live tls/, and immutable release are all preserved on transient EIO.
        self.assertTrue(pending_path.is_file())
        preserved_journal = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(preserved_journal["phase"], "committed")
        self.assertIs(preserved_journal["pre_exists"], False)
        live_cert_mid, live_key_mid = self._assert_live_pair(self.root)
        self.assertEqual(hashlib.sha256(live_cert_mid).hexdigest(), expected_cert_sha)
        self.assertEqual(hashlib.sha256(live_key_mid).hexdigest(), expected_key_sha)
        self.assertEqual(hashlib.sha256((release / "server.crt").read_bytes()).hexdigest(), expected_cert_sha)
        self.assertEqual(hashlib.sha256((release / "key.pem").read_bytes()).hexdigest(), expected_key_sha)

        # Clean retry finalizes forward with unchanged digests.
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "committed"})
        self.assertFalse(pending_path.exists())
        live_cert_end, live_key_end = self._assert_live_pair(self.root)
        self.assertEqual(hashlib.sha256(live_cert_end).hexdigest(), expected_cert_sha)
        self.assertEqual(hashlib.sha256(live_key_end).hexdigest(), expected_key_sha)
        self.assertEqual(hashlib.sha256((release / "server.crt").read_bytes()).hexdigest(), expected_cert_sha)
        self.assertEqual(hashlib.sha256((release / "key.pem").read_bytes()).hexdigest(), expected_key_sha)

    def test_dl86_persistent_journal_unlink_failure_refuses_retry_and_recovers_first_displaced_dir(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME

        def fail_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise OSError("injected persistent journal unlink error")
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink):
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with patch.object(sys, "stdout", stdout_buf), patch.object(sys, "stderr", stderr_buf):
                rc = tls_gateway.main(["auto-ca", "--root", str(self.root), "--bind", "127.0.0.1", "--domain", "gateway.example.test"])
            self.assertEqual(rc, 0, stderr_buf.getvalue())
            doc = json.loads(stdout_buf.getvalue())
            self.assertEqual(doc["status"], "issued")

            displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
            self.assertEqual(len(displaced_dirs), 1)
            first_displaced_dir = displaced_dirs[0]
            self.assertEqual((first_displaced_dir / "server.crt").read_bytes(), orig_cert)
            self.assertEqual((first_displaced_dir / "key.pem").read_bytes(), orig_key)

            # Retry while fail_journal_unlink is still active must refuse rather than overwriting the journal and orphaning first_displaced_dir.
            with self.assertRaises(sm.Refusal) as retry_err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(retry_err.exception.code, "TLS_ACTIVATION_PENDING")

            with self.assertRaises(sm.Refusal) as overlay_err:
                tls_gateway.resolve_or_issue_auto_ca_release(self.root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(overlay_err.exception.code, "TLS_ACTIVATION_PENDING")

            journal_after = json.loads((self.root / pending_name).read_text(encoding="utf-8"))
            self.assertEqual(Path(journal_after["displaced_dir"]).resolve(), first_displaced_dir.resolve())
            self.assertTrue(first_displaced_dir.is_dir())
            self.assertEqual((first_displaced_dir / "key.pem").read_bytes(), orig_key)

        # Removing the unlink fault allows recover_pending_tls_activation to finalize and clean up first_displaced_dir.
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "committed"})
        self.assertFalse(first_displaced_dir.exists())
        self.assertFalse((self.root / pending_name).exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])
        resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed["status"], "issued")

    def test_dl86_parent_dir_fsync_oserror_consistent_commit_and_rollback(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_fsync = tls_gateway._fsync_path
        root_resolved = self.root.resolve()
        root_fsync_calls = [0]

        # 1. Post-commit parent directory fsync failure (after journal unlink) returns issued + warning and preserves rollback dir.
        def fail_post_commit_root_fsync(path):
            if Path(path).resolve() == root_resolved:
                root_fsync_calls[0] += 1
                if root_fsync_calls[0] == 4:
                    raise OSError("injected post-commit parent fsync error")
            return real_fsync(path)

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_post_commit_root_fsync):
            with patch.object(sys, "stdout", stdout_buf), patch.object(sys, "stderr", stderr_buf):
                rc = tls_gateway.main(["auto-ca", "--root", str(self.root), "--bind", "127.0.0.1", "--domain", "gateway.example.test"])
        self.assertEqual(rc, 0, stderr_buf.getvalue())
        doc = json.loads(stdout_buf.getvalue())
        self.assertEqual(doc["status"], "issued")
        self.assertTrue(
            any(
                w.get("code") == "TLS_CLEANUP_WARNING"
                and w.get("recovery_status") == "committed_fsync_pending"
                for w in doc.get("warnings", [])
            ),
            doc,
        )
        committed_cert, committed_key = self._assert_live_pair(self.root)
        self.assertNotEqual(committed_cert, orig_cert)
        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)

        # Codex P2-1: recover_pending_tls_activation cleans up the marked displaced pair after committed_fsync_pending
        # while preserving any unrelated unmarked directory under tls-releases/.
        unmarked_dir = self.root / "tls-releases" / ".tls-next-unmarked"
        unmarked_dir.mkdir(mode=0o700)
        unmarked_keep = unmarked_dir / "keep.txt"
        unmarked_keep.write_text("preserve-unmarked\n", encoding="utf-8")

        rec_fsync = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_fsync, {"recovered": False})
        self.assertFalse(displaced_dirs[0].exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [unmarked_dir])
        self.assertEqual(unmarked_keep.read_text(encoding="utf-8"), "preserve-unmarked\n")
        shutil.rmtree(unmarked_dir)

        # 2. Pre-commit parent directory fsync failure (after swap) rolls back to prior pair and preserves journal if rollback fsync also fails.
        pre_commit_calls = [0]

        def fail_pre_commit_root_fsync(path):
            if Path(path).resolve() == root_resolved:
                pre_commit_calls[0] += 1
                if pre_commit_calls[0] >= 2:
                    raise OSError("injected pre-commit parent fsync error")
            return real_fsync(path)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_pre_commit_root_fsync):
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
        rb_cert, rb_key = self._assert_live_pair(self.root)
        self.assertEqual(rb_cert, committed_cert)
        self.assertEqual(rb_key, committed_key)
        self.assertTrue((self.root / tls_gateway._PENDING_AUTO_CA_NAME).is_file())
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed["status"], "issued")

    def test_dl86_p1_1_recovery_preserves_unowned_tls_and_validates_journal_identity(self):
        # 1. Interrupted first issuance + unrelated restored tls/ sentinel must refuse and preserve sentinel & journal.
        def abort_before_first_rename(*args, **kwargs):
            raise KeyboardInterrupt()

        with patch.object(tls_gateway, "_replace_leaf_path", side_effect=abort_before_first_rename):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=abort_before_first_rename):
                with self.assertRaises(KeyboardInterrupt):
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertTrue(pending_path.is_file())
        journal_snapshot = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertFalse(journal_snapshot["pre_exists"])

        sentinel_dir = self.root / "tls"
        sentinel_dir.mkdir(mode=0o700)
        sentinel_file = sentinel_dir / "sentinel.txt"
        sentinel_file.write_text("unrelated-backup-sentinel\n", encoding="utf-8")

        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(caught.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(sentinel_file.read_text(encoding="utf-8"), "unrelated-backup-sentinel\n")
        self.assertTrue(pending_path.is_file())
        self.assertTrue(Path(journal_snapshot["displaced_dir"]).is_dir())
        self.assertTrue(Path(journal_snapshot["release_dir"]).is_dir())

        # Tampered displaced_dir on rollback also preserves journal and displaced_dir.
        shutil.rmtree(sentinel_dir)
        disp_dir = Path(journal_snapshot["displaced_dir"])
        (disp_dir / "extra.txt").write_text("unexpected\n", encoding="utf-8")
        with self.assertRaises(sm.Refusal) as disp_err:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(disp_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertTrue(pending_path.is_file())
        self.assertEqual((disp_dir / "extra.txt").read_text(encoding="utf-8"), "unexpected\n")
        (disp_dir / "extra.txt").unlink()

        # 2. Distinct generation identity enforcement in _parse_pending_auto_ca_journal.
        releases_root = (self.root / "tls-releases").resolve()
        bad_variants = [
            (str(releases_root / ".tls-next-same"), str(releases_root / ".tls-next-same")),
            (str(releases_root / "0123456789abcdef"), str(releases_root / "fedcba9876543210")),
            (str(releases_root / ".tls-next-valid123"), str(releases_root / ".tls-next-other456")),
            (str(releases_root / "nested" / ".tls-next-sub"), str(releases_root / "0123456789abcdef")),
            (str(releases_root / ".tls-next-valid123"), str(releases_root / "nested" / "0123456789abcdef")),
        ]
        bad_path = self.root / ".bad-journal.json"
        for bad_disp, bad_rel in bad_variants:
            bad_doc = dict(journal_snapshot, displaced_dir=bad_disp, release_dir=bad_rel)
            bad_path.write_text(json.dumps(bad_doc), encoding="utf-8")
            with self.assertRaises(sm.Refusal) as j_err:
                tls_gateway._parse_pending_auto_ca_journal(self.root, bad_path)
            self.assertEqual(j_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
        bad_path.unlink(missing_ok=True)

        # Clean recovery succeeds once unowned/tampered blockers are cleared.
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        self.assertFalse(pending_path.exists())

    def test_dl86_p1_2_restart_rollback_uses_atomic_exchange_without_enoent(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        # Leave pending rolling_back journal with live tls/=B and displaced=.tls-next-*=A.
        def fail_in_proc_restore(*args, **kwargs):
            raise OSError("abort in-process rollback")

        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("fail pub")):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=fail_in_proc_restore):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["phase"], "rolling_back")

        # Restart rollback uses _swap_tls_generation (zero ENOENT window) and survives interruption cleanly.
        real_swap = tls_gateway._swap_tls_generation
        tls_cert = self.root / "tls" / "server.crt"
        swap_count = [0]
        enoent_errors = []
        stop_reader = threading.Event()

        def reader_loop():
            while not stop_reader.is_set():
                try:
                    data = tls_cert.read_bytes()
                    if not data:
                        enoent_errors.append("empty-cert")
                except FileNotFoundError as exc:
                    enoent_errors.append(str(exc))

        def swap_then_interrupt(left, right):
            swap_count[0] += 1
            self.assertTrue(tls_cert.is_file())
            real_swap(left, right)
            self.assertTrue(tls_cert.is_file())
            raise KeyboardInterrupt()

        reader = threading.Thread(target=reader_loop)
        reader.start()
        try:
            with patch.object(tls_gateway, "_swap_tls_generation", side_effect=swap_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    tls_gateway.recover_pending_tls_activation(self.root)
            self.assertEqual(swap_count[0], 1)
            cert_mid, key_mid = self._assert_live_pair(self.root)
            self.assertEqual(cert_mid, orig_cert)
            self.assertEqual(key_mid, orig_key)
            self.assertTrue(pending_path.is_file())

            rec = tls_gateway.recover_pending_tls_activation(self.root)
            self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        finally:
            stop_reader.set()
            reader.join(timeout=10)

        self.assertEqual(enoent_errors, [])
        cert_final, key_final = self._assert_live_pair(self.root)
        self.assertEqual(cert_final, orig_cert)
        self.assertEqual(key_final, orig_key)
        self.assertFalse(pending_path.exists())

        # Rare missing-tls_dir case on pre_exists=True restores displaced_dir atomically.
        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("fail pub")):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=fail_in_proc_restore):
                with self.assertRaises(sm.Refusal):
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        shutil.rmtree(self.root / "tls")
        rec_missing = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_missing, {"recovered": True, "action": "rolled_back"})
        cert_miss, key_miss = self._assert_live_pair(self.root)
        self.assertEqual(cert_miss, orig_cert)
        self.assertEqual(key_miss, orig_key)

    def test_dl86_p2_1_post_activation_truncation_fails_and_rolls_back(self):
        # 1. First install: _after_tls_activation truncating live tls/server.crt refuses TLS_LEAF_CREATE_FAILED
        #    and preserves rollback evidence (journal + dirs) because truncated tls/ != expected_new_digests.
        def truncate_live_cert(root_path, published_tls):
            (Path(published_tls) / "server.crt").write_bytes(b"")

        with patch.object(tls_gateway, "_after_tls_activation", side_effect=truncate_live_cert):
            with self.assertRaises(sm.Refusal) as first_err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(first_err.exception.code, "TLS_LEAF_CREATE_FAILED")
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertTrue(pending_path.is_file())
        shutil.rmtree(self.root / "tls")
        self.assertEqual(tls_gateway.recover_pending_tls_activation(self.root), {"recovered": True, "action": "rolled_back"})

        # 2. Rotation (pre_exists=True): truncating live server.crt fails with TLS_LEAF_CREATE_FAILED and restores prior pair.
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        with patch.object(tls_gateway, "_after_tls_activation", side_effect=truncate_live_cert):
            with self.assertRaises(sm.Refusal) as rot_err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(rot_err.exception.code, "TLS_LEAF_CREATE_FAILED")
        cert_after, key_after = self._assert_live_pair(self.root)
        self.assertEqual(cert_after, orig_cert)
        self.assertEqual(key_after, orig_key)
        self.assertTrue(pending_path.is_file())
        displaced_trunc = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_trunc), 1)
        self.assertEqual((displaced_trunc[0] / "server.crt").read_bytes(), b"")
        with self.assertRaises(sm.Refusal) as rec_trunc_err:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_trunc_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertTrue(pending_path.is_file())
        shutil.rmtree(displaced_trunc[0])
        pending_path.unlink()

        # 3. Loosening live key.pem mode to 0644 after activation also fails and restores prior pair.
        def loosen_key_mode(root_path, published_tls):
            os.chmod(Path(published_tls) / "key.pem", 0o644)

        with patch.object(tls_gateway, "_after_tls_activation", side_effect=loosen_key_mode):
            with self.assertRaises(sm.Refusal) as mode_err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(mode_err.exception.code, "TLS_LEAF_CREATE_FAILED")
        cert_mode, key_mode = self._assert_live_pair(self.root)
        self.assertEqual(cert_mode, orig_cert)
        self.assertEqual(key_mode, orig_key)

    def test_dl86_swap_unsupported_errno_and_ca_remaining_days_openssl_fallback(self):
        # Claude P2-2: ca_remaining_days uses portable openssl x509 -enddate without private CPython ssl._ssl._test_decode_cert.
        b397_cert, _ = self._short_ca(397, root=self.tmp / "fb397")
        expected_days = tls_gateway.ca_remaining_days(b397_cert)
        self.assertIn(expected_days, (396, 397))
        with patch.object(ssl._ssl, "_test_decode_cert", side_effect=AssertionError("must not call private CPython API")):
            self.assertEqual(tls_gateway.ca_remaining_days(b397_cert), expected_days)
        with patch.object(tls_gateway, "_openssl", return_value=b"subject=CN=bad\n"):
            with self.assertRaises(sm.Refusal) as bad_enddate:
                tls_gateway.ca_remaining_days(b397_cert)
            self.assertEqual(bad_enddate.exception.code, "TLS_CA_INVALID")

        # Claude P2-3: _swap_tls_generation reports clear filesystem/cleanup hint on ENOTSUP.
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        class _FakeFn:
            def __call__(self, *args):
                return -1

        class _FakeLibc:
            def __init__(self):
                self.renameatx_np = _FakeFn()
                self.renameat2 = _FakeFn()

        with patch.object(tls_gateway, "_load_libc", return_value=_FakeLibc()):
            with patch.object(tls_gateway, "_last_errno", return_value=errno.ENOTSUP):
                stderr_buf = io.StringIO()
                with patch.object(sys, "stderr", stderr_buf):
                    rc = tls_gateway.main(["auto-ca", "--root", str(self.root), "--bind", "127.0.0.1"])
        self.assertEqual(rc, 2)
        err_doc = json.loads(stderr_buf.getvalue())["error"]
        self.assertEqual(err_doc["code"], "TLS_LEAF_CREATE_FAILED")
        self.assertIn("atomic directory exchange", err_doc["message"])
        self.assertIn("remove", err_doc["message"])

    def test_dl86_publish_leaf_pair_collision_preserves_existing_dirs(self):
        # Codex P1-2: first mkdir colliding with old release_dir or second mkdir colliding with existing swap dir must not delete pre-existing dirs.
        first = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        old_release = Path(first["release_dir"])
        old_cert = (old_release / "server.crt").read_bytes()
        old_key = (old_release / "key.pem").read_bytes()

        with patch.object(tls_gateway.secrets, "token_hex", side_effect=[old_release.name, "a" * 16]):
            with self.assertRaises(FileExistsError):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertTrue(old_release.is_dir())
        self.assertEqual((old_release / "server.crt").read_bytes(), old_cert)
        self.assertEqual((old_release / "key.pem").read_bytes(), old_key)

        colliding_swap_hex = "b" * 16
        fresh_release_hex = "c" * 16
        existing_swap = self.root / "tls-releases" / f".tls-next-{colliding_swap_hex}"
        existing_swap.mkdir(mode=0o700)
        (existing_swap / "server.crt").write_bytes(b"existing-swap-cert\n")
        (existing_swap / "key.pem").write_bytes(b"existing-swap-key\n")

        with patch.object(tls_gateway.secrets, "token_hex", side_effect=[fresh_release_hex, colliding_swap_hex]):
            with self.assertRaises(FileExistsError):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertFalse((self.root / "tls-releases" / fresh_release_hex).exists())
        self.assertTrue(existing_swap.is_dir())
        self.assertEqual((existing_swap / "server.crt").read_bytes(), b"existing-swap-cert\n")
        self.assertEqual((existing_swap / "key.pem").read_bytes(), b"existing-swap-key\n")
        self.assertEqual((old_release / "server.crt").read_bytes(), old_cert)
        self.assertEqual((old_release / "key.pem").read_bytes(), old_key)

    def test_dl86_resolve_or_issue_checks_conflict_before_chmod_finalize_and_sweep(self):
        # Claude P2-3: resolve_or_issue_auto_ca_release rejects ca/ca.key before chmod 0700, journal finalize, and staging sweep.
        conflict_root = self.tmp / "conflict-order"
        conflict_root.mkdir(mode=0o755)
        os.chmod(conflict_root, 0o755)
        (conflict_root / "ca").mkdir(mode=0o700)
        (conflict_root / "ca" / "ca.key").write_text("legacy\n", encoding="utf-8")
        stale_stage = conflict_root / ".tls-stage-deadbeef"
        stale_stage.mkdir(mode=0o700)
        tls_gateway._mark_disposable_staging_dir(stale_stage)
        pending_file = conflict_root / tls_gateway._PENDING_AUTO_CA_NAME
        pending_file.write_text("{}\n", encoding="utf-8")

        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.resolve_or_issue_auto_ca_release(conflict_root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_CA_KEY_CONFLICT")
        self.assertEqual(stat.S_IMODE(conflict_root.stat().st_mode), 0o755)
        self.assertTrue(stale_stage.is_dir())
        self.assertTrue(pending_file.is_file())

        # Also verify in-lock TOCTOU check runs before journal finalize or staging sweep.
        toctou_root = self.tmp / "conflict-toctou"
        toctou_root.mkdir(mode=0o700)
        toctou_stage = toctou_root / ".tls-stage-cafebabe"
        toctou_stage.mkdir(mode=0o700)
        tls_gateway._mark_disposable_staging_dir(toctou_stage)
        toctou_pending = toctou_root / tls_gateway._PENDING_AUTO_CA_NAME
        toctou_pending.write_text("{}\n", encoding="utf-8")
        real_lock = tls_gateway._tls_gateway_lock

        def lock_and_inject_conflict(root_arg):
            ctx = real_lock(root_arg)

            class _InjectLock:
                def __enter__(self_inner):
                    entered = ctx.__enter__()
                    (Path(root_arg) / "ca").mkdir(mode=0o700, exist_ok=True)
                    (Path(root_arg) / "ca" / "ca.key").write_text("raced\n", encoding="utf-8")
                    return entered

                def __exit__(self_inner, *args):
                    return ctx.__exit__(*args)

            return _InjectLock()

        with patch.object(tls_gateway, "_tls_gateway_lock", side_effect=lock_and_inject_conflict):
            with self.assertRaises(sm.Refusal) as toctou_err:
                tls_gateway.resolve_or_issue_auto_ca_release(toctou_root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(toctou_err.exception.code, "TLS_CA_KEY_CONFLICT")
        self.assertTrue(toctou_stage.is_dir())
        self.assertTrue(toctou_pending.is_file())

    def test_dl86_root_staging_sweep_requires_disposable_marker_across_auto_and_custom_prune(self):
        eff = self.tmp / "sweep-root-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "sweep-root-auto.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")

        manual_next = self.root / ".tls-next-manual"
        manual_stage = self.root / ".tls-stage-manual"
        manual_next.mkdir(mode=0o700)
        manual_stage.mkdir(mode=0o700)
        (manual_next / "keep.txt").write_text("keep-next\n", encoding="utf-8")
        (manual_stage / "keep.txt").write_text("keep-stage\n", encoding="utf-8")

        marked_stage = self.root / ".tls-stage-stale"
        marked_next = self.root / ".tls-next-stale"
        for d in (marked_stage, marked_next):
            d.mkdir(mode=0o700)
            (d / "key.pem").write_text("stale\n", encoding="utf-8")
            tls_gateway._mark_disposable_staging_dir(d)

        # Auto-CA pruning + recovery sweep must preserve unmarked root-level dirs and remove marked ones.
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual((manual_next / "keep.txt").read_text(encoding="utf-8"), "keep-next\n")
        self.assertEqual((manual_stage / "keep.txt").read_text(encoding="utf-8"), "keep-stage\n")
        self.assertFalse(marked_stage.exists())
        self.assertFalse(marked_next.exists())

        # Custom mode publication + custom pruning must also preserve unmarked root-level dirs and sweep marked ones.
        ca_key = self.tmp / "custom-sweep-ca.key"
        ca_cert = self.tmp / "custom-sweep-ca.crt"
        leaf_key = self.tmp / "custom-sweep-leaf.key"
        leaf_cert = self.tmp / "custom-sweep-leaf.crt"
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
                 "-subj", "/CN=Custom Sweep CA", "-keyout", str(ca_key), "-out", str(ca_cert))
        ext = self.tmp / "custom-sweep.ext"
        ext.write_text("subjectAltName=IP:192.0.2.10\n", encoding="utf-8")
        csr = self.tmp / "custom-sweep.csr"
        _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=custom",
                 "-keyout", str(leaf_key), "-out", str(csr))
        _openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                 "-CAcreateserial", "-days", "397", "-extfile", str(ext), "-out", str(leaf_cert))
        ov_custom = self.tmp / "sweep-root-custom.json"
        tls_gateway.custom_gateway_overlay(
            eff, ov_custom, self.root, "192.0.2.10", "", "8443", "9443", "10443",
            cert_file=leaf_cert, key_file=leaf_key, ca_file=ca_cert,
        )
        for d in (marked_stage, marked_next):
            d.mkdir(mode=0o700)
            (d / "key.pem").write_text("stale\n", encoding="utf-8")
            tls_gateway._mark_disposable_staging_dir(d)
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_custom, commit=True)
        self.assertEqual((manual_next / "keep.txt").read_text(encoding="utf-8"), "keep-next\n")
        self.assertEqual((manual_stage / "keep.txt").read_text(encoding="utf-8"), "keep-stage\n")
        self.assertFalse(marked_stage.exists())
        self.assertFalse(marked_next.exists())
        # Ensure custom releases never retain the disposable staging marker.
        for rel_child in (self.root / "tls-releases").iterdir():
            self.assertFalse((rel_child / tls_gateway._STAGING_MARKER_NAME).exists())

    def test_dl86_rotation_rollback_preserves_foreign_files_in_displaced_dir(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME

        def write_foreign_file(root_path, published_tls):
            (Path(published_tls) / "keep.txt").write_text("unrelated", encoding="utf-8")

        with patch.object(tls_gateway, "_after_tls_activation", side_effect=write_foreign_file):
            with self.assertRaises(sm.Refusal) as err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(err.exception.code, "TLS_LEAF_CREATE_FAILED")

        cert_after, key_after = self._assert_live_pair(self.root)
        self.assertEqual(cert_after, orig_cert)
        self.assertEqual(key_after, orig_key)
        self.assertTrue(pending_path.is_file())
        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        keep_file = displaced_dirs[0] / "keep.txt"
        self.assertTrue(keep_file.is_file())
        self.assertEqual(keep_file.read_text(encoding="utf-8"), "unrelated")

    def test_dl86_same_overlay_two_writer_barrier_and_missing_reservation_refusal(self):
        eff = self.tmp / "same-ov-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_shared = self.tmp / "shared-overlay.json"
        app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)

        orig_resolve = tls_gateway.resolve_or_issue_auto_ca_release
        at_resolve_return = threading.Event()
        resume_b = threading.Event()
        b_errors = []

        def pause_after_resolve(*args, **kwargs):
            selected = orig_resolve(*args, **kwargs)
            at_resolve_return.set()
            if not resume_b.wait(timeout=30):
                raise TimeoutError("barrier timed out")
            return selected

        def run_b():
            try:
                with patch.object(tls_gateway, "resolve_or_issue_auto_ca_release", side_effect=pause_after_resolve):
                    app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
            except BaseException as exc:
                b_errors.append(exc)

        thread_b = threading.Thread(target=run_b)
        thread_b.start()
        self.assertTrue(at_resolve_return.wait(timeout=30))
        try:
            # Prune A twice with commit=True while B is paused before publishing ov_shared.
            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)
            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)
        finally:
            resume_b.set()
            thread_b.join(timeout=30)

        self.assertEqual(b_errors, [])
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        self.assertEqual(len(list(res_dir.iterdir())), 1)
        mount_b = Path([
            m for m in json.loads(ov_shared.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        self.assertTrue((mount_b / "server.crt").is_file())
        self.assertTrue((mount_b / "key.pem").is_file())
        decoded_b = ssl._ssl._test_decode_cert(str(mount_b / "server.crt"))
        self.assertIn(("IP Address", "192.0.2.99"), set(decoded_b.get("subjectAltName", ())))
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # If a reservation disappears before publication, gateway_overlay must refuse before overwriting ov_shared
        # and must clean up its temporary gateway-* directory (Claude P2-3).
        prior_bytes = ov_shared.read_bytes()
        gw_dirs_before = set(self.root.glob("gateway-*"))

        def drop_res_after_resolve(*args, **kwargs):
            selected = orig_resolve(*args, **kwargs)
            tls_gateway.release_auto_ca_reservation(self.root, kwargs["reservation_id"])
            return selected

        with patch.object(tls_gateway, "resolve_or_issue_auto_ca_release", side_effect=drop_res_after_resolve):
            with self.assertRaises(sm.Refusal) as pub_err:
                app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.55", "", "8443", "9443", "10443")
        self.assertEqual(pub_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(ov_shared.read_bytes(), prior_bytes)
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)

    def test_dl86_conflict_ordering_and_concurrent_writer_waits_on_lock_for_pending_journal(self):
        # Claude P2-1: ca/ca.key + pending journal reports TLS_CA_KEY_CONFLICT on ensure_auto_ca (dry & live) and app.gateway_overlay.
        conflict_root = self.tmp / "conflict-plus-pending"
        conflict_root.mkdir(mode=0o700)
        (conflict_root / "ca").mkdir(mode=0o700)
        (conflict_root / "ca" / "ca.key").write_text("legacy\n", encoding="utf-8")
        (conflict_root / tls_gateway._PENDING_AUTO_CA_NAME).write_text("{}\n", encoding="utf-8")
        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as err:
                tls_gateway.ensure_auto_ca(conflict_root, "127.0.0.1", dry_run=dry)
            self.assertEqual(err.exception.code, "TLS_CA_KEY_CONFLICT")
        eff = self.tmp / "conflict-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        with self.assertRaises(sm.Refusal) as ov_err:
            app.gateway_overlay(str(eff), str(self.tmp / "conflict-ov.json"), str(conflict_root), "192.0.2.10", "", "8443", "9443", "10443")
        self.assertEqual(ov_err.exception.code, "TLS_CA_KEY_CONFLICT")

        # Codex P2-1: live ensure_auto_ca and app.gateway_overlay wait on the gateway lock while writer A has an active pending journal.
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        real_swap = tls_gateway._swap_tls_generation
        at_swap = threading.Event()
        release_swap = threading.Event()
        writer_a_res = []
        writer_b_res = []

        def pause_at_swap(left, right):
            at_swap.set()
            if not release_swap.wait(timeout=30):
                raise TimeoutError("swap barrier timed out")
            return real_swap(left, right)

        def run_writer_a():
            try:
                with patch.object(tls_gateway, "_swap_tls_generation", side_effect=pause_at_swap):
                    writer_a_res.append(("ok", tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")))
            except BaseException as exc:
                writer_a_res.append(("err", exc))

        def run_writer_b():
            try:
                writer_b_res.append(("ok", tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")))
            except BaseException as exc:
                writer_b_res.append(("err", exc))

        ta = threading.Thread(target=run_writer_a)
        tb = threading.Thread(target=run_writer_b)
        ta.start()
        try:
            self.assertTrue(at_swap.wait(timeout=30))
            self.assertTrue((self.root / tls_gateway._PENDING_AUTO_CA_NAME).is_file())
            tb.start()
            # Give writer B a brief moment; it must block on the lock rather than failing prematurely with TLS_ACTIVATION_PENDING.
            tb.join(timeout=0.3)
            self.assertTrue(tb.is_alive())
        finally:
            release_swap.set()
            ta.join(timeout=30)
            if tb.is_alive() or writer_b_res:
                tb.join(timeout=30)
        self.assertEqual(writer_a_res[0][0], "ok")
        self.assertEqual(writer_b_res[0][0], "ok")
        self.assertEqual(writer_b_res[0][1]["status"], "issued")

        # Also verify app.gateway_overlay waits on the lock instead of failing TLS_ACTIVATION_PENDING prematurely.
        at_swap.clear()
        release_swap.clear()
        writer_a_res.clear()
        ov_wait_res = []
        ov_wait = self.tmp / "wait-ov.json"

        def run_ov_b():
            try:
                app.gateway_overlay(str(eff), str(ov_wait), str(self.root), "192.0.2.10", "gateway.example.test", "8443", "9443", "10443")
                ov_wait_res.append(("ok", None))
            except BaseException as exc:
                ov_wait_res.append(("err", exc))

        ta2 = threading.Thread(target=run_writer_a)
        tb2 = threading.Thread(target=run_ov_b)
        ta2.start()
        try:
            self.assertTrue(at_swap.wait(timeout=30))
            tb2.start()
            tb2.join(timeout=0.3)
            self.assertTrue(tb2.is_alive())
        finally:
            release_swap.set()
            ta2.join(timeout=30)
            if tb2.is_alive() or ov_wait_res:
                tb2.join(timeout=30)
        self.assertEqual(writer_a_res[0][0], "ok")
        self.assertEqual(ov_wait_res, [("ok", None)])
        self.assertTrue(ov_wait.is_file())

    def test_dl86_gateway_overlay_cleans_empty_gateway_dir_on_failure(self):
        # Claude P2-3: failed gateway_overlay removes created gateway-* directory alongside releasing reservation.
        eff = self.tmp / "gw-clean-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        with patch.object(tls_gateway, "build_gateway_overlay_services", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                app.gateway_overlay(str(eff), str(self.tmp / "gw-clean-ov.json"), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        self.assertEqual(list(self.root.glob("gateway-*")), [])
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

    def test_dl86_p1_1_overlay_publication_rollback_and_retain_on_unconfirmed_rollback(self):
        eff = self.tmp / "p1-1-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_shared = self.tmp / "p1-1-shared.json"
        app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)
        os.chmod(ov_shared, 0o640)

        orig_bytes = ov_shared.read_bytes()
        orig_mode = stat.S_IMODE(ov_shared.stat().st_mode)
        orig_conf = Path([
            m for m in json.loads(orig_bytes.decode("utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/nginx/conf.d/default.conf"
        ][0]["source"])
        self.assertTrue(orig_conf.is_file())
        gw_dirs_before = set(self.root.glob("gateway-*"))
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (a) Existing committed overlay destination failure on _fsync_path(ov_shared).
        real_fsync = tls_gateway._fsync_path
        ov_shared_res = ov_shared.resolve()

        def fail_fsync_on_target(target_res):
            def _wrapped(path):
                if Path(path).resolve() == target_res:
                    raise OSError(errno.EIO, "injected overlay fsync EIO")
                return real_fsync(path)
            return _wrapped

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_fsync_on_target(ov_shared_res)):
            with self.assertRaises(OSError) as err_a:
                app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
        self.assertEqual(err_a.exception.errno, errno.EIO)
        self.assertEqual(ov_shared.read_bytes(), orig_bytes)
        self.assertEqual(stat.S_IMODE(ov_shared.stat().st_mode), orig_mode)
        self.assertTrue(orig_conf.is_file())
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (b1) New destination failure during os.chmod removes destination cleanly.
        ov_new_chmod = self.tmp / "p1-1-new-chmod.json"
        ov_new_chmod_res = ov_new_chmod.resolve()
        real_chmod = os.chmod

        def fail_chmod_on_ov(path, mode, *args, **kwargs):
            try:
                if Path(path).resolve() == ov_new_chmod_res:
                    raise OSError(errno.EIO, "injected overlay chmod EIO")
            except OSError as exc:
                if exc.errno == errno.EIO:
                    raise
            return real_chmod(path, mode, *args, **kwargs)

        with patch.object(tls_gateway.os, "chmod", side_effect=fail_chmod_on_ov):
            with self.assertRaises(OSError) as err_b1:
                app.gateway_overlay(str(eff), str(ov_new_chmod), str(self.root), "192.0.2.101", "", "8443", "9443", "10443")
        self.assertEqual(err_b1.exception.errno, errno.EIO)
        self.assertFalse(os.path.lexists(ov_new_chmod))
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (b2) New destination failure during _fsync_path removes destination cleanly.
        ov_new_fsync = self.tmp / "p1-1-new-fsync.json"
        ov_new_fsync_res = ov_new_fsync.resolve()
        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_fsync_on_target(ov_new_fsync_res)):
            with self.assertRaises(OSError) as err_b2:
                app.gateway_overlay(str(eff), str(ov_new_fsync), str(self.root), "192.0.2.102", "", "8443", "9443", "10443")
        self.assertEqual(err_b2.exception.errno, errno.EIO)
        self.assertFalse(os.path.lexists(ov_new_fsync))
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (b3) If removing a newly created destination fails during rollback, retain new gateway files & reservation.
        ov_new_retain = self.tmp / "p1-1-new-retain.json"
        ov_new_retain_res = ov_new_retain.resolve()
        real_unlink = Path.unlink

        def fail_unlink_on_ov(path_self, *args, **kwargs):
            if path_self == ov_new_retain:
                raise OSError(errno.EACCES, "injected rollback unlink failure")
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_fsync_on_target(ov_new_retain_res)):
            with patch.object(Path, "unlink", autospec=True, side_effect=fail_unlink_on_ov):
                with self.assertRaises(OSError) as err_b3:
                    app.gateway_overlay(str(eff), str(ov_new_retain), str(self.root), "192.0.2.103", "", "8443", "9443", "10443")
        self.assertEqual(err_b3.exception.errno, errno.EIO)
        self.assertTrue(ov_new_retain.is_file())
        retained_conf = Path([
            m for m in json.loads(ov_new_retain.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/nginx/conf.d/default.conf"
        ][0]["source"])
        self.assertTrue(retained_conf.is_file())
        retained_res = list(res_dir.iterdir())
        self.assertEqual(len(retained_res), 1)
        ov_new_retain.unlink()
        shutil.rmtree(retained_conf.parent)
        tls_gateway.release_auto_ca_reservation(self.root, retained_res[0].stem)
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (c) Failure during final reservation write restores existing destination & removes new destination.
        real_write_json = tls_gateway._write_json_atomic
        res_dir_res = res_dir.resolve()

        def fail_reservation_write(target, payload, mode=0o600):
            if (
                Path(target).resolve().parent == res_dir_res
                and isinstance(payload, dict)
                and payload.get("rendered") is True
            ):
                raise OSError(errno.EIO, "injected reservation write EIO")
            return real_write_json(target, payload, mode=mode)

        with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_reservation_write):
            with self.assertRaises(OSError) as err_c1:
                app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.104", "", "8443", "9443", "10443")
        self.assertEqual(err_c1.exception.errno, errno.EIO)
        self.assertEqual(ov_shared.read_bytes(), orig_bytes)
        self.assertEqual(stat.S_IMODE(ov_shared.stat().st_mode), orig_mode)
        self.assertTrue(orig_conf.is_file())
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        ov_new_res_fail = self.tmp / "p1-1-new-res-fail.json"
        with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_reservation_write):
            with self.assertRaises(OSError) as err_c2:
                app.gateway_overlay(str(eff), str(ov_new_res_fail), str(self.root), "192.0.2.105", "", "8443", "9443", "10443")
        self.assertEqual(err_c2.exception.errno, errno.EIO)
        self.assertFalse(os.path.lexists(ov_new_res_fail))
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (d1) Rollback parent-dir fsync EIO on existing destination must retain gateway-* & reservation.
        ov_parent_res = ov_shared.parent.resolve()
        parent_sync_calls = [0]
        saved_published_bytes = [None]
        real_replace = os.replace

        def capture_published_replace(src, dst, *args, **kwargs):
            if Path(dst).resolve() == ov_shared_res and saved_published_bytes[0] is None:
                saved_published_bytes[0] = Path(src).read_bytes()
            return real_replace(src, dst, *args, **kwargs)

        def fail_second_parent_fsync(path):
            if Path(path).resolve() == ov_parent_res:
                parent_sync_calls[0] += 1
                if parent_sync_calls[0] == 2:
                    raise OSError(errno.EIO, "injected rollback parent fsync EIO")
            return real_fsync(path)

        with patch.object(tls_gateway.os, "replace", side_effect=capture_published_replace):
            with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_reservation_write):
                with patch.object(tls_gateway, "_fsync_path", side_effect=fail_second_parent_fsync):
                    with self.assertRaises(OSError) as err_d1:
                        app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.106", "", "8443", "9443", "10443")
        self.assertEqual(err_d1.exception.errno, errno.EIO)
        self.assertTrue(getattr(err_d1.exception, "_retain_gateway_artifacts", False))
        self.assertIsNotNone(saved_published_bytes[0])
        retained_gw_d1 = set(self.root.glob("gateway-*")) - gw_dirs_before
        self.assertEqual(len(retained_gw_d1), 1)
        new_conf_d1 = Path([
            m for m in json.loads(saved_published_bytes[0].decode("utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/nginx/conf.d/default.conf"
        ][0]["source"])
        self.assertTrue(new_conf_d1.is_file())
        retained_res_d1 = list(res_dir.iterdir())
        self.assertEqual(len(retained_res_d1), 1)
        # Simulate restart losing the unsynced rollback rename: restored overlay still has its mount source.
        ov_shared.write_bytes(saved_published_bytes[0])
        self.assertTrue(new_conf_d1.is_file())
        ov_shared.write_bytes(orig_bytes)
        os.chmod(ov_shared, orig_mode)
        shutil.rmtree(next(iter(retained_gw_d1)))
        tls_gateway.release_auto_ca_reservation(self.root, retained_res_d1[0].stem)
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (d2) Rollback parent-dir fsync EIO on new destination must retain gateway-* & reservation.
        ov_new_rb_fsync = self.tmp / "p1-1-new-rb-fsync.json"
        parent_sync_calls[0] = 0
        with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_reservation_write):
            with patch.object(tls_gateway, "_fsync_path", side_effect=fail_second_parent_fsync):
                with self.assertRaises(OSError) as err_d2:
                    app.gateway_overlay(str(eff), str(ov_new_rb_fsync), str(self.root), "192.0.2.107", "", "8443", "9443", "10443")
        self.assertEqual(err_d2.exception.errno, errno.EIO)
        self.assertTrue(getattr(err_d2.exception, "_retain_gateway_artifacts", False))
        retained_gw_d2 = set(self.root.glob("gateway-*")) - gw_dirs_before
        self.assertEqual(len(retained_gw_d2), 1)
        self.assertTrue((next(iter(retained_gw_d2)) / "default.conf").is_file())
        retained_res_d2 = list(res_dir.iterdir())
        self.assertEqual(len(retained_res_d2), 1)
        shutil.rmtree(next(iter(retained_gw_d2)))
        tls_gateway.release_auto_ca_reservation(self.root, retained_res_d2[0].stem)
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

    def test_dl86_p1_2_overlay_replace_keyboard_interrupt_reconciles_and_retains(self):
        eff = self.tmp / "p1-2-kb-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_shared = self.tmp / "p1-2-kb-shared.json"
        app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_shared, commit=True)
        os.chmod(ov_shared, 0o640)

        orig_bytes = ov_shared.read_bytes()
        orig_mode = stat.S_IMODE(ov_shared.stat().st_mode)
        orig_conf = Path([
            m for m in json.loads(orig_bytes.decode("utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/nginx/conf.d/default.conf"
        ][0]["source"])
        self.assertTrue(orig_conf.is_file())
        gw_dirs_before = set(self.root.glob("gateway-*"))
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (a) One-shot KeyboardInterrupt immediately after os.replace(staged, ov_shared) reconciles and restores orig_bytes.
        real_replace = os.replace
        tripped = [False]

        def interrupt_after_first_replace(src, dst, *args, **kwargs):
            real_replace(src, dst, *args, **kwargs)
            if Path(dst) == ov_shared and not tripped[0]:
                tripped[0] = True
                raise KeyboardInterrupt("injected interrupt right after os.replace")

        with patch.object(tls_gateway.os, "replace", side_effect=interrupt_after_first_replace):
            with self.assertRaises(KeyboardInterrupt):
                app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
        self.assertTrue(tripped[0])
        self.assertEqual(ov_shared.read_bytes(), orig_bytes)
        self.assertEqual(stat.S_IMODE(ov_shared.stat().st_mode), orig_mode)
        self.assertTrue(orig_conf.is_file())
        self.assertEqual(set(self.root.glob("gateway-*")), gw_dirs_before)
        self.assertEqual(list(res_dir.iterdir()) if res_dir.exists() else [], [])

        # (b) If a second interrupt/failure prevents rollback after post-replace KeyboardInterrupt, new conf & reservation are retained.
        tripped_b = [False]

        def interrupt_and_fail_rollback(src, dst, *args, **kwargs):
            if Path(dst) == ov_shared:
                if not tripped_b[0]:
                    tripped_b[0] = True
                    real_replace(src, dst, *args, **kwargs)
                    raise KeyboardInterrupt("injected interrupt after first replace")
                raise OSError(errno.EIO, "injected rollback replace failure")
            return real_replace(src, dst, *args, **kwargs)

        with patch.object(tls_gateway.os, "replace", side_effect=interrupt_and_fail_rollback):
            with self.assertRaises(KeyboardInterrupt):
                app.gateway_overlay(str(eff), str(ov_shared), str(self.root), "192.0.2.100", "", "8443", "9443", "10443")
        self.assertNotEqual(ov_shared.read_bytes(), orig_bytes)
        new_conf = Path([
            m for m in json.loads(ov_shared.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/nginx/conf.d/default.conf"
        ][0]["source"])
        self.assertTrue(new_conf.is_file())
        self.assertEqual(len(list(res_dir.iterdir())), 1)

    def test_dl86_p1_2_prune_preserves_live_reservation_on_unreadable_json_or_overlay(self):
        eff = self.tmp / "p1-2-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "p1-2-ov-a.json"
        ov_b = self.tmp / "p1-2-ov-b.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)

        app.gateway_overlay(str(eff), str(ov_b), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        res_files = list(res_dir.iterdir())
        self.assertEqual(len(res_files), 1)
        res_b = res_files[0]
        mount_b = Path([
            m for m in json.loads(ov_b.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        b_cert = (mount_b / "server.crt").read_bytes()
        b_key = (mount_b / "key.pem").read_bytes()

        real_read_text = Path.read_text
        res_b_res = res_b.resolve()
        ov_b_res = ov_b.resolve()

        def fail_once_for_target(target_res):
            tripped = [False]

            def _wrapped(path_self, *args, **kwargs):
                try:
                    matches = path_self.resolve() == target_res
                except OSError:
                    matches = False
                if matches and not tripped[0]:
                    tripped[0] = True
                    raise OSError(errno.EIO, "injected read EIO")
                return real_read_text(path_self, *args, **kwargs)
            return _wrapped

        # 1. Transient OSError(EIO) reading B's reservation JSON aborts destructive pruning and preserves B.
        with patch.object(Path, "read_text", autospec=True, side_effect=fail_once_for_target(res_b_res)):
            with self.assertRaises(sm.Refusal) as res_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(res_err.exception.code, "TLS_FILE_UNREADABLE")
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        # 2. Transient OSError(EIO) reading B's overlay JSON aborts destructive pruning and preserves B.
        with patch.object(Path, "read_text", autospec=True, side_effect=fail_once_for_target(ov_b_res)):
            with self.assertRaises(sm.Refusal) as ov_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(ov_err.exception.code, "TLS_FILE_UNREADABLE")
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        # 3. Transient OSError(EIO) reading B's .tls-release.json marker aborts destructive pruning and preserves B.
        marker_b_res = (mount_b / tls_gateway._RELEASE_MARKER_NAME).resolve()
        with patch.object(Path, "read_text", autospec=True, side_effect=fail_once_for_target(marker_b_res)):
            with self.assertRaises(sm.Refusal) as marker_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(marker_err.exception.code, "TLS_FILE_UNREADABLE")
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        # 3b. Codex P1-1: Transient OSError(EIO) from os.lstat(mount_b) inside _inspect_reservation_entry aborts fail-closed.
        real_lstat = os.lstat
        lstat_tripped = [False]

        def fail_once_lstat_mount_b(path, *args, **kwargs):
            if not lstat_tripped[0] and str(path) == str(mount_b):
                lstat_tripped[0] = True
                raise OSError(errno.EIO, "injected lstat EIO")
            return real_lstat(path, *args, **kwargs)

        # The install-lock walk also lstats the mount before reservation validation.
        inspect_entry = tls_gateway._inspect_reservation_entry

        def inspect_with_io_failure(*args, **kwargs):
            with patch.object(tls_gateway.os, "lstat", side_effect=fail_once_lstat_mount_b):
                return inspect_entry(*args, **kwargs)

        with patch.object(tls_gateway, "_inspect_reservation_entry", side_effect=inspect_with_io_failure):
            with self.assertRaises(sm.Refusal) as lstat_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(lstat_err.exception.code, "TLS_FILE_UNREADABLE")
        self.assertTrue(lstat_tripped[0])
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

        # 4. Malformed (truncated) and invalid-schema reservation JSON abort destructive pruning fail-closed.
        res_b_orig = res_b.read_bytes()
        ov_b_orig = ov_b.read_bytes()
        for bad_res in (
            "{",
            json.dumps({"unexpected": True}),
            json.dumps({"release_id": mount_b.name, "release_dir": str(mount_b), "pid": "not-int", "rendered": False}),
            json.dumps({"release_id": mount_b.name, "release_dir": str(mount_b), "pid": os.getpid(), "rendered": "bad"}),
        ):
            res_b.write_text(bad_res, encoding="utf-8")
            with self.assertRaises(sm.Refusal) as bad_res_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
            self.assertEqual(bad_res_err.exception.code, "TLS_FILE_UNREADABLE")
            self.assertTrue(res_b.is_file())
            self.assertEqual(res_b.read_text(encoding="utf-8"), bad_res)
            self.assertEqual(ov_b.read_bytes(), ov_b_orig)
            self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
            self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)
        res_b.write_bytes(res_b_orig)

        # 5. Malformed (truncated) and invalid/incomplete rendered overlay JSON abort destructive pruning fail-closed.
        for bad_ov in (
            "{",
            json.dumps({"unexpected": True}),
            json.dumps({"services": {}}),
            json.dumps({"services": {"nginx": "not-a-dict"}}),
            json.dumps({"services": {"nginx": {}}}),
            json.dumps({"services": {"nginx": {"volumes": []}}}),
            json.dumps({"services": {"nginx": {"volumes": [
                {"type": "bind", "source": str(mount_b), "target": "/etc/other", "read_only": True},
            ]}}}),
            json.dumps({"services": {"nginx": {"volumes": [
                {"type": "bind", "source": str(self.root / "tls-releases" / "0000000000000000"), "target": "/etc/mega-tls", "read_only": True},
            ]}}}),
        ):
            ov_b.write_text(bad_ov, encoding="utf-8")
            with self.assertRaises(sm.Refusal) as bad_ov_err:
                tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
            self.assertEqual(bad_ov_err.exception.code, "TLS_FILE_UNREADABLE")
            self.assertTrue(res_b.is_file())
            self.assertEqual(res_b.read_bytes(), res_b_orig)
            self.assertEqual(ov_b.read_text(encoding="utf-8"), bad_ov)
            self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
            self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)
        ov_b.write_bytes(ov_b_orig)

        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertTrue(res_b.is_file())
        self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
        self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

    def test_dl86_p2_1_duplicate_live_reservation_id_is_rejected_without_clobbering_owner(self):
        eff = self.tmp / "p2-1-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "p2-1-ov-a.json"
        ov_b = self.tmp / "p2-1-ov-b.json"
        ov_c = self.tmp / "p2-1-ov-c.json"
        dup_id = "a" * 32

        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "0"}):
            app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)

            app.gateway_overlay(
                str(eff), str(ov_b), str(self.root), "192.0.2.99", "", "8443", "9443", "10443",
                reservation_id=dup_id,
            )
            res_b = self.root / tls_gateway._RESERVATIONS_DIR_NAME / f"{dup_id}.json"
            self.assertTrue(res_b.is_file())
            res_b_bytes = res_b.read_bytes()
            mount_b = Path([
                m for m in json.loads(ov_b.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
                if m["target"] == "/etc/mega-tls"
            ][0]["source"]).resolve()
            b_cert = (mount_b / "server.crt").read_bytes()
            b_key = (mount_b / "key.pem").read_bytes()
            live_cert_before = (self.root / "tls" / "server.crt").read_bytes()
            live_key_before = (self.root / "tls" / "key.pem").read_bytes()
            rel_dirs_before = set((self.root / "tls-releases").iterdir())

            with self.assertRaises(sm.Refusal) as dup_err:
                app.gateway_overlay(
                    str(eff), str(ov_c), str(self.root), "192.0.2.100", "", "8443", "9443", "10443",
                    reservation_id=dup_id,
                )
            self.assertEqual(dup_err.exception.code, "TLS_ARGUMENT_INVALID")
            self.assertFalse(os.path.lexists(ov_c))
            self.assertEqual(res_b.read_bytes(), res_b_bytes)
            self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert_before)
            self.assertEqual((self.root / "tls" / "key.pem").read_bytes(), live_key_before)
            self.assertEqual(set((self.root / "tls-releases").iterdir()), rel_dirs_before)

            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
            self.assertTrue(res_b.is_file())
            self.assertEqual((mount_b / "server.crt").read_bytes(), b_cert)
            self.assertEqual((mount_b / "key.pem").read_bytes(), b_key)

            # Ownership check prevents releasing a reservation belonging to another release/overlay.
            tls_gateway.release_auto_ca_reservation(
                self.root,
                dup_id,
                expected_release_dir=self.root / "tls-releases" / "0000000000000000",
                expected_pid=os.getpid(),
                expected_overlay_path=ov_c,
            )
            self.assertTrue(res_b.is_file())
            tls_gateway.release_auto_ca_reservation(
                self.root,
                dup_id,
                expected_release_dir=mount_b,
                expected_pid=os.getpid(),
                expected_overlay_path=ov_b,
            )
            self.assertFalse(os.path.lexists(res_b))

    def test_dl86_p2_2_symlinked_and_non_dir_reservations_refused_before_issuance_and_prune(self):
        eff = self.tmp / "p2-2-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "p2-2-ov-a.json"
        app.gateway_overlay(str(eff), str(ov_a), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)

        res_dir = self.root / tls_gateway._RESERVATIONS_DIR_NAME
        if res_dir.exists():
            shutil.rmtree(res_dir)
        empty_target = self.tmp / "empty-res-target"
        empty_target.mkdir(mode=0o700)
        res_dir.symlink_to(empty_target)

        live_cert_before = (self.root / "tls" / "server.crt").read_bytes()
        live_key_before = (self.root / "tls" / "key.pem").read_bytes()
        rel_dirs_before = set((self.root / "tls-releases").iterdir())

        with self.assertRaises(schema.ConfigError) as dry_err:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=True)
        self.assertEqual(dry_err.exception.code, "UNSAFE_PATH")

        ov_b = self.tmp / "p2-2-ov-b.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "0"}):
            with self.assertRaises(schema.ConfigError) as gw_err:
                app.gateway_overlay(str(eff), str(ov_b), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
        self.assertEqual(gw_err.exception.code, "UNSAFE_PATH")
        self.assertFalse(os.path.lexists(ov_b))
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert_before)
        self.assertEqual((self.root / "tls" / "key.pem").read_bytes(), live_key_before)
        self.assertEqual(set((self.root / "tls-releases").iterdir()), rel_dirs_before)

        with self.assertRaises(schema.ConfigError) as prune_err:
            tls_gateway.prune_tls_releases(self.root, overlay_path=ov_a, commit=True)
        self.assertEqual(prune_err.exception.code, "UNSAFE_PATH")

        res_dir.unlink()
        res_dir.write_text("not-a-dir\n", encoding="utf-8")
        with self.assertRaises(schema.ConfigError) as file_dry_err:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", dry_run=True)
        self.assertEqual(file_dry_err.exception.code, "UNSAFE_PATH")
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "0"}):
            with self.assertRaises(schema.ConfigError) as file_gw_err:
                app.gateway_overlay(str(eff), str(ov_b), str(self.root), "192.0.2.99", "", "8443", "9443", "10443")
        self.assertEqual(file_gw_err.exception.code, "UNSAFE_PATH")
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert_before)
        self.assertEqual((self.root / "tls" / "key.pem").read_bytes(), live_key_before)
        self.assertEqual(set((self.root / "tls-releases").iterdir()), rel_dirs_before)

    def test_dl86_wizard_apply_stack_recovers_pending_auto_ca_journal(self):
        wiz_gw = self.tmp / "wiz-recover-gw"
        wiz_gw.mkdir(mode=0o700)
        eff = self.tmp / "wiz-recover-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"image": "fixture/postgres:1", "ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"image": "fixture/redis:1", "ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"image": "fixture/rustfs:1", "ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"image": "fixture/mega2:1", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        compose_file = self.tmp / "compose-rec.yml"
        compose_file.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })

        def run_apply(run_tag):
            tmp_run = self.tmp / f"wiz-rec-run-{run_tag}"
            tmp_run.mkdir(mode=0o700)
            script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_run}"; TUI_LOG="{tmp_run}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{wiz_gw}"; AUTHORITY_ROOT="{wiz_gw}"; STATE_DIR="{self.tmp / "wr-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets"
OVERRIDE_FILE="{wiz_gw}/deploy-local.compose.yml"; COMPOSE_FILE="{compose_file}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.24"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; printf 'services: {{}}\\n' >"$DL06_LABELS_FILE"; }}
dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}; dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' >"$DLWB_OVERRIDE_FILE"; }}
dl08_cedar_install_guard() {{ :; }}; run_builder() {{ echo unchanged; }}
dl_credentials() {{
  if [[ -n "${{ACTIVE_GATEWAY:-}}" && -f "${{ACTIVE_GATEWAY:-}}" ]]; then
    cp "$ACTIVE_GATEWAY" "$TMP_DIR/deploy-local.compose.yml.candidate"
  else
    printf 'services: {{}}\\n' >"$TMP_DIR/deploy-local.compose.yml.candidate"
  fi
  if [[ "${{1:-}}" == stage-candidate && -n "${{10:-}}" ]]; then
    cp "$TMP_DIR/deploy-local.compose.yml.candidate" "${{10}}/live-compose.json"
    python3 -I -B -c 'import hashlib, json, pathlib, sys; d=pathlib.Path(sys.argv[1]).read_bytes(); h=hashlib.sha256(d).hexdigest(); pathlib.Path(sys.argv[2]).write_text(json.dumps({{"live_compose_sha256": h}}), encoding="utf-8")' "${{10}}/live-compose.json" "${{10}}/stage-meta.json"
  fi
  return 0
}}
prepare_host_volume_dirs() {{ :; }}; remove_our_gateway() {{ :; }}; start_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then cat "{eff}"; return 0; fi
  return 0
}}
curl() {{
  if [[ "$*" == *"/api/openapi.json"* ]]; then
    printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'
    return 0
  fi
  return 0
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
            return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)

        first = run_apply("0")
        self.assertEqual(first.returncode, 0, first.stderr)
        self._assert_live_pair(wiz_gw)

        # Leave a rolling_back .tls-auto-ca.pending.json journal behind.
        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("injected pub error")):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=OSError("injected rb error")):
                with self.assertRaises(sm.Refusal) as fail_err:
                    tls_gateway.ensure_auto_ca(wiz_gw, "192.0.2.24", "gateway.example.test")
        self.assertEqual(fail_err.exception.code, "TLS_LEAF_CREATE_FAILED")
        pending_journal = wiz_gw / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertTrue(pending_journal.is_file())

        with self.assertRaises(sm.Refusal) as blocked_err:
            tls_gateway.ensure_auto_ca(wiz_gw, "192.0.2.24", "gateway.example.test")
        self.assertEqual(blocked_err.exception.code, "TLS_ACTIVATION_PENDING")

        # Wizard apply_stack automatically triggers recover-gateway, clears the journal, and succeeds.
        second = run_apply("1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(pending_journal.exists())
        self.assertEqual(list((wiz_gw / "tls-releases").glob(".tls-next-*")), [])
        live_cert, live_key = self._assert_live_pair(wiz_gw)
        overlay_doc = json.loads((wiz_gw / "deploy-local.compose.yml").read_text(encoding="utf-8"))
        mount_dir = Path([
            m for m in overlay_doc["services"]["nginx"]["volumes"]
            if m["target"] == "/etc/mega-tls"
        ][0]["source"]).resolve()
        self.assertEqual((mount_dir / "server.crt").read_bytes(), live_cert)
        self.assertEqual((mount_dir / "key.pem").read_bytes(), live_key)

    def test_dl86_p1_1_prune_persists_committed_state_before_deleting_obsolete_releases(self):
        eff = self.tmp / "p1-1-prune-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        # (a) ENOSPC before replacing .tls-committed.json on the 3rd prune keeps A alive and retry deletes A.
        root_a = self.tmp / "p1-1-prune-enospc"
        ov_a = self.tmp / "p1-1-prune-ov-a.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "0"}):
            app.gateway_overlay(str(eff), str(ov_a), str(root_a), "192.0.2.10", "", "8443", "9443", "10443")
            rel_a = tls_gateway._verified_overlay_release_dir(root_a, ov_a).resolve()
            tls_gateway.prune_tls_releases(root_a, overlay_path=ov_a, commit=True)

            app.gateway_overlay(str(eff), str(ov_a), str(root_a), "192.0.2.11", "", "8443", "9443", "10443")
            rel_b = tls_gateway._verified_overlay_release_dir(root_a, ov_a).resolve()
            tls_gateway.prune_tls_releases(root_a, overlay_path=ov_a, commit=True)

            app.gateway_overlay(str(eff), str(ov_a), str(root_a), "192.0.2.12", "", "8443", "9443", "10443")
            rel_c = tls_gateway._verified_overlay_release_dir(root_a, ov_a).resolve()

            # Codex P1-2: noncommitting prune (commit=False) must retain every generation referenced by
            # the unchanged committed ledger (current, previous, and replaced_sources) alongside C.
            tls_gateway.prune_tls_releases(root_a, overlay_path=ov_a, commit=False)
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_b / "key.pem").is_file())
            self.assertTrue((rel_a / "server.crt").is_file())
            self.assertTrue((rel_c / "server.crt").is_file())
            loaded_noncommit = tls_gateway._load_committed_state(root_a)
            self.assertEqual(loaded_noncommit["current"], str(rel_b))
            self.assertEqual(loaded_noncommit["previous"], str(rel_a))

            real_write_json = tls_gateway._write_json_atomic
            committed_target = (root_a / tls_gateway._COMMITTED_STATE_NAME).resolve()

            def fail_committed_enospc(target, payload, mode=0o600):
                if Path(target).resolve() == committed_target:
                    raise OSError(errno.ENOSPC, "full")
                return real_write_json(target, payload, mode=mode)

            with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_committed_enospc):
                with self.assertRaises(OSError) as enospc_err:
                    tls_gateway.prune_tls_releases(root_a, overlay_path=ov_a, commit=True)
            self.assertEqual(enospc_err.exception.errno, errno.ENOSPC)
            self.assertTrue((rel_a / "server.crt").is_file())
            self.assertTrue((rel_a / "key.pem").is_file())
            loaded_after_fault = tls_gateway._load_committed_state(root_a)
            self.assertEqual(loaded_after_fault["current"], str(rel_b))
            self.assertEqual(loaded_after_fault["previous"], str(rel_a))

            tls_gateway.prune_tls_releases(root_a, overlay_path=ov_a, commit=True)
            self.assertFalse(rel_a.exists())
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_c / "server.crt").is_file())
            loaded_after_retry = tls_gateway._load_committed_state(root_a)
            self.assertEqual(loaded_after_retry["current"], str(rel_c))
            self.assertEqual(loaded_after_retry["previous"], str(rel_b))

        # (b) Interruption after .tls-committed.json replacement and before unlinking A allows clean retry.
        root_b = self.tmp / "p1-1-prune-interrupt"
        ov_b = self.tmp / "p1-1-prune-ov-b.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "0"}):
            app.gateway_overlay(str(eff), str(ov_b), str(root_b), "192.0.2.20", "", "8443", "9443", "10443")
            rel2_a = tls_gateway._verified_overlay_release_dir(root_b, ov_b).resolve()
            tls_gateway.prune_tls_releases(root_b, overlay_path=ov_b, commit=True)

            app.gateway_overlay(str(eff), str(ov_b), str(root_b), "192.0.2.21", "", "8443", "9443", "10443")
            rel2_b = tls_gateway._verified_overlay_release_dir(root_b, ov_b).resolve()
            tls_gateway.prune_tls_releases(root_b, overlay_path=ov_b, commit=True)

            app.gateway_overlay(str(eff), str(ov_b), str(root_b), "192.0.2.22", "", "8443", "9443", "10443")
            rel2_c = tls_gateway._verified_overlay_release_dir(root_b, ov_b).resolve()

            real_rmtree = shutil.rmtree

            def interrupt_before_unlink_a(path, *args, **kwargs):
                if Path(path).resolve() == rel2_a:
                    raise KeyboardInterrupt("injected interrupt before unlinking A")
                return real_rmtree(path, *args, **kwargs)

            with patch.object(tls_gateway.shutil, "rmtree", side_effect=interrupt_before_unlink_a):
                with self.assertRaises(KeyboardInterrupt):
                    tls_gateway.prune_tls_releases(root_b, overlay_path=ov_b, commit=True)
            self.assertTrue((rel2_a / "server.crt").is_file())
            committed_mid = tls_gateway._load_committed_state(root_b)
            self.assertEqual(committed_mid["current"], str(rel2_c))
            self.assertEqual(committed_mid["previous"], str(rel2_b))

            tls_gateway.prune_tls_releases(root_b, overlay_path=ov_b, commit=True)
            self.assertFalse(rel2_a.exists())
            self.assertTrue((rel2_b / "server.crt").is_file())
            self.assertTrue((rel2_c / "server.crt").is_file())
            committed_done = tls_gateway._load_committed_state(root_b)
            self.assertEqual(committed_done["current"], str(rel2_c))
            self.assertEqual(committed_done["previous"], str(rel2_b))

    def test_dl86_p2_1_gateway_main_maps_exchange_oserror_to_structured_refusal(self):
        import io
        from contextlib import redirect_stderr

        eff = self.tmp / "p2-1-gw-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov = self.tmp / "p2-1-gw-ov.json"
        tls_gateway.ensure_auto_ca(self.root, "192.0.2.10")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        def fail_swap(left, right):
            raise OSError("injected exchange fail")

        gw_stderr = io.StringIO()
        clean_env = {k: v for k, v in os.environ.items() if k != "DL86_GATEWAY_PREISSUED"}
        with patch.dict(os.environ, clean_env, clear=True), \
             patch.object(tls_gateway, "_swap_tls_generation", side_effect=fail_swap), \
             redirect_stderr(gw_stderr):
            rc = app.main(["gateway", str(eff), str(ov), str(self.root), "192.0.2.10", "", "8443", "9443", "10443"])
        self.assertEqual(rc, 2)
        self.assertNotIn("Traceback", gw_stderr.getvalue())
        self.assertEqual(json.loads(gw_stderr.getvalue())["error"]["code"], "TLS_LEAF_CREATE_FAILED")
        self.assertFalse(os.path.lexists(ov))
        cert_after, key_after = self._assert_live_pair(self.root)
        self.assertEqual(cert_after, orig_cert)
        self.assertEqual(key_after, orig_key)

        cli_stderr = io.StringIO()
        with patch.object(tls_gateway, "_swap_tls_generation", side_effect=fail_swap), \
             redirect_stderr(cli_stderr):
            cli_rc = tls_gateway.main(["auto-ca", "--root", str(self.root), "--bind", "192.0.2.10"])
        self.assertEqual(cli_rc, 2)
        self.assertNotIn("Traceback", cli_stderr.getvalue())
        self.assertEqual(json.loads(cli_stderr.getvalue())["error"]["code"], "TLS_LEAF_CREATE_FAILED")
        cert_cli, key_cli = self._assert_live_pair(self.root)
        self.assertEqual(cert_cli, orig_cert)
        self.assertEqual(key_cli, orig_key)

    def test_dl86_p1_3_empty_gateway_root_refused_without_touching_cwd(self):
        from contextlib import redirect_stderr

        eff = self.tmp / "p1-3-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_a = self.tmp / "p1-3-ov.json"
        cwd_dir = self.tmp / "p1-3-isolated-cwd"
        cwd_dir.mkdir(mode=0o755)
        os.chmod(cwd_dir, 0o755)
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd_dir)
            for bad_root in ("", "   "):
                with self.subTest(bad_root=bad_root):
                    err_buf = io.StringIO()
                    with redirect_stderr(err_buf):
                        rc = app.main(["gateway", str(eff), str(ov_a), bad_root, "192.0.2.10", "", "8443", "9443", "10443"])
                    self.assertEqual(rc, 2)
                    self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "TLS_ROOT_REQUIRED")
                    self.assertEqual(stat.S_IMODE(cwd_dir.stat().st_mode), 0o755)
                    self.assertEqual(list(cwd_dir.iterdir()), [])
                    self.assertFalse(os.path.lexists(ov_a))
        finally:
            os.chdir(prev_cwd)

    def test_dl86_p2_1_rollback_refuses_0644_prior_key_mode_and_retains_journal(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        def fail_in_proc_restore(*args, **kwargs):
            raise OSError("abort in-process rollback")

        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("fail pub")):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=fail_in_proc_restore):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")

        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertTrue(pending_path.is_file())
        journal = json.loads(pending_path.read_text(encoding="utf-8"))
        displaced_dir = Path(journal["displaced_dir"])
        live_cert_b, live_key_b = self._assert_live_pair(self.root)
        self.assertNotEqual(live_cert_b, orig_cert)
        self.assertEqual((displaced_dir / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dir / "key.pem").read_bytes(), orig_key)

        # Loosen displaced_dir/key.pem to 0644; both in-process and restart rollback must refuse with TLS_RECOVERY_FAILED.
        os.chmod(displaced_dir / "key.pem", 0o644)
        with self.assertRaises(sm.Refusal) as inproc_err:
            tls_gateway._reconcile_and_restore_auto_ca_rollback(
                self.root, self.root / "tls", displaced_dir, journal
            )
        self.assertEqual(inproc_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(stat.S_IMODE((self.root / "tls" / "key.pem").lstat().st_mode), 0o600)
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert_b)

        with self.assertRaises(sm.Refusal) as rec_err:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertTrue(pending_path.is_file())
        self.assertTrue(displaced_dir.is_dir())
        self.assertEqual(stat.S_IMODE((self.root / "tls" / "key.pem").lstat().st_mode), 0o600)
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert_b)
        self.assertEqual((self.root / "tls" / "key.pem").read_bytes(), live_key_b)

        # Restoring 0600 on displaced_dir/key.pem allows clean rollback.
        os.chmod(displaced_dir / "key.pem", 0o600)
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
        self.assertFalse(pending_path.exists())
        restored_cert, restored_key = self._assert_live_pair(self.root)
        self.assertEqual(restored_cert, orig_cert)
        self.assertEqual(restored_key, orig_key)

    def test_dl86_p2_2_committed_unsynced_unlink_and_hard_kill_recover_cleanly(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        pending_resolved = pending_path.resolve()
        root_resolved = self.root.resolve()
        saved_journal_bytes = [None]
        root_fsync_calls = [0]

        real_fsync = tls_gateway._fsync_path
        real_unlink = Path.unlink

        def capture_journal_before_unlink(path_self, *args, **kwargs):
            try:
                if path_self.resolve() == pending_resolved and path_self.is_file():
                    saved_journal_bytes[0] = path_self.read_bytes()
            except OSError:
                pass
            return real_unlink(path_self, *args, **kwargs)

        def fail_third_root_fsync(path):
            if Path(path).resolve() == root_resolved:
                root_fsync_calls[0] += 1
                if root_fsync_calls[0] == 4:
                    raise OSError("injected post-unlink root fsync error")
            return real_fsync(path)

        # (a) Unsynced journal unlink lost on restart: displaced_dir already has synced disposable marker.
        with patch.object(Path, "unlink", autospec=True, side_effect=capture_journal_before_unlink), \
             patch.object(tls_gateway, "_fsync_path", side_effect=fail_third_root_fsync):
            res = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res["status"], "issued")
        self.assertIsNotNone(saved_journal_bytes[0])
        committed_cert, committed_key = self._assert_live_pair(self.root)
        self.assertNotEqual(committed_cert, orig_cert)

        displaced_dirs = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced_dirs), 1)
        self.assertTrue(tls_gateway._is_disposable_staging_dir(displaced_dirs[0]))
        self.assertEqual((displaced_dirs[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_dirs[0] / "key.pem").read_bytes(), orig_key)

        # Restore saved journal bytes to simulate unsynced unlink lost across crash/restart.
        pending_path.write_bytes(saved_journal_bytes[0])
        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "committed"})
        self.assertFalse(pending_path.exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])
        cert_after_rec, key_after_rec = self._assert_live_pair(self.root)
        self.assertEqual(cert_after_rec, committed_cert)
        self.assertEqual(key_after_rec, committed_key)

        resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed["status"], "issued")
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

        # (b) Also verify direct auto-ca (without prior recover-gateway) finalizes the same restored journal + marked dir.
        saved_journal_bytes[0] = None
        root_fsync_calls[0] = 0
        with patch.object(Path, "unlink", autospec=True, side_effect=capture_journal_before_unlink), \
             patch.object(tls_gateway, "_fsync_path", side_effect=fail_third_root_fsync):
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertIsNotNone(saved_journal_bytes[0])
        pending_path.write_bytes(saved_journal_bytes[0])
        direct_resumed = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(direct_resumed["status"], "issued")
        self.assertFalse(pending_path.exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

    def test_dl86_r69_auto_ca_sweep_preserves_locked_custom_preflight_stage_dir(self):
        # Codex P1-1: _sweep_stale_tls_staging_dirs must lock-check disposable .tls-stage-* dirs
        # so ensure_auto_ca cannot delete a live custom_preflight staging directory.
        init_rep = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        ca_cert = Path(init_rep["ca_dir"]) / "ca.crt"
        leaf_cert = Path(init_rep["leaf_cert"])
        leaf_key = Path(init_rep["leaf_key"])

        entered_validate = threading.Event()
        release_validate = threading.Event()
        real_validate = tls_gateway._validate_staged_material
        observed_stage = []
        worker_a_out = []

        def pause_validate(stage_dir, cert_bytes, key_bytes, bind_ip, domain=None, ca_bytes=None):
            marker = Path(stage_dir) / tls_gateway._STAGING_MARKER_NAME
            self.assertTrue(marker.is_file())
            observed_stage.append(Path(stage_dir))
            entered_validate.set()
            if not release_validate.wait(timeout=30):
                raise TimeoutError("barrier timed out")
            return real_validate(stage_dir, cert_bytes, key_bytes, bind_ip, domain=domain, ca_bytes=ca_bytes)

        def run_worker_a():
            try:
                with patch.object(tls_gateway, "_validate_staged_material", side_effect=pause_validate):
                    res = tls_gateway.custom_preflight(
                        leaf_cert, leaf_key, "127.0.0.1", domain="gateway.example.test",
                        ca_file=ca_cert, stage_parent=self.root,
                    )
                worker_a_out.append(("ok", res))
            except BaseException as exc:
                worker_a_out.append(("err", exc))

        worker_a = threading.Thread(target=run_worker_a)
        worker_a.start()
        try:
            self.assertTrue(entered_validate.wait(timeout=30))
            stage_dir = observed_stage[0]
            self.assertTrue(stage_dir.name.startswith(".tls-stage-"))
            self.assertEqual(stage_dir.parent.resolve(), self.root.resolve())
            self.assertTrue((stage_dir / tls_gateway._STAGING_MARKER_NAME).is_file())

            # Worker B runs ensure_auto_ca (which sweeps stale staging dirs) while worker A holds flock.
            worker_b_res = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(worker_b_res["status"], "issued")
            self.assertTrue(stage_dir.is_dir())
            self.assertTrue((stage_dir / tls_gateway._STAGING_MARKER_NAME).is_file())
        finally:
            release_validate.set()
            worker_a.join(timeout=30)

        self.assertEqual(len(worker_a_out), 1)
        self.assertEqual(worker_a_out[0][0], "ok", worker_a_out[0][1] if worker_a_out[0][0] == "err" else None)
        preflight_res = worker_a_out[0][1]
        self.assertEqual(preflight_res["mode"], "custom")
        self.assertTrue(Path(preflight_res["staged_cert_file"]).is_file())
        tls_gateway._release_staged_dir(preflight_res.get("staged_dir"))

    def test_dl86_r69_pending_auto_ca_journal_rejects_unexpected_keys_and_identity_mismatch(self):
        # Codex P1-2: strictly validate expected_new_digests, prior_digests, and writer identity fields
        # in both forward and rollback recovery paths without mutating journal or displaced_dir.
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)

        def fail_in_proc_restore(*args, **kwargs):
            raise OSError("abort in-process rollback")

        with patch.object(tls_gateway, "_after_leaf_publication", side_effect=OSError("fail pub")):
            with patch.object(tls_gateway, "_reconcile_and_restore_auto_ca_rollback", side_effect=fail_in_proc_restore):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_LEAF_CREATE_FAILED")

        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        self.assertTrue(pending_path.is_file())
        rb_snapshot = json.loads(pending_path.read_text(encoding="utf-8"))
        disp_dir = Path(rb_snapshot["displaced_dir"])
        rel_dir = Path(rb_snapshot["release_dir"])
        self.assertEqual(rb_snapshot["phase"], "rolling_back")
        self.assertIs(rb_snapshot["managed"], True)
        self.assertTrue(rb_snapshot["pre_exists"])

        dummy_hex = "a" * 64
        new_cert_live, new_key_live = self._assert_live_pair(self.root)
        self.assertNotEqual(new_cert_live, orig_cert)

        # Build a valid forward-committed journal snapshot too (phase="committed", live tls/ matches expected_new_digests).
        fwd_snapshot = dict(rb_snapshot, phase="committed")

        bad_cases = [
            ("legacy_publishing_phase", dict(rb_snapshot, phase="publishing")),
            ("missing_expected_key", dict(rb_snapshot, expected_new_digests={"server.crt": rb_snapshot["expected_new_digests"]["server.crt"]})),
            ("extra_expected_key", dict(rb_snapshot, expected_new_digests=dict(rb_snapshot["expected_new_digests"], **{"keep.txt": dummy_hex}))),
            ("non_hex_expected", dict(rb_snapshot, expected_new_digests={"server.crt": "not-sha256", "key.pem": dummy_hex})),
            ("extra_prior_key_rollback", dict(rb_snapshot, prior_digests=dict(rb_snapshot["prior_digests"], **{"keep.txt": dummy_hex}))),
            ("extra_prior_key_forward", dict(fwd_snapshot, prior_digests=dict(fwd_snapshot["prior_digests"], **{"keep.txt": dummy_hex}))),
            ("pre_exists_false_with_prior", dict(rb_snapshot, pre_exists=False, prior_digests=dict(rb_snapshot["prior_digests"]))),
            ("managed_string", dict(rb_snapshot, managed="tls-gateway")),
            ("managed_false", dict(rb_snapshot, managed=False)),
            ("managed_none", dict(rb_snapshot, managed=None)),
            ("root_dir_mismatch", dict(rb_snapshot, root_dir=str(self.tmp / "other-root"))),
            ("tls_dir_mismatch", dict(rb_snapshot, tls_dir=str(self.tmp / "other-root" / "tls"))),
        ]

        sentinel_in_disp = disp_dir / "keep.txt"
        sentinel_in_disp.write_text("keep-me\n", encoding="utf-8")
        try:
            for label, bad_doc in bad_cases:
                with self.subTest(case=label):
                    payload = json.dumps(bad_doc)
                    pending_path.write_text(payload, encoding="utf-8")
                    with self.assertRaises(sm.Refusal) as rec_err:
                        tls_gateway.recover_pending_tls_activation(self.root)
                    self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                    self.assertEqual(pending_path.read_text(encoding="utf-8"), payload)
                    self.assertTrue(disp_dir.is_dir())
                    self.assertEqual(sentinel_in_disp.read_text(encoding="utf-8"), "keep-me\n")
                    self.assertTrue(rel_dir.is_dir())
        finally:
            sentinel_in_disp.unlink(missing_ok=True)

        # Clean rollback succeeds once valid journal is restored.
        pending_path.write_text(json.dumps(rb_snapshot), encoding="utf-8")
        self.assertEqual(
            tls_gateway.recover_pending_tls_activation(self.root),
            {"recovered": True, "action": "rolled_back"},
        )
        restored_cert, restored_key = self._assert_live_pair(self.root)
        self.assertEqual(restored_cert, orig_cert)
        self.assertEqual(restored_key, orig_key)

    def test_dl86_r69_wizard_emits_post_commit_cleanup_warning_to_stderr_keeping_tui_log_clean(self):
        # Codex P2-1: sourced wizard gate must emit filtered cleanup warnings to caller stderr
        # while keeping TUI_LOG restricted to allowlisted fingerprint/expiry fields.
        rep = tls_gateway.ensure_auto_ca(self.root, "192.0.2.24", "gateway.example.test")
        leaf_cert = rep["leaf_cert"]
        tui_log = self.tmp / "r69-cleanup.tui.log"
        ext_gw = self.tmp / "r69-cleanup-gw"
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        stub_payload = json.dumps({
            "status": "issued",
            "leaf_cert": leaf_cert,
            "warnings": [{
                "code": "TLS_CLEANUP_WARNING",
                "message": "sensitive /var/private/path detail",
                "recovery_status": "committed_journal_pending",
                "recovery_command": "tls_gateway.py recover-gateway --gateway-dir /tmp/test-gw",
            }],
        })
        script = (
            'source "$1"; make_tmp; TUI_LOG="$3"; : >"$TUI_LOG"; '
            'dl86_auto_ca() { printf "%s\\n" "$STUB_PAYLOAD"; return 0; }; '
            '_dl86_run_auto_ca_gate "$2" 192.0.2.24 gateway.example.test ""'
        )
        proc = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(ext_gw), str(tui_log)],
            env=dict(env, STUB_PAYLOAD=stub_payload),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")
        warn_lines = [json.loads(ln) for ln in proc.stderr.splitlines() if ln.strip()]
        self.assertEqual(len(warn_lines), 1, proc.stderr)
        self.assertEqual(
            warn_lines[0],
            {
                "warning": {
                    "code": "TLS_CLEANUP_WARNING",
                    "recovery_command": "tls_gateway.py recover-gateway --gateway-dir /tmp/test-gw",
                }
            },
        )
        self.assertNotIn("sensitive /var/private/path detail", proc.stderr)
        log_text = tui_log.read_text(encoding="utf-8")
        for forbidden in ("TLS_CLEANUP_WARNING", "warnings", "recovery_command", "leaf_cert", "sensitive"):
            self.assertNotIn(forbidden, log_text)
        log_entries = [json.loads(ln) for ln in log_text.splitlines() if ln.strip()]
        self.assertEqual(len(log_entries), 1)
        self.assertEqual(set(log_entries[0].keys()), {"fingerprint", "expiry"})

        # Also verify the non-zero gate error helper emits filtered out_file warnings to stderr.
        err_script = (
            'source "$1"; make_tmp; TUI_LOG="$3"; : >"$TUI_LOG"; '
            'dl86_auto_ca() { '
            'printf "%s\\n" "$STUB_PAYLOAD"; '
            'printf "%s\\n" \'{"error":{"code":"TLS_LEAF_CREATE_FAILED","message":"boom"}}\' >&2; '
            'return 2; }; '
            '_dl86_run_auto_ca_gate "$2" 192.0.2.24 gateway.example.test ""'
        )
        err_proc = subprocess.run(
            ["bash", "-c", err_script, "bash", str(DEPLOY), str(ext_gw), str(tui_log)],
            env=dict(env, STUB_PAYLOAD=stub_payload),
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(err_proc.returncode, 0)
        self.assertIn('"code": "TLS_CLEANUP_WARNING"', err_proc.stderr)
        self.assertIn("TLS_LEAF_CREATE_FAILED", err_proc.stderr)

    def test_dl86_r69_committed_state_excludes_completed_backups_and_uses_sidecar(self):
        # Claude P2-2: .tls-committed.json keeps exact keys {"current", "previous", "replaced_sources"}
        # across both auto-ca and custom prune/commit flows while completed_backups lives in a 0600 sidecar.
        eff = self.tmp / "r69-comm-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        # 1. auto-ca prune/commit flow.
        auto_gw = self.tmp / "r69-auto-gw"
        auto_ov = self.tmp / "r69-auto-ov.json"
        app.gateway_overlay(str(eff), str(auto_ov), str(auto_gw), "192.0.2.10", "gateway.example.test", "8443", "9443", "10443")
        tls_gateway.prune_tls_releases(auto_gw, overlay_path=auto_ov, commit=True)
        auto_committed = json.loads((auto_gw / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(set(auto_committed.keys()), {"current", "previous", "replaced_sources"})
        self.assertNotIn("completed_backups", auto_committed)
        self.assertFalse((auto_gw / tls_gateway._COMPLETED_BACKUPS_NAME).exists())

        # 2. custom commit/prune flow with prev-* backup sidecar tracking and cleanup.
        custom_gw = self.tmp / "r69-custom-gw"
        custom_ov = self.tmp / "r69-custom-ov.json"
        ca_init = tls_gateway.ensure_auto_ca(self.tmp / "r69-ca-src", "192.0.2.10", "gateway.example.test")
        ca_cert = Path(ca_init["ca_dir"]) / "ca.crt"
        ca_key = Path(ca_init["ca_dir"]) / "key.pem"

        def _issue_custom(tag):
            c_dir = self.tmp / f"custom-{tag}"
            c_dir.mkdir(mode=0o700, exist_ok=True)
            k = c_dir / "key.pem"
            c = c_dir / "server.crt"
            csr = c_dir / "leaf.csr"
            cnf = c_dir / "leaf.cnf"
            cnf.write_text(
                "[req]\nprompt=no\ndistinguished_name=dn\nreq_extensions=ext\n"
                "[dn]\nCN=gateway.example.test\n"
                "[ext]\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
                encoding="utf-8",
            )
            _openssl("genrsa", "-out", str(k), "2048")
            os.chmod(k, 0o600)
            _openssl("req", "-new", "-key", str(k), "-config", str(cnf), "-out", str(csr))
            _openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
                     "-CAcreateserial", "-out", str(c), "-days", "30", "-sha256",
                     "-extfile", str(cnf), "-extensions", "ext")
            os.chmod(c, 0o644)
            return c, k

        cert_a, key_a = _issue_custom("a")
        cert_b, key_b = _issue_custom("b")
        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            tls_gateway.custom_gateway_overlay(
                eff, custom_ov, custom_gw,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a, ca_file=ca_cert,
            )
            tls_gateway.prune_tls_releases(custom_gw, overlay_path=custom_ov, commit=True)
            tls_gateway.custom_gateway_overlay(
                eff, custom_ov, custom_gw,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b, ca_file=ca_cert,
            )
            sidecar_path = custom_gw / tls_gateway._COMPLETED_BACKUPS_NAME
            self.assertTrue(sidecar_path.is_file())
            self.assertEqual(stat.S_IMODE(sidecar_path.stat().st_mode), 0o600)
            self.assertEqual(len(tls_gateway._load_completed_backups(custom_gw)), 1)

            custom_committed_mid = json.loads((custom_gw / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(set(custom_committed_mid.keys()), {"current", "previous", "replaced_sources"})
            self.assertNotIn("completed_backups", custom_committed_mid)

            # Prune removes verified prev-* backup and unlinks the now-empty sidecar.
            tls_gateway.prune_tls_releases(custom_gw, overlay_path=custom_ov, commit=True)
            self.assertEqual(list((custom_gw / "tls-releases").glob("prev-*")), [])
            self.assertFalse(sidecar_path.exists())
            custom_committed_done = json.loads((custom_gw / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(set(custom_committed_done.keys()), {"current", "previous", "replaced_sources"})
            self.assertNotIn("completed_backups", custom_committed_done)

            # Symlinked or directory sidecar refuses cleanly with TLS_FILE_UNREADABLE.
            sidecar_path.mkdir(mode=0o700)
            with self.assertRaises(sm.Refusal) as dir_err:
                tls_gateway.prune_tls_releases(custom_gw, overlay_path=custom_ov, commit=True)
            self.assertEqual(dir_err.exception.code, "TLS_FILE_UNREADABLE")
            sidecar_path.rmdir()
            sidecar_path.symlink_to(self.tmp / "nonexistent-target")
            with self.assertRaises(sm.Refusal) as sym_err:
                tls_gateway.prune_tls_releases(custom_gw, overlay_path=custom_ov, commit=True)
            self.assertEqual(sym_err.exception.code, "TLS_FILE_UNREADABLE")


    def test_dl86_r70_p1_1_combined_activation_rollback_failure_never_commits(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        real_write_json = tls_gateway._write_json_atomic

        def fail_restore(tls_dir, previous, activated):
            raise OSError(errno.EIO, "injected restore EIO")

        # (a) Activation fails AND rollback fails: journal stays rolling_back even though live tls/ matches release_dir.
        with patch.object(tls_gateway, "_after_tls_activation", side_effect=OSError(errno.EIO, "injected act EIO")), \
             patch.object(tls_gateway, "_restore_previous_tls", side_effect=fail_restore):
            with self.assertRaises(sm.Refusal) as err_a:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(err_a.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertTrue(pending_path.is_file())
        journal_a = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(journal_a["phase"], "rolling_back")
        displaced_a = Path(journal_a["displaced_dir"])
        self.assertEqual((displaced_a / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_a / "key.pem").read_bytes(), orig_key)

        for dry in (True, False):
            with self.assertRaises(sm.Refusal) as retry_err:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test", dry_run=dry)
            self.assertEqual(retry_err.exception.code, "TLS_ACTIVATION_PENDING")
        self.assertTrue(displaced_a.is_dir())

        rec_a = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_a, {"recovered": True, "action": "rolled_back"})
        self.assertFalse(pending_path.exists())
        self.assertFalse(displaced_a.exists())
        self.assertEqual(self._assert_live_pair(self.root), (orig_cert, orig_key))

        # (b) Committed-phase write raises ENOSPC AND rollback fails: never commits on recovery or direct retry.
        def fail_committed_write(target, payload, mode=0o600):
            if (
                Path(target).resolve() == pending_path.resolve()
                and isinstance(payload, dict)
                and payload.get("phase") == "committed"
            ):
                raise OSError(errno.ENOSPC, "injected committed ENOSPC")
            return real_write_json(target, payload, mode=mode)

        with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_committed_write), \
             patch.object(tls_gateway, "_restore_previous_tls", side_effect=fail_restore):
            with self.assertRaises(sm.Refusal) as err_b:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(err_b.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["phase"], "rolling_back")

        with self.assertRaises(sm.Refusal) as retry_b:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(retry_b.exception.code, "TLS_ACTIVATION_PENDING")

        rec_b = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_b, {"recovered": True, "action": "rolled_back"})
        self.assertEqual(self._assert_live_pair(self.root), (orig_cert, orig_key))

        # (c) Initial rolling_back journal write ENOSPC fails before swap and leaves live tls/ untouched.
        def fail_initial_rb_write(target, payload, mode=0o600):
            if (
                Path(target).resolve() == pending_path.resolve()
                and isinstance(payload, dict)
                and payload.get("phase") == "rolling_back"
            ):
                raise OSError(errno.ENOSPC, "injected initial ENOSPC")
            return real_write_json(target, payload, mode=mode)

        with patch.object(tls_gateway, "_write_json_atomic", side_effect=fail_initial_rb_write):
            with self.assertRaises(sm.Refusal) as err_c:
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(err_c.exception.code, "TLS_LEAF_CREATE_FAILED")
        self.assertFalse(pending_path.exists())
        self.assertEqual(self._assert_live_pair(self.root), (orig_cert, orig_key))

    def test_dl86_r70_p2_1_interrupted_staging_marker_write_preserves_recovery(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_replace = os.replace
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        releases_dir = self.root / "tls-releases"

        def fail_displaced_marker_replace(src, dst, *args, **kwargs):
            dst_p = Path(dst)
            if dst_p.name == tls_gateway._STAGING_MARKER_NAME and dst_p.parent.name.startswith(".tls-next-"):
                self.assertEqual(Path(src).parent.resolve(), releases_dir.resolve())
                raise OSError(errno.ENOSPC, "injected marker ENOSPC")
            return real_replace(src, dst, *args, **kwargs)

        # (a) Fault during _mark_disposable_staging_dir -> issued with warning, recover_pending_tls_activation succeeds.
        with patch.object(tls_gateway.os, "replace", side_effect=fail_displaced_marker_replace):
            res_a = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res_a["status"], "issued")
        self.assertTrue(
            any(w.get("code") == "TLS_CLEANUP_WARNING" for w in res_a.get("warnings", [])),
            res_a,
        )
        self.assertTrue(pending_path.is_file())
        displaced_a = list(releases_dir.glob(".tls-next-*"))
        self.assertEqual(len(displaced_a), 1)
        self.assertFalse((displaced_a[0] / tls_gateway._STAGING_MARKER_NAME).exists())
        self.assertEqual(list(releases_dir.glob("*.tmp")), [])
        self.assertEqual((displaced_a[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced_a[0] / "key.pem").read_bytes(), orig_key)

        rec_a = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_a, {"recovered": True, "action": "committed"})
        self.assertFalse(pending_path.exists())
        self.assertEqual(list(releases_dir.glob(".tls-next-*")), [])

        # (b) Same ENOSPC fault -> direct ensure_auto_ca retry succeeds without TLS_RECOVERY_FAILED.
        with patch.object(tls_gateway.os, "replace", side_effect=fail_displaced_marker_replace):
            res_b = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res_b["status"], "issued")
        displaced_b = list(releases_dir.glob(".tls-next-*"))
        self.assertEqual(len(displaced_b), 1)
        self.assertFalse((displaced_b[0] / tls_gateway._STAGING_MARKER_NAME).exists())

        resumed_b = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(resumed_b["status"], "issued")
        self.assertFalse(pending_path.exists())
        self.assertEqual(list(releases_dir.glob(".tls-next-*")), [])

        # (c) Unknown/corrupt .tls-staging.json contents inside displaced_dir still refuse TLS_RECOVERY_FAILED.
        with patch.object(tls_gateway.os, "replace", side_effect=fail_displaced_marker_replace):
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        displaced_c = list(releases_dir.glob(".tls-next-*"))[0]
        (displaced_c / tls_gateway._STAGING_MARKER_NAME).write_bytes(b"")
        with self.assertRaises(sm.Refusal) as rec_err:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_FAILED")
        with self.assertRaises(sm.Refusal) as direct_err:
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(direct_err.exception.code, "TLS_RECOVERY_FAILED")
        (displaced_c / tls_gateway._STAGING_MARKER_NAME).unlink()
        self.assertEqual(tls_gateway.recover_pending_tls_activation(self.root), {"recovered": True, "action": "committed"})

    def test_dl86_r70_p2_2_post_commit_displaced_dir_read_eio_warns_without_failing(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        real_read_bytes = Path.read_bytes
        injected = [False]

        def fail_displaced_cert_read_after_journal_gone(path_self, *args, **kwargs):
            if (
                path_self.name == "server.crt"
                and path_self.parent.name.startswith(".tls-next-")
                and (path_self.parent / tls_gateway._STAGING_MARKER_NAME).is_file()
                and not os.path.lexists(pending_path)
            ):
                injected[0] = True
                raise OSError(errno.EIO, "injected displaced cert read EIO")
            return real_read_bytes(path_self, *args, **kwargs)

        with patch.object(Path, "read_bytes", autospec=True, side_effect=fail_displaced_cert_read_after_journal_gone):
            res = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertTrue(injected[0])
        self.assertEqual(res["status"], "issued")
        self.assertTrue(
            any(w.get("code") == "TLS_CLEANUP_WARNING" for w in res.get("warnings", [])),
            res,
        )
        new_cert, new_key = self._assert_live_pair(self.root)
        self.assertNotEqual(new_cert, orig_cert)
        self.assertFalse(pending_path.exists())
        displaced = list((self.root / "tls-releases").glob(".tls-next-*"))
        self.assertEqual(len(displaced), 1)
        self.assertEqual((displaced[0] / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced[0] / "key.pem").read_bytes(), orig_key)

        self.assertEqual(tls_gateway.recover_pending_tls_activation(self.root), {"recovered": False})
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

    def test_dl86_r70_claude_p2_3_release_marker_written_before_leaf_key_and_prunable(self):
        write_order = []
        real_write_fd_at = tls_gateway._write_fd_at

        def record_write_fd_at(dir_fd, name, data, mode):
            write_order.append(name)
            return real_write_fd_at(dir_fd, name, data, mode)

        with patch.object(tls_gateway, "_write_fd_at", side_effect=record_write_fd_at):
            tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        # First six _write_fd_at calls populate tls-releases/<id>/ then .tls-next-*/:
        # each directory's marker must be written before its key.pem and server.crt.
        self.assertGreaterEqual(len(write_order), 6)
        self.assertEqual(
            write_order[:6],
            [
                tls_gateway._RELEASE_MARKER_NAME,
                tls_gateway.LEAF_KEY_NAME,
                tls_gateway.LEAF_CERT_NAME,
                tls_gateway._STAGING_MARKER_NAME,
                tls_gateway.LEAF_KEY_NAME,
                tls_gateway.LEAF_CERT_NAME,
            ],
        )
        self.assertFalse((self.root / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())

        # Simulate a hard-kill window after writing marker + key.pem before server.crt: prune_tls_releases removes it.
        eff = self.tmp / "p2-3-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov = self.tmp / "p2-3-ov.json"
        app.gateway_overlay(str(eff), str(ov), str(self.root), "192.0.2.10", "", "8443", "9443", "10443")
        orphaned_partial = self.root / "tls-releases" / "deadbeefdeadbeef"
        orphaned_partial.mkdir(mode=0o700)
        (orphaned_partial / tls_gateway._RELEASE_MARKER_NAME).write_text(
            json.dumps({"version": 1, "managed": "tls-gateway", "kind": "auto-ca"}) + "\n",
            encoding="utf-8",
        )
        (orphaned_partial / "key.pem").write_text("partial-key\n", encoding="utf-8")
        os.chmod(orphaned_partial / "key.pem", 0o600)
        tls_gateway.prune_tls_releases(self.root, overlay_path=ov, commit=True)
        self.assertFalse(orphaned_partial.exists())

    def test_dl86_r72_codex_p2_os_exit_after_key_writes_sweeps_both_release_and_swap_and_preserves_unmarked(self):
        scripts_root = str(Path(__file__).resolve().parents[1])
        child_code = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from deploy_local.py import tls_gateway\n"
            "target_count = int(sys.argv[3])\n"
            "key_writes = [0]\n"
            "real_write_fd_at = tls_gateway._write_fd_at\n"
            "def crash_after_key_write(dir_fd, name, data, mode):\n"
            "    real_write_fd_at(dir_fd, name, data, mode)\n"
            "    if name == tls_gateway.LEAF_KEY_NAME:\n"
            "        key_writes[0] += 1\n"
            "        if key_writes[0] == target_count:\n"
            "            os._exit(99)\n"
            "tls_gateway._write_fd_at = crash_after_key_write\n"
            "tls_gateway.ensure_auto_ca(sys.argv[2], '127.0.0.1', 'gateway.example.test')\n"
        )

        # Case 1: Hard crash immediately after 2nd key.pem write (inside .tls-next-* swap dir).
        for idx, recover_first in enumerate((True, False)):
            crash_root = self.tmp / f"crash-swap-{idx}"
            releases_dir = crash_root / "tls-releases"
            releases_dir.mkdir(mode=0o700, parents=True)
            unmarked_swap_lookalike = releases_dir / ".tls-next-unrelated"
            unmarked_swap_lookalike.mkdir(mode=0o700)
            (unmarked_swap_lookalike / "keep.txt").write_text("keep-unmarked-swap\n", encoding="utf-8")
            unmarked_sibling = releases_dir / "unmarked-sibling"
            unmarked_sibling.mkdir(mode=0o700)
            (unmarked_sibling / "keep.txt").write_text("keep-unmarked-sibling\n", encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", child_code, scripts_root, str(crash_root), "2"],
                env=_clean_env({"TMPDIR": str(self.tmp)}),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 99, proc.stderr)
            self.assertFalse((crash_root / tls_gateway._PENDING_AUTO_CA_NAME).exists())

            orphan_swaps = [
                p for p in releases_dir.glob(".tls-next-*")
                if p.name != ".tls-next-unrelated"
            ]
            self.assertEqual(len(orphan_swaps), 1)
            self.assertTrue((orphan_swaps[0] / tls_gateway._STAGING_MARKER_NAME).is_file())
            self.assertTrue((orphan_swaps[0] / "key.pem").is_file())
            self.assertFalse((orphan_swaps[0] / "server.crt").exists())
            orphan_releases = [
                p for p in releases_dir.iterdir()
                if p.is_dir() and not p.name.startswith(".") and p.name != "unmarked-sibling"
            ]
            self.assertEqual(len(orphan_releases), 1)

            if recover_first:
                rec = tls_gateway.recover_pending_tls_activation(crash_root)
                self.assertEqual(rec, {"recovered": False})
                remaining_swaps = [p.name for p in releases_dir.glob(".tls-next-*")]
                self.assertEqual(remaining_swaps, [".tls-next-unrelated"])

            reissued = tls_gateway.ensure_auto_ca(crash_root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(reissued["status"], "issued")
            self.assertEqual([p.name for p in releases_dir.glob(".tls-next-*")], [".tls-next-unrelated"])
            self.assertFalse((crash_root / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())
            self._assert_live_pair(crash_root)

            eff = self.tmp / f"crash-swap-eff-{idx}.json"
            eff.write_text(json.dumps({
                "services": {
                    "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                    "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                    "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                    "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
                }
            }), encoding="utf-8")
            ov = self.tmp / f"crash-swap-ov-{idx}.json"
            app.gateway_overlay(str(eff), str(ov), str(crash_root), "192.0.2.10", "", "8443", "9443", "10443")
            tls_gateway.prune_tls_releases(crash_root, overlay_path=ov, commit=True)
            self.assertFalse(orphan_releases[0].exists())
            self.assertEqual((unmarked_swap_lookalike / "keep.txt").read_text(encoding="utf-8"), "keep-unmarked-swap\n")
            self.assertEqual((unmarked_sibling / "keep.txt").read_text(encoding="utf-8"), "keep-unmarked-sibling\n")

        # Case 2: Hard crash immediately after 1st key.pem write (inside immutable release dir).
        crash_rel_root = self.tmp / "crash-release"
        rel_dir_parent = crash_rel_root / "tls-releases"
        rel_dir_parent.mkdir(mode=0o700, parents=True)
        unmarked_rel_keep = rel_dir_parent / "unmarked-keep"
        unmarked_rel_keep.mkdir(mode=0o700)
        (unmarked_rel_keep / "keep.txt").write_text("keep-unmarked-rel\n", encoding="utf-8")

        proc_rel = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child_code, scripts_root, str(crash_rel_root), "1"],
            env=_clean_env({"TMPDIR": str(self.tmp)}),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc_rel.returncode, 99, proc_rel.stderr)
        partial_releases = [
            p for p in rel_dir_parent.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "unmarked-keep"
        ]
        self.assertEqual(len(partial_releases), 1)
        self.assertTrue((partial_releases[0] / tls_gateway._RELEASE_MARKER_NAME).is_file())
        self.assertTrue((partial_releases[0] / "key.pem").is_file())
        self.assertFalse((partial_releases[0] / "server.crt").exists())

        self.assertEqual(tls_gateway.recover_pending_tls_activation(crash_rel_root), {"recovered": False})
        issued_rel = tls_gateway.ensure_auto_ca(crash_rel_root, "192.0.2.10", "gateway.example.test")
        self.assertEqual(issued_rel["status"], "issued")
        self.assertFalse((crash_rel_root / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())

        eff_rel = self.tmp / "crash-rel-eff.json"
        eff_rel.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_rel = self.tmp / "crash-rel-ov.json"
        with patch.dict(os.environ, {"DL86_GATEWAY_PREISSUED": "1"}):
            app.gateway_overlay(
                str(eff_rel), str(ov_rel), str(crash_rel_root), "192.0.2.10", "gateway.example.test", "8443", "9443", "10443"
            )
        tls_gateway.prune_tls_releases(crash_rel_root, overlay_path=ov_rel, commit=True)
        self.assertFalse(partial_releases[0].exists())
        self.assertTrue(Path(issued_rel["release_dir"]).is_dir())
        self.assertEqual((unmarked_rel_keep / "keep.txt").read_text(encoding="utf-8"), "keep-unmarked-rel\n")

    def test_dl86_r72_claude_p2_1_issue_ca_tightens_0644_openssl_key_to_0600(self):
        real_openssl = tls_gateway._openssl
        seen_keyout = []

        def libressl_mode_wrapper(code, *args, **kwargs):
            out = real_openssl(code, *args, **kwargs)
            if args and args[0] == "req" and "-keyout" in args:
                idx = args.index("-keyout")
                key_path = Path(args[idx + 1])
                os.chmod(key_path, 0o644)
                seen_keyout.append((key_path.parent.name, stat.S_IMODE(key_path.stat().st_mode)))
            return out

        with patch.object(tls_gateway, "_openssl", side_effect=libressl_mode_wrapper):
            report = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertEqual(report["status"], "issued")
        self.assertGreaterEqual(len(seen_keyout), 2)
        self.assertTrue(any(parent.startswith(".ca-stage-") and mode == 0o644 for parent, mode in seen_keyout))
        self.assertEqual(stat.S_IMODE((self.root / "ca" / "key.pem").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.root / "tls" / "key.pem").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((Path(report["release_dir"]) / "key.pem").stat().st_mode), 0o600)

    def test_dl86_r73_p1_1_refuses_filesystem_roots_before_preview_mkdir_chmod_or_lock(self):
        mkdir_calls = []
        chmod_calls = []
        lock_calls = []

        def rec_mkdir(self_p, *args, **kwargs):
            mkdir_calls.append(str(self_p))

        def rec_chmod(path, mode, *args, **kwargs):
            chmod_calls.append((str(path), mode))

        @contextlib.contextmanager
        def rec_lock(*args, **kwargs):
            lock_calls.append((args, kwargs))
            yield

        eff = self.tmp / "root-guard-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        with patch.object(Path, "mkdir", new=rec_mkdir), \
             patch.object(os, "chmod", side_effect=rec_chmod), \
             patch.object(tls_gateway.os, "chmod", side_effect=rec_chmod), \
             patch.object(tls_gateway, "_tls_operation_locks", side_effect=rec_lock), \
             patch.object(tls_gateway, "_tls_gateway_lock", side_effect=rec_lock):
            for bad_root in ("/", "//", "///", "/.", "/tmp/.."):
                with self.assertRaises(sm.Refusal) as dry_err:
                    tls_gateway.ensure_auto_ca(bad_root, "127.0.0.1", dry_run=True)
                self.assertEqual(dry_err.exception.code, "TLS_ROOT_INVALID")

                with self.assertRaises(sm.Refusal) as live_err:
                    tls_gateway.ensure_auto_ca(bad_root, "127.0.0.1", dry_run=False)
                self.assertEqual(live_err.exception.code, "TLS_ROOT_INVALID")

                with self.assertRaises(sm.Refusal) as rel_err:
                    tls_gateway.resolve_or_issue_auto_ca_release(bad_root, "127.0.0.1")
                self.assertEqual(rel_err.exception.code, "TLS_ROOT_INVALID")

                with self.assertRaises(sm.Refusal) as ov_err:
                    app.gateway_overlay(
                        str(eff), str(self.tmp / "bad-root-ov.json"), bad_root,
                        "192.0.2.10", "", "8443", "9443", "10443",
                    )
                self.assertEqual(ov_err.exception.code, "TLS_ROOT_INVALID")

        self.assertEqual(mkdir_calls, [])
        self.assertEqual(chmod_calls, [])
        self.assertEqual(lock_calls, [])

    def test_dl86_r73_p1_2_two_writer_barrier_wizard_rollback_and_prune_preserve_peer_ca_and_gateway(self):
        wiz_gw = self.tmp / "p12-wiz-gw"
        wiz_state = self.tmp / "p12-wiz-state"
        wiz_tmp = self.tmp / "p12-wiz-tmp"
        wiz_tmp.mkdir(mode=0o700)
        (wiz_state / "secrets").mkdir(mode=0o700, parents=True)
        eff = self.tmp / "p12-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"image": "fixture/postgres:1", "ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"image": "fixture/redis:1", "ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"image": "fixture/rustfs:1", "ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"image": "fixture/mega2:1", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        paused_flag = self.tmp / "p12-a-paused"
        resume_flag = self.tmp / "p12-a-resume"
        script_a = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{wiz_tmp}"; TUI_LOG="{wiz_tmp}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{wiz_gw}"; AUTHORITY_ROOT="{wiz_gw}"; STATE_DIR="{wiz_state}"; DEPLOY_DIR="$STATE_DIR"
OVERRIDE_FILE="{wiz_gw}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}; dl06_verify_final_labels() {{ :; }}
dl06_orb_dns_probe() {{ :; }}; dl06_write_scope_evidence() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
run_builder() {{ echo unchanged; }}
dl_credentials() {{ return 0; }}
prepare_host_volume_dirs() {{ :; }}; remove_our_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{eff}"
    return 0
  fi
  return 0
}}
orig_arm=$(declare -f dl07_arm_rollback_traps)
eval "orig_${{orig_arm}}"
dl07_arm_rollback_traps() {{
  orig_dl07_arm_rollback_traps "$@"
  : > "{paused_flag}"
  local i=0
  while [[ ! -f "{resume_flag}" ]]; do
    sleep 0.05
    i=$((i + 1))
    [[ "$i" -lt 600 ]] || exit 91
  done
}}
dlwb_prepare_override() {{
  echo "injected pre-commit failure" >&2
  return 1
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
        env_a = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        proc_a = subprocess.Popen(
            ["bash", "-c", script_a],
            env=env_a,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        b_errors = []
        ov_b = self.tmp / "p12-ov-b.json"

        def run_b():
            try:
                app.gateway_overlay(
                    str(eff), str(ov_b), str(wiz_gw),
                    "192.0.2.99", "", "8443", "9443", "10443",
                )
            except BaseException as exc:
                b_errors.append(exc)

        thread_b = threading.Thread(target=run_b)
        try:
            deadline = time.monotonic() + 30
            while not paused_flag.exists():
                if proc_a.poll() is not None:
                    out_a, err_a = proc_a.communicate(timeout=5)
                    self.fail(f"wizard A exited early ({proc_a.returncode}): {err_a}\n{out_a}")
                if time.monotonic() >= deadline:
                    self.fail("timed out waiting for wizard A barrier")
                time.sleep(0.05)

            thread_b.start()
            thread_b.join(timeout=0.5)
            self.assertTrue(thread_b.is_alive())
            self.assertFalse(ov_b.exists())
            self.assertFalse((wiz_gw / "ca").exists())
            self.assertEqual(list(wiz_gw.glob("gateway-*")), [])
        finally:
            resume_flag.write_text("go\n", encoding="utf-8")
            out_a, err_a = proc_a.communicate(timeout=120)
            if thread_b.is_alive() or b_errors:
                thread_b.join(timeout=60)
            elif thread_b.ident is not None:
                thread_b.join(timeout=60)

        self.assertNotEqual(proc_a.returncode, 0)
        self.assertEqual(b_errors, [], repr(b_errors))
        self.assertTrue(ov_b.is_file())
        self.assertTrue((wiz_gw / "ca" / "ca.crt").is_file())
        self.assertEqual(stat.S_IMODE((wiz_gw / "ca" / "key.pem").stat().st_mode), 0o600)
        vols_b = json.loads(ov_b.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
        gw_conf_b = Path([m["source"] for m in vols_b if m["target"] == "/etc/nginx/conf.d/default.conf"][0])
        rel_b = Path([m["source"] for m in vols_b if m["target"] == "/etc/mega-tls"][0])
        self.assertTrue(gw_conf_b.is_file())
        self.assertTrue((rel_b / "server.crt").is_file())
        _openssl("verify", "-purpose", "sslserver", "-CAfile", str(wiz_gw / "ca" / "ca.crt"), str(rel_b / "server.crt"))
        tls_gateway.prune_tls_releases(wiz_gw, overlay_path=ov_b, commit=True)
        self.assertTrue((wiz_gw / "ca" / "ca.crt").is_file())
        self.assertTrue(gw_conf_b.is_file())
        self.assertTrue((rel_b / "server.crt").is_file())

        # Part 2: direct transaction-ownership gating preserves peer ca/, tls/, and gateway-* across dl07_restore_publication.
        own_gw = self.tmp / "p12-own-gw"
        own_state = self.tmp / "p12-own-state"
        own_tmp = self.tmp / "p12-own-tmp"
        own_gw.mkdir(mode=0o700)
        own_tmp.mkdir(mode=0o700)
        (own_state / "secrets").mkdir(mode=0o700, parents=True)
        ov_peer = self.tmp / "p12-ov-peer.json"
        own_script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{own_tmp}"; TUI_LOG="{own_tmp}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{own_gw}"; AUTHORITY_ROOT="{own_gw}"; STATE_DIR="{own_state}"; DEPLOY_DIR="$STATE_DIR"
OVERRIDE_FILE="{own_gw}/deploy-local.compose.yml"
FINAL_COMPOSE_FILE=""
dl07_backup_publication
python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from deploy_local.py import app; app.gateway_overlay(sys.argv[2], sys.argv[3], sys.argv[4], "192.0.2.88", "", "8443", "9443", "10443")' "{ROOT / "scripts"}" "{eff}" "{ov_peer}" "{own_gw}"
dl07_restore_publication
"""
        own_proc = subprocess.run(["bash", "-c", own_script], env=env_a, capture_output=True, text=True, timeout=60)
        self.assertEqual(own_proc.returncode, 0, own_proc.stderr + own_proc.stdout)
        vols_peer = json.loads(ov_peer.read_text(encoding="utf-8"))["services"]["nginx"]["volumes"]
        gw_conf_peer = Path([m["source"] for m in vols_peer if m["target"] == "/etc/nginx/conf.d/default.conf"][0])
        rel_peer = Path([m["source"] for m in vols_peer if m["target"] == "/etc/mega-tls"][0])
        self.assertTrue((own_gw / "ca" / "ca.crt").is_file())
        self.assertTrue((own_gw / "tls" / "server.crt").is_file())
        self.assertTrue(gw_conf_peer.is_file())
        tls_gateway.prune_tls_releases(own_gw, overlay_path=ov_peer, commit=True)
        self.assertTrue((own_gw / "ca" / "ca.crt").is_file())
        self.assertTrue(gw_conf_peer.is_file())
        self.assertTrue((rel_peer / "server.crt").is_file())

    def test_dl86_r73_p1_3_post_replace_committed_journal_eio_reconciles_with_recovery(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        pending_res = pending_path.resolve()
        real_fsync = tls_gateway._fsync_path
        real_stage = tls_gateway._stage_sibling_file

        def fail_committed_fsync_after_replace(path):
            if Path(path).resolve() == pending_res and pending_path.is_file():
                doc = json.loads(pending_path.read_text(encoding="utf-8"))
                if doc.get("phase") == "committed":
                    raise OSError(errno.EIO, "injected post-replace committed fsync EIO")
            return real_fsync(path)

        def fail_rb_sibling_stage(target, data, mode=0o600):
            if Path(target).resolve() == pending_res:
                doc = json.loads(data.decode("utf-8"))
                if doc.get("phase") == "rolling_back" and pending_path.is_file():
                    raise OSError(errno.ENOSPC, "injected rolling_back staging ENOSPC")
            return real_stage(target, data, mode=mode)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_committed_fsync_after_replace), \
             patch.object(tls_gateway, "_stage_sibling_file", side_effect=fail_rb_sibling_stage):
            res = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertEqual(res["status"], "issued")
        self.assertTrue(any(
            w.get("code") == "TLS_CLEANUP_WARNING" and w.get("recovery_status") == "committed_journal_pending"
            for w in res.get("warnings", [])
        ), res)
        new_cert, new_key = self._assert_live_pair(self.root)
        self.assertNotEqual(new_cert, orig_cert)
        self.assertNotEqual(new_key, orig_key)
        self.assertTrue(pending_path.is_file())
        journal = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(journal["phase"], "committed")
        displaced = Path(journal["displaced_dir"])
        self.assertEqual((displaced / "server.crt").read_bytes(), orig_cert)
        self.assertEqual((displaced / "key.pem").read_bytes(), orig_key)

        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "committed"})
        self.assertFalse(pending_path.exists())
        self.assertFalse(displaced.exists())
        self.assertEqual(self._assert_live_pair(self.root), (new_cert, new_key))

        # Direct retry after the same post-replace EIO + ENOSPC fault also agrees and finalizes cleanly.
        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_committed_fsync_after_replace), \
             patch.object(tls_gateway, "_stage_sibling_file", side_effect=fail_rb_sibling_stage):
            res2 = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res2["status"], "issued")
        self.assertTrue(pending_path.is_file())
        res3 = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res3["status"], "issued")
        self.assertFalse(pending_path.exists())
        self.assertEqual(list((self.root / "tls-releases").glob(".tls-next-*")), [])

    def test_dl86_r73_p2_1_first_and_retry_cleanup_preserve_displaced_dir_until_journal_and_root_fsync_succeed(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        cert_a, key_a = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        releases_dir = self.root / "tls-releases"
        root_res = self.root.resolve()
        real_fsync = tls_gateway._fsync_path
        real_unlink = Path.unlink
        real_issue_leaf = tls_gateway._issue_leaf

        # (a) First cleanup: permit unlink, fail root fsync -> displaced A preserved.
        root_fsync_calls = [0]

        def fail_first_post_unlink_root_fsync(path):
            if Path(path).resolve() == root_res and not pending_path.exists():
                root_fsync_calls[0] += 1
                if root_fsync_calls[0] == 1:
                    raise OSError(errno.EIO, "injected first cleanup root fsync EIO")
            return real_fsync(path)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_first_post_unlink_root_fsync):
            res_first = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertEqual(res_first["status"], "issued")
        self.assertTrue(any(
            w.get("code") == "TLS_CLEANUP_WARNING" and w.get("recovery_status") == "committed_fsync_pending"
            for w in res_first.get("warnings", [])
        ), res_first)
        disp_first = list(releases_dir.glob(".tls-next-*"))
        self.assertEqual(len(disp_first), 1)
        self.assertEqual((disp_first[0] / "server.crt").read_bytes(), cert_a)
        self.assertEqual((disp_first[0] / "key.pem").read_bytes(), key_a)
        shutil.rmtree(disp_first[0])

        # (b) Retry cleanup: fail first unlink leaving committed journal + displaced B,
        # then on retry permit unlink and fail root fsync with EIO.
        cert_b, key_b = self._assert_live_pair(self.root)

        pending_res = pending_path.resolve()

        def fail_journal_unlink_once(self_p, *args, **kwargs):
            if Path(self_p).resolve() == pending_res:
                raise OSError(errno.EACCES, "injected initial unlink failure")
            return real_unlink(self_p, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink_once):
            res_b = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res_b["status"], "issued")
        self.assertTrue(pending_path.is_file())
        journal_b = json.loads(pending_path.read_text(encoding="utf-8"))
        disp_b = Path(journal_b["displaced_dir"])
        self.assertEqual((disp_b / "server.crt").read_bytes(), cert_b)
        self.assertEqual((disp_b / "key.pem").read_bytes(), key_b)

        saw_before_signing = []
        retry_fsync_failed = [False]

        def fail_retry_root_fsync_once(path):
            if Path(path).resolve() == root_res and not retry_fsync_failed[0] and not pending_path.exists():
                retry_fsync_failed[0] = True
                raise OSError(errno.EIO, "injected retry root fsync EIO")
            return real_fsync(path)

        def inspect_before_signing(ca_cert, ca_key, tls_dir, bind_ip, domain, stage_parent=None):
            saw_before_signing.append((disp_b.is_dir(), (disp_b / "server.crt").read_bytes() if disp_b.is_dir() else None))
            return real_issue_leaf(ca_cert, ca_key, tls_dir, bind_ip, domain, stage_parent=stage_parent)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_retry_root_fsync_once), \
             patch.object(tls_gateway, "_issue_leaf", side_effect=inspect_before_signing):
            res_retry = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")

        self.assertTrue(retry_fsync_failed[0])
        self.assertEqual(saw_before_signing, [(True, cert_b)])
        self.assertEqual(res_retry["status"], "issued")
        self.assertTrue(any(
            w.get("code") == "TLS_CLEANUP_WARNING" and w.get("recovery_status") == "committed_fsync_pending"
            for w in res_retry.get("warnings", [])
        ), res_retry)
        self.assertTrue(disp_b.is_dir())
        self.assertEqual((disp_b / "server.crt").read_bytes(), cert_b)
        self.assertEqual((disp_b / "key.pem").read_bytes(), key_b)

    def test_dl86_r74_p1_1_wizard_late_conflict_preserves_ca_key_and_tls_absent_sentinel(self):
        eff = self.tmp / "r74-p11-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"image": "fixture/postgres:1", "ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"image": "fixture/redis:1", "ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"image": "fixture/rustfs:1", "ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"image": "fixture/mega2:1", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })

        def _wizard_prelude(gw_dir, state_dir, tmp_dir):
            return f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{state_dir}"; DEPLOY_DIR="$STATE_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}; dl06_verify_final_labels() {{ :; }}
dl06_orb_dns_probe() {{ :; }}; dl06_write_scope_evidence() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
run_builder() {{ echo unchanged; }}
dl_credentials() {{ return 0; }}
prepare_host_volume_dirs() {{ :; }}; remove_our_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{eff}"
    return 0
  fi
  return 0
}}
"""

        # 1. Late ca/ca.key conflict created inside wrapped _dl86_run_auto_ca_gate after backup/trap arming
        #    must be preserved intact on rollback (not deleted under CA_ABSENT).
        gw_ca = self.tmp / "p11-ca-gw"
        st_ca = self.tmp / "p11-ca-state"
        tmp_ca = self.tmp / "p11-ca-tmp"
        tmp_ca.mkdir(mode=0o700)
        (st_ca / "secrets").mkdir(mode=0o700, parents=True)
        script_ca = _wizard_prelude(gw_ca, st_ca, tmp_ca) + """
orig_gate=$(declare -f _dl86_run_auto_ca_gate)
eval "orig_${orig_gate}"
_dl86_run_auto_ca_gate() {
  mkdir -p "$GATEWAY_DIR/ca"
  chmod 0700 "$GATEWAY_DIR/ca"
  printf 'SENTINEL-CA-KEY\\n' > "$GATEWAY_DIR/ca/ca.key"
  chmod 0600 "$GATEWAY_DIR/ca/ca.key"
  orig__dl86_run_auto_ca_gate "$@"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack
"""
        proc_ca = subprocess.run(["bash", "-c", script_ca], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc_ca.returncode, 0)
        self.assertIn("TLS_CA_KEY_CONFLICT", proc_ca.stderr)
        self.assertTrue((gw_ca / "ca").is_dir())
        self.assertEqual(stat.S_IMODE((gw_ca / "ca").stat().st_mode), 0o700)
        self.assertTrue((gw_ca / "ca" / "ca.key").is_file())
        self.assertEqual((gw_ca / "ca" / "ca.key").read_bytes(), b"SENTINEL-CA-KEY\n")
        self.assertEqual(stat.S_IMODE((gw_ca / "ca" / "ca.key").stat().st_mode), 0o600)
        self.assertFalse((gw_ca / "ca" / "ca.crt").exists())

        # 2. Late tls/ sentinel created inside wrapped _dl86_run_auto_ca_gate after backup/trap arming
        #    must be preserved intact on rollback (not deleted under TLS_ABSENT).
        gw_tls = self.tmp / "p11-tls-gw"
        st_tls = self.tmp / "p11-tls-state"
        tmp_tls = self.tmp / "p11-tls-tmp"
        tmp_tls.mkdir(mode=0o700)
        (st_tls / "secrets").mkdir(mode=0o700, parents=True)
        script_tls = _wizard_prelude(gw_tls, st_tls, tmp_tls) + """
orig_gate=$(declare -f _dl86_run_auto_ca_gate)
eval "orig_${orig_gate}"
_dl86_run_auto_ca_gate() {
  mkdir -p "$GATEWAY_DIR/tls"
  chmod 0700 "$GATEWAY_DIR/tls"
  printf 'SENTINEL-TLS\\n' > "$GATEWAY_DIR/tls/sentinel.txt"
  chmod 0600 "$GATEWAY_DIR/tls/sentinel.txt"
  orig__dl86_run_auto_ca_gate "$@"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack
"""
        proc_tls = subprocess.run(["bash", "-c", script_tls], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc_tls.returncode, 0)
        self.assertIn("TLS_LEAF_CREATE_FAILED", proc_tls.stderr)
        self.assertTrue((gw_tls / "tls").is_dir())
        self.assertEqual((gw_tls / "tls" / "sentinel.txt").read_bytes(), b"SENTINEL-TLS\n")

        # 3. Even if DL86_TX_CA_OWNED=1 or DL86_TX_TLS_OWNED=1 is pre-set without verified positive creation
        #    evidence, dl07_restore_publication must preserve conflicting ca/ca.key and tls/sentinel and fail closed.
        gw_pre = self.tmp / "p11-preset-gw"
        st_pre = self.tmp / "p11-preset-state"
        tmp_pre = self.tmp / "p11-preset-tmp"
        gw_pre.mkdir(mode=0o700)
        tmp_pre.mkdir(mode=0o700)
        (st_pre / "secrets").mkdir(mode=0o700, parents=True)
        script_preset = _wizard_prelude(gw_pre, st_pre, tmp_pre) + """
FINAL_COMPOSE_FILE=""
dl07_backup_publication
mkdir -p "$GATEWAY_DIR/ca" "$GATEWAY_DIR/tls"
chmod 0700 "$GATEWAY_DIR/ca" "$GATEWAY_DIR/tls"
printf 'PRESET-CA-SENTINEL\\n' > "$GATEWAY_DIR/ca/ca.key"
printf 'PRESET-TLS-SENTINEL\\n' > "$GATEWAY_DIR/tls/sentinel.txt"
chmod 0600 "$GATEWAY_DIR/ca/ca.key" "$GATEWAY_DIR/tls/sentinel.txt"
DL86_TX_CA_OWNED=1
DL86_TX_TLS_OWNED=1
dl07_restore_publication
"""
        proc_pre = subprocess.run(["bash", "-c", script_preset], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc_pre.returncode, 0)
        self.assertIn("Rollback incomplete", proc_pre.stderr)
        self.assertEqual((gw_pre / "ca" / "ca.key").read_bytes(), b"PRESET-CA-SENTINEL\n")
        self.assertEqual((gw_pre / "tls" / "sentinel.txt").read_bytes(), b"PRESET-TLS-SENTINEL\n")

        # 4. Positive control: when _dl86_run_auto_ca_gate actually creates ca/ and tls/ and a later step fails,
        #    rollback verifies the exact created directories + pairs and cleans up both.
        gw_pos = self.tmp / "p11-pos-gw"
        st_pos = self.tmp / "p11-pos-state"
        tmp_pos = self.tmp / "p11-pos-tmp"
        tmp_pos.mkdir(mode=0o700)
        (st_pos / "secrets").mkdir(mode=0o700, parents=True)
        script_pos = _wizard_prelude(gw_pos, st_pos, tmp_pos) + """
dlwb_prepare_override() {
  echo "injected post-ca failure" >&2
  return 1
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack
"""
        proc_pos = subprocess.run(["bash", "-c", script_pos], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc_pos.returncode, 0)
        self.assertFalse((gw_pos / "ca").exists())
        self.assertFalse((gw_pos / "tls").exists())

    def test_dl86_r74_p1_2_two_process_opposite_install_locks_no_deadlock(self):
        import fcntl

        child_code = """
import fcntl, json, os, sys, time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from deploy_local.py import tls_gateway

root = Path(sys.argv[2])
explicit_arg = sys.argv[3] or None
own_flag = Path(sys.argv[4])
peer_flag = Path(sys.argv[5])
out_json = Path(sys.argv[6])

watch_paths = {
    os.path.realpath(root / "install.lock"): str((root / "install.lock").resolve()),
    os.path.realpath(root.parent / "install.lock"): str((root.parent / "install.lock").resolve()),
}
watch_inodes = {}
for rp in watch_paths:
    st = os.stat(rp)
    watch_inodes[(st.st_dev, st.st_ino)] = rp

real_flock = fcntl.flock
locked_order = []
paused = [False]

def wrapped_flock(fd, flags):
    res = real_flock(fd, flags)
    if flags & fcntl.LOCK_EX:
        st = os.fstat(fd)
        rp = watch_inodes.get((st.st_dev, st.st_ino))
        if rp is not None:
            locked_order.append(rp)
            if not paused[0]:
                paused[0] = True
                own_flag.write_text("1\\n", encoding="utf-8")
                deadline = time.monotonic() + 0.3
                while not peer_flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
    return res

tls_gateway.fcntl.flock = wrapped_flock
report = tls_gateway.ensure_auto_ca(root, "127.0.0.1", install_lock=explicit_arg)
out_json.write_text(json.dumps({"status": report["status"], "locked_order": locked_order}), encoding="utf-8")
"""

        for subdir_name in ("R", "sub"):
            with self.subTest(subdir=subdir_name):
                parent = self.tmp / f"p12-parent-{subdir_name}"
                parent.mkdir(mode=0o700)
                gw_dir = parent / subdir_name
                gw_dir.mkdir(mode=0o700)
                parent_lock = parent / "install.lock"
                proj_lock = gw_dir / "install.lock"
                parent_lock.touch(mode=0o600)
                proj_lock.touch(mode=0o600)

                flag_a = self.tmp / f"p12-flag-a-{subdir_name}"
                flag_b = self.tmp / f"p12-flag-b-{subdir_name}"
                out_a = self.tmp / f"p12-out-a-{subdir_name}.json"
                out_b = self.tmp / f"p12-out-b-{subdir_name}.json"

                proc_a = subprocess.Popen(
                    [
                        sys.executable, "-I", "-B", "-c", child_code,
                        str(ROOT / "scripts"), str(gw_dir), "", str(flag_a), str(flag_b), str(out_a),
                    ],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                proc_b = subprocess.Popen(
                    [
                        sys.executable, "-I", "-B", "-c", child_code,
                        str(ROOT / "scripts"), str(gw_dir), str(parent_lock), str(flag_b), str(flag_a), str(out_b),
                    ],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                stdout_a, stderr_a = proc_a.communicate(timeout=20)
                stdout_b, stderr_b = proc_b.communicate(timeout=20)
                self.assertEqual(proc_a.returncode, 0, stderr_a + stdout_a)
                self.assertEqual(proc_b.returncode, 0, stderr_b + stdout_b)
                doc_a = json.loads(out_a.read_text(encoding="utf-8"))
                doc_b = json.loads(out_b.read_text(encoding="utf-8"))
                self.assertEqual(doc_a["status"], "issued")
                self.assertEqual(doc_b["status"], "issued")
                self.assertGreaterEqual(len(doc_a["locked_order"]), 2)
                self.assertEqual(doc_a["locked_order"], doc_b["locked_order"])

        # Inherited lock holding sub/install.lock while peer holds parent/install.lock must exit with
        # structured TLS_GATEWAY_BUSY rather than deadlocking.
        inh_parent = self.tmp / "p12-inh-parent"
        inh_parent.mkdir(mode=0o700)
        inh_gw = inh_parent / "sub"
        inh_gw.mkdir(mode=0o700)
        inh_parent_lock = inh_parent / "install.lock"
        inh_proj_lock = inh_gw / "install.lock"
        p_fd = os.open(inh_parent_lock, os.O_CREAT | os.O_RDWR, 0o600)
        c_fd = os.open(inh_proj_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(p_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(c_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.set_inheritable(c_fd, True)
            inh_script = """
import json, sys
sys.path.insert(0, sys.argv[1])
from deploy_local.py import secrets_mgr as sm, tls_gateway
try:
    tls_gateway.ensure_auto_ca(sys.argv[2], "127.0.0.1", install_lock=sys.argv[3], in_install_lock=True, install_lock_fd=int(sys.argv[4]))
except sm.Refusal as exc:
    print(exc.code)
    sys.exit(0)
sys.exit(1)
"""
            inh_proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", inh_script, str(ROOT / "scripts"), str(inh_gw), str(inh_proj_lock), str(c_fd)],
                pass_fds=(c_fd,), capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(inh_proc.returncode, 0, inh_proc.stderr + inh_proc.stdout)
            self.assertEqual(inh_proc.stdout.strip(), "TLS_GATEWAY_BUSY")
        finally:
            fcntl.flock(c_fd, fcntl.LOCK_UN)
            fcntl.flock(p_fd, fcntl.LOCK_UN)
            os.close(c_fd)
            os.close(p_fd)

    def test_dl86_r74_p2_1_recover_gateway_preserves_displaced_dir_when_journal_unlink_fails(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        orig_cert, orig_key = self._assert_live_pair(self.root)
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME
        pending_path = self.root / pending_name

        def fail_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise OSError(errno.EACCES, "injected persistent journal unlink error")
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink):
            res = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(res["status"], "issued")
            self.assertTrue(pending_path.is_file())
            journal_doc = json.loads(pending_path.read_text(encoding="utf-8"))
            displaced_dir = Path(journal_doc["displaced_dir"])
            self.assertTrue(displaced_dir.is_dir())
            self.assertEqual((displaced_dir / "server.crt").read_bytes(), orig_cert)
            self.assertEqual((displaced_dir / "key.pem").read_bytes(), orig_key)

            # Calling recover_pending_tls_activation while Path.unlink fails must refuse BEFORE touching displaced_dir.
            with self.assertRaises(sm.Refusal) as rec_err:
                tls_gateway.recover_pending_tls_activation(self.root)
            self.assertEqual(rec_err.exception.code, "TLS_ACTIVATION_PENDING")
            self.assertTrue(pending_path.is_file())
            self.assertTrue(displaced_dir.is_dir())
            self.assertEqual((displaced_dir / "server.crt").read_bytes(), orig_cert)
            self.assertEqual((displaced_dir / "key.pem").read_bytes(), orig_key)

        rec = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(rec, {"recovered": True, "action": "committed"})
        self.assertFalse(pending_path.exists())
        self.assertFalse(displaced_dir.exists())

    def test_dl86_r74_p2_2_overlay_resolve_or_issue_preserves_displaced_dir_on_retry_fsync_eio(self):
        tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        cert_b, key_b = self._assert_live_pair(self.root)
        pending_path = self.root / tls_gateway._PENDING_AUTO_CA_NAME
        pending_res = pending_path.resolve()
        root_res = self.root.resolve()
        real_unlink = Path.unlink
        real_fsync = tls_gateway._fsync_path
        real_issue_leaf = tls_gateway._issue_leaf

        def fail_journal_unlink_once(self_p, *args, **kwargs):
            if Path(self_p).resolve() == pending_res:
                raise OSError(errno.EACCES, "injected initial unlink failure")
            return real_unlink(self_p, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink_once):
            res_b = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(res_b["status"], "issued")
        self.assertTrue(pending_path.is_file())
        journal_b = json.loads(pending_path.read_text(encoding="utf-8"))
        disp_b = Path(journal_b["displaced_dir"])
        self.assertEqual((disp_b / "server.crt").read_bytes(), cert_b)
        self.assertEqual((disp_b / "key.pem").read_bytes(), key_b)

        saw_before_signing = []
        retry_fsync_failed = [False]

        def fail_retry_root_fsync_once(path):
            if Path(path).resolve() == root_res and not retry_fsync_failed[0] and not pending_path.exists():
                retry_fsync_failed[0] = True
                raise OSError(errno.EIO, "injected retry root fsync EIO")
            return real_fsync(path)

        def inspect_before_signing(ca_cert, ca_key, tls_dir, bind_ip, domain, stage_parent=None):
            saw_before_signing.append((disp_b.is_dir(), (disp_b / "server.crt").read_bytes() if disp_b.is_dir() else None))
            return real_issue_leaf(ca_cert, ca_key, tls_dir, bind_ip, domain, stage_parent=stage_parent)

        with patch.object(tls_gateway, "_fsync_path", side_effect=fail_retry_root_fsync_once), \
             patch.object(tls_gateway, "_issue_leaf", side_effect=inspect_before_signing):
            selected = tls_gateway.resolve_or_issue_auto_ca_release(
                self.root, "127.0.0.1", "gateway.example.test", preissued=False
            )

        self.assertTrue(retry_fsync_failed[0])
        self.assertEqual(saw_before_signing, [(True, cert_b)])
        self.assertTrue(disp_b.is_dir())
        self.assertEqual((disp_b / "server.crt").read_bytes(), cert_b)
        self.assertEqual((disp_b / "key.pem").read_bytes(), key_b)
        self.assertTrue(selected.is_dir())
        self.assertTrue((selected / "server.crt").is_file())
        self.assertTrue((selected / "key.pem").is_file())

    def test_dl86_r75_committed_forward_failure_refuses_before_rollback(self):
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME
        pending_path = self.root / pending_name

        def fail_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise OSError("injected journal unlink error")
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_journal_unlink):
            issued = tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(issued["status"], "issued")
        journal_bytes = pending_path.read_bytes()
        journal = json.loads(journal_bytes.decode("utf-8"))
        self.assertEqual(journal["phase"], "committed")
        self.assertIs(journal["pre_exists"], False)
        live_cert = (self.root / "tls" / "server.crt").read_bytes()
        release = Path(journal["release_dir"])
        (release / "server.crt").chmod(0o600)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(caught.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(pending_path.read_bytes(), journal_bytes)
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert)
        self.assertEqual((release / "server.crt").stat().st_mode & 0o777, 0o600)
        (release / "server.crt").chmod(0o644)
        finished = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(finished.get("action"), "committed")
        self.assertFalse(pending_path.exists())
        self.assertEqual((self.root / "tls" / "server.crt").read_bytes(), live_cert)

    def test_dl86_r75_leaf_failure_rolls_back_newly_created_ca(self):
        gw_dir = self.tmp / "r75-leaf-gw"
        tmp_dir = self.tmp / "r75-leaf-tmp"
        tmp_dir.mkdir(mode=0o700)
        shim = self.tmp / "r75-openssl-bin"
        shim.mkdir(mode=0o700)
        real = shutil.which("openssl")
        self.assertTrue(real)
        wrapper = shim / "openssl"
        wrapper.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"req\" ] && [ \"$2\" = \"-new\" ]; then\n"
            "  exit 1\n"
            "fi\n"
            "exec \"%s\" \"$@\"\n" % real,
            encoding="utf-8",
        )
        os.chmod(wrapper, 0o755)
        state = schema.load_state(cli_values={
            "deployment.mode": "storage-only",
            "deployment.platform": "linux",
            "deployment.project_name": "p1",
            "deployment.deploy_dir": str(self.tmp / "r75-deploy"),
        })
        model = compose_gen.build_model(state)
        for service, spec in model["services"].items():
            spec.setdefault("image", f"fixture/{service}:1")
        model["services"]["mega2"].setdefault("environment", {}).update({"MEGA_RUSTFS__S3_PORT": "9000"})
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"].setdefault("rustfs", {}).setdefault(
            "ports", [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}]
        )
        effective_path = tmp_dir / "effective-fixture.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.tmp / "r75-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.tmp}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; printf 'services: {{}}\\n' >"$DL06_LABELS_FILE"; }}
dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' >"$DLWB_OVERRIDE_FILE"; }}
dl08_cedar_install_guard() {{ :; }}
run_builder() {{ echo unchanged; }}
dl_credentials() {{ printf 'services: {{}}\\n' >"$TMP_DIR/deploy-local.compose.yml.candidate"; return 0; }}
prepare_host_volume_dirs() {{ :; }}
remove_our_gateway() {{ :; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{effective_path}"
    return 0
  fi
  return 0
}}
curl() {{ printf '%s\\n' '{{"paths":{{}}}}'; return 0; }}
apply_stack
"""
        env = _clean_env({
            "TMPDIR": str(self.tmp),
            "HOME": str(self.tmp),
            "PATH": str(shim) + os.pathsep + os.environ.get("PATH", ""),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        failed = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=180)
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        self.assertFalse((gw_dir / "ca" / "ca.crt").exists())
        self.assertFalse((gw_dir / "ca" / "key.pem").exists())
        self.assertEqual(list(gw_dir.glob(".ca-stage-*")), [])

    def test_dl86_r75_ca_rename_crash_recovers_both_sides_and_keeps_unmarked(self):
        scripts_root = str(Path(__file__).resolve().parents[1])
        child = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from deploy_local.py import tls_gateway\n"
            "phase = sys.argv[3]\n"
            "real_rename = os.rename\n"
            "def crash_rename(src, dst):\n"
            "    src_b = os.path.basename(src)\n"
            "    dst_b = os.path.basename(dst)\n"
            "    if src_b.startswith('.ca-stage-') and dst_b == 'ca':\n"
            "        if phase == 'post':\n"
            "            real_rename(src, dst)\n"
            "        os._exit(99)\n"
            "    return real_rename(src, dst)\n"
            "os.rename = crash_rename\n"
            "tls_gateway.ensure_auto_ca(sys.argv[2], '127.0.0.1', 'gateway.example.test')\n"
        )
        for phase in ("pre", "post"):
            crash_root = self.tmp / f"r75-rename-{phase}"
            crash_root.mkdir(mode=0o700)
            unmarked = crash_root / ".ca-stage-unrelated"
            unmarked.mkdir(mode=0o700)
            (unmarked / "keep.txt").write_text("keep\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", child, scripts_root, str(crash_root), phase],
                env=_clean_env({"TMPDIR": str(self.tmp)}),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 99, proc.stderr)
            recovered = tls_gateway.ensure_auto_ca(crash_root, "127.0.0.1", "gateway.example.test")
            self.assertEqual(recovered["status"], "issued")
            leftovers = [p for p in crash_root.glob(".ca-stage-*") if p.name != ".ca-stage-unrelated"]
            self.assertEqual(leftovers, [])
            self.assertEqual((unmarked / "keep.txt").read_text(encoding="utf-8"), "keep\n")
            self.assertFalse((crash_root / "ca" / tls_gateway._STAGING_MARKER_NAME).exists())
            self.assertEqual(stat.S_IMODE((crash_root / "ca" / "key.pem").stat().st_mode), 0o600)
            self.assertEqual(list(crash_root.glob(".ca-publish-*.json")), [])

    def test_dl86_r75_custom_result_includes_gateway_release_dir(self):
        ca_dir = self.tmp / "r75-custom-ca"
        ca_dir.mkdir(mode=0o700)
        ca_key = ca_dir / "ca.key"
        ca_cert = ca_dir / "ca.crt"
        _openssl("genrsa", "-out", str(ca_key), "2048")
        _openssl("req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", "3650", "-subj", "/CN=R75 CA", "-out", str(ca_cert))
        key = self.tmp / "r75-custom.key"
        cert = self.tmp / "r75-custom.crt"
        csr = self.tmp / "r75-custom.csr"
        ext = self.tmp / "r75-custom.ext"
        _openssl("genrsa", "-out", str(key), "2048")
        os.chmod(key, 0o600)
        _openssl("req", "-new", "-key", str(key), "-subj", "/CN=gateway.example.test", "-out", str(csr))
        ext.write_text("basicConstraints=CA:FALSE\nsubjectAltName=IP:192.0.2.10,DNS:gateway.example.test\nextendedKeyUsage=serverAuth\n", encoding="utf-8")
        _openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial", "-out", str(cert), "-days", "90", "-sha256", "-extfile", str(ext))
        eff = self.tmp / "r75-custom-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        gw = self.tmp / "r75-custom-gw"
        gw.mkdir(mode=0o700)
        overlay = self.tmp / "r75-custom-overlay.json"
        with patch.dict("os.environ", {"SSL_CERT_FILE": str(ca_cert)}):
            result = tls_gateway.custom_gateway_overlay(
                eff, overlay, gw,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key, ca_file=ca_cert,
            )
        release = result.get("gateway_release_dir")
        self.assertTrue(isinstance(release, str) and release)
        self.assertTrue(os.path.basename(release).startswith("gateway-"), release)
        self.assertTrue(Path(release).is_dir())


    def test_dl86_r76_first_issuance_interrupt_preserves_committed_ca(self):
        real_unlink = Path.unlink
        pending_name = tls_gateway._PENDING_AUTO_CA_NAME

        def interrupt_journal_unlink(path_self, *args, **kwargs):
            if path_self.name == pending_name:
                raise KeyboardInterrupt()
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=interrupt_journal_unlink):
            with self.assertRaises(KeyboardInterrupt):
                tls_gateway.ensure_auto_ca(self.root, "127.0.0.1", "gateway.example.test")
        pending_path = self.root / pending_name
        journal = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(journal["phase"], "committed")
        self.assertTrue((self.root / "tls" / "server.crt").is_file())
        self.assertTrue(Path(journal["release_dir"]).is_dir())
        self.assertTrue((self.root / "ca" / "key.pem").is_file())
        self.assertTrue((self.root / "ca" / "ca.crt").is_file())
        ca_key = (self.root / "ca" / "key.pem").read_bytes()
        recovered = tls_gateway.recover_pending_tls_activation(self.root)
        self.assertEqual(recovered.get("action"), "committed")
        self.assertEqual((self.root / "ca" / "key.pem").read_bytes(), ca_key)
        self.assertTrue((self.root / "ca" / "ca.crt").is_file())

    def test_dl86_r76_ca_recovery_requires_marker_and_canonical_record(self):
        scripts_root = str(Path(__file__).resolve().parents[1])
        child = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from deploy_local.py import tls_gateway\n"
            "real_rename = os.rename\n"
            "def crash_rename(src, dst):\n"
            "    src_b = os.path.basename(src)\n"
            "    dst_b = os.path.basename(dst)\n"
            "    if src_b.startswith('.ca-stage-') and dst_b == 'ca':\n"
            "        os._exit(99)\n"
            "    return real_rename(src, dst)\n"
            "os.rename = crash_rename\n"
            "tls_gateway.ensure_auto_ca(sys.argv[2], '127.0.0.1', 'gateway.example.test')\n"
        )
        crash_root = self.tmp / "r76-ca-recovery"
        crash_root.mkdir(mode=0o700)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child, scripts_root, str(crash_root)],
            env=_clean_env({"TMPDIR": str(self.tmp)}),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 99, proc.stderr)
        stages = [path for path in crash_root.glob(".ca-stage-*") if path.is_dir()]
        self.assertEqual(len(stages), 1)
        records = list(crash_root.glob(".ca-publish-*.json"))
        self.assertEqual(len(records), 1)
        copy = crash_root / ".ca-stage-unrelated-copy"
        stages[0].rename(copy)
        marker = copy / tls_gateway._STAGING_MARKER_NAME
        if marker.exists() or marker.is_symlink():
            marker.unlink()
        record = json.loads(records[0].read_text(encoding="utf-8"))
        record["stage"] = copy.name
        records[0].write_text(json.dumps(record), encoding="utf-8")
        recovered = tls_gateway.ensure_auto_ca(crash_root, "127.0.0.1", "gateway.example.test")
        self.assertEqual(recovered["status"], "issued")
        self.assertTrue(copy.is_dir())
        self.assertTrue((copy / "ca.crt").is_file())
        self.assertTrue((copy / "key.pem").is_file())
        self.assertFalse((copy / tls_gateway._STAGING_MARKER_NAME).exists())

    def test_dl86_r76_invalid_owner_pid_rejected(self):
        eff = self.tmp / "owner-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=30)
        cases = ("0", "abc", "-1", "2147483648", str(dead.pid))
        for raw in cases:
            overlay = self.tmp / ("owner-%s.json" % raw.replace("-", "neg"))
            child_env = dict(os.environ, DL86_GATEWAY_OWNER_PID=raw, TMPDIR=str(self.tmp))
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); from deploy_local.py import app; raise SystemExit(app.main(sys.argv[2:]))",
                    str(ROOT / "scripts"),
                    "gateway", str(eff), str(overlay), str(self.root), "192.0.2.10", "", "8443", "9443", "10443",
                ],
                env=child_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0, raw + " " + proc.stderr)
            self.assertFalse(overlay.exists(), raw)
        live_overlay = self.tmp / "owner-live.json"
        live_env = dict(
            os.environ,
            DL86_GATEWAY_OWNER_PID=str(os.getpid()),
            TMPDIR=str(self.tmp),
        )
        live = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); from deploy_local.py import app; raise SystemExit(app.main(sys.argv[2:]))",
                str(ROOT / "scripts"),
                "gateway", str(eff), str(live_overlay), str(self.root), "192.0.2.10", "", "8443", "9443", "10443",
            ],
            env=live_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(live.returncode, 0, live.stderr)
        self.assertTrue(live_overlay.is_file())

    def test_dl86_gateway_overlay_refuses_managed_destinations_before_issuance(self):
        eff = self.tmp / "dest-guard-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")

        # 1. Initially absent CA state: managed targets (including aliased parent symlinks) must fail before any CA/TLS issuance.
        absent_gw = self.tmp / "gw-absent-dest"
        absent_alias = self.tmp / "gw-absent-alias"
        absent_alias.symlink_to(absent_gw)
        for bad_dest in (
            absent_gw / "ca" / "key.pem",
            absent_gw / "ca" / "ca.crt",
            absent_gw / "tls" / "key.pem",
            absent_gw / "tls-releases" / "rel1" / "server.crt",
            absent_gw / tls_gateway._GATEWAY_LOCK_NAME,
            absent_gw / "install.lock",
            absent_gw / tls_gateway._COMMITTED_STATE_NAME,
            absent_gw / tls_gateway._RESERVATIONS_DIR_NAME / "r1.json",
            absent_alias / "ca" / "key.pem",
        ):
            with self.subTest(phase="absent", bad_dest=str(bad_dest)):
                with self.assertRaises(sm.Refusal) as caught:
                    app.gateway_overlay(str(eff), str(bad_dest), str(absent_gw), "192.0.2.10", "", "8443", "9443", "10443")
                self.assertEqual(caught.exception.code, "TLS_ARGUMENT_INVALID")
                self.assertFalse(absent_gw.exists())

        # 2. Present CA/TLS state: direct app.gateway_overlay, CLI main, and locked publisher refuse without mutating keys, certs, locks, or releases.
        present_gw = self.tmp / "gw-present-dest"
        res = tls_gateway.ensure_auto_ca(present_gw, "192.0.2.10")
        rel_dir = Path(res["release_dir"])
        ca_key_bytes = (present_gw / "ca" / "key.pem").read_bytes()
        ca_crt_bytes = (present_gw / "ca" / "ca.crt").read_bytes()
        tls_key_bytes = (present_gw / "tls" / "key.pem").read_bytes()
        rel_names = sorted(p.name for p in (present_gw / "tls-releases").iterdir())
        lock_names_before = sorted(p.name for p in present_gw.iterdir() if p.name.endswith(".lock"))
        present_alias = self.tmp / "gw-present-alias"
        present_alias.symlink_to(present_gw)
        key_link = self.tmp / "alias-key-file"
        key_link.symlink_to(present_gw / "ca" / "key.pem")
        for bad_dest in (
            present_gw / "ca" / "key.pem",
            present_gw / "ca" / "ca.crt",
            present_gw / "tls" / "key.pem",
            rel_dir / "server.crt",
            present_gw / tls_gateway._GATEWAY_LOCK_NAME,
            present_gw / "install.lock",
            present_gw / tls_gateway._COMMITTED_STATE_NAME,
            present_alias / "ca" / "key.pem",
            key_link,
        ):
            with self.subTest(phase="present", bad_dest=str(bad_dest)):
                with self.assertRaises(sm.Refusal) as caught:
                    app.gateway_overlay(str(eff), str(bad_dest), str(present_gw), "192.0.2.10", "", "8443", "9443", "10443")
                self.assertEqual(caught.exception.code, "TLS_ARGUMENT_INVALID")
                self.assertEqual((present_gw / "ca" / "key.pem").read_bytes(), ca_key_bytes)
                self.assertEqual((present_gw / "ca" / "ca.crt").read_bytes(), ca_crt_bytes)
                self.assertEqual((present_gw / "tls" / "key.pem").read_bytes(), tls_key_bytes)
                self.assertEqual(sorted(p.name for p in (present_gw / "tls-releases").iterdir()), rel_names)
                self.assertEqual(sorted(p.name for p in present_gw.iterdir() if p.name.endswith(".lock")), lock_names_before)

        # Verify locked publisher recheck rejects a managed destination directly as well.
        res_id = "deadbeef" * 4
        with tls_gateway._tls_operation_locks(present_gw, blocking=True):
            tls_gateway._record_auto_ca_reservation(present_gw, rel_dir, res_id, owner_pid=os.getpid())
            staged_dummy = self.tmp / "staged-overlay.json"
            staged_dummy.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(sm.Refusal) as pub_caught:
                tls_gateway._publish_auto_ca_gateway_overlay_unlocked(
                    present_gw, res_id, rel_dir, staged_dummy, present_gw / "ca" / "key.pem"
                )
            self.assertEqual(pub_caught.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertEqual((present_gw / "ca" / "key.pem").read_bytes(), ca_key_bytes)

        # Parent install.lock and explicit install_lock must both be protected across app.gateway_overlay and public publisher.
        parent_lock = present_gw.parent / "install.lock"
        custom_lock = self.tmp / "custom-install.lock"
        parent_lock.write_bytes(b"PARENT_LOCK_SENTINEL\n")
        custom_lock.write_bytes(b"CUSTOM_LOCK_SENTINEL\n")
        parent_stat_before = os.stat(parent_lock)
        custom_stat_before = os.stat(custom_lock)
        for bad_dest, expected_bytes, stat_before in (
            (parent_lock, b"PARENT_LOCK_SENTINEL\n", parent_stat_before),
            (custom_lock, b"CUSTOM_LOCK_SENTINEL\n", custom_stat_before),
        ):
            with self.subTest(caller="app.gateway_overlay", lock_dest=str(bad_dest)):
                with self.assertRaises(sm.Refusal) as caught:
                    app.gateway_overlay(
                        str(eff), str(bad_dest), str(present_gw), "192.0.2.10", "", "8443", "9443", "10443",
                        install_lock=str(custom_lock),
                    )
                self.assertEqual(caught.exception.code, "TLS_ARGUMENT_INVALID")
                st_after = os.stat(bad_dest)
                self.assertEqual((st_after.st_dev, st_after.st_ino), (stat_before.st_dev, stat_before.st_ino))
                self.assertEqual(bad_dest.read_bytes(), expected_bytes)
                self.assertEqual(sorted(p.name for p in (present_gw / "tls-releases").iterdir()), rel_names)
            with self.subTest(caller="publish_auto_ca_gateway_overlay", lock_dest=str(bad_dest)):
                res_id_pub = ("cafe" * 8) if bad_dest == parent_lock else ("babe" * 8)
                with tls_gateway._tls_operation_locks(present_gw, install_lock=str(custom_lock), blocking=True):
                    tls_gateway._record_auto_ca_reservation(present_gw, rel_dir, res_id_pub, owner_pid=os.getpid())
                with self.assertRaises(sm.Refusal) as pub_caught:
                    tls_gateway.publish_auto_ca_gateway_overlay(
                        present_gw, res_id_pub, rel_dir, staged_dummy, bad_dest, install_lock=str(custom_lock)
                    )
                self.assertEqual(pub_caught.exception.code, "TLS_ARGUMENT_INVALID")
                st_after = os.stat(bad_dest)
                self.assertEqual((st_after.st_dev, st_after.st_ino), (stat_before.st_dev, stat_before.st_ino))
                self.assertEqual(bad_dest.read_bytes(), expected_bytes)
                self.assertEqual(sorted(p.name for p in (present_gw / "tls-releases").iterdir()), rel_names)

    def test_dl86_explicit_python_owner_pid_validated_before_issuance(self):
        eff = self.tmp / "explicit-owner-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=30)
        pid_gw = self.tmp / "gw-explicit-pid"
        bad_pids = (0, -1, True, "abc", 2147483648, "9" * 5000, "0" * 5000, "0" * 5000 + "2147483648", dead.pid)
        issue_calls = [0]
        real_ensure = tls_gateway._ensure_auto_ca_unlocked

        def spy_ensure(*args, **kwargs):
            issue_calls[0] += 1
            return real_ensure(*args, **kwargs)

        with patch.object(tls_gateway, "_ensure_auto_ca_unlocked", side_effect=spy_ensure):
            for idx, bad_pid in enumerate(bad_pids):
                ov_bad = self.tmp / f"explicit-pid-{idx}-{type(bad_pid).__name__}.json"
                with self.subTest(caller="app.gateway_overlay", bad_pid=str(bad_pid)[:32]):
                    with self.assertRaises(sm.Refusal) as c1:
                        app.gateway_overlay(
                            str(eff), str(ov_bad), str(pid_gw), "192.0.2.10", "", "8443", "9443", "10443",
                            owner_pid=bad_pid,
                        )
                    self.assertEqual(c1.exception.code, "TLS_ARGUMENT_INVALID")
                    self.assertFalse(ov_bad.exists())
                with self.subTest(caller="resolve_or_issue_auto_ca_release", bad_pid=str(bad_pid)[:32]):
                    with self.assertRaises(sm.Refusal) as c2:
                        tls_gateway.resolve_or_issue_auto_ca_release(
                            pid_gw, "192.0.2.10", reservation_id="abcd" * 8, owner_pid=bad_pid
                        )
                    self.assertEqual(c2.exception.code, "TLS_ARGUMENT_INVALID")
            for idx, bad_env_pid in enumerate(("9" * 5000, "0" * 5000, "0" * 5000 + "2147483648")):
                ov_env_bad = self.tmp / f"env-pid-{idx}.json"
                with patch.dict("os.environ", {"DL86_GATEWAY_OWNER_PID": bad_env_pid}):
                    with self.assertRaises(sm.Refusal) as c3:
                        app.gateway_overlay(
                            str(eff), str(ov_env_bad), str(pid_gw), "192.0.2.10", "", "8443", "9443", "10443",
                            owner_pid=None,
                        )
                    self.assertEqual(c3.exception.code, "TLS_ARGUMENT_INVALID")
                    self.assertFalse(ov_env_bad.exists())
            self.assertEqual(issue_calls[0], 0)
            self.assertFalse(pid_gw.exists())

            ov_ok = self.tmp / "explicit-pid-live.json"
            app.gateway_overlay(
                str(eff), str(ov_ok), str(pid_gw), "192.0.2.10", "", "8443", "9443", "10443",
                owner_pid=os.getpid(),
            )
            self.assertTrue(ov_ok.is_file())
            self.assertEqual(issue_calls[0], 1)

    def test_dl86_install_lock_aliasing_gateway_lock_refused_without_hang(self):
        # Direct canonical alias on absent root: refuses structured error, creates nothing.
        absent_gw = self.tmp / "alias-absent-gw"
        direct_alias = absent_gw / tls_gateway._GATEWAY_LOCK_NAME
        with self.assertRaises(sm.Refusal) as direct_err:
            tls_gateway.ensure_auto_ca(absent_gw, "192.0.2.10", install_lock=str(direct_alias))
        self.assertEqual(direct_err.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertFalse(absent_gw.exists())

        # Bounded subprocess CLI check (ensures blocking auto-ca never hangs on same-path lock).
        cli_proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                "auto-ca",
                "--root",
                str(absent_gw),
                "--bind",
                "192.0.2.10",
                "--install-lock",
                str(direct_alias),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(cli_proc.returncode, 0)
        self.assertIn("TLS_ARGUMENT_INVALID", cli_proc.stderr)
        self.assertFalse(absent_gw.exists())

        # Hard-link alias on an initialized gateway root: refused before acquisition/issuance (both direct and inherited fd).
        gw_root = self.tmp / "alias-hl-sub" / "gw"
        tls_gateway.init_install_lock(gw_root)
        with tls_gateway._tls_gateway_lock(gw_root):
            pass
        hl_lock = self.tmp / "hardlink-gw.lock"
        os.link(gw_root / tls_gateway._GATEWAY_LOCK_NAME, hl_lock)
        with self.assertRaises(sm.Refusal) as hl_init_err:
            tls_gateway.init_install_lock(gw_root, install_lock=str(hl_lock))
        self.assertEqual(hl_init_err.exception.code, "TLS_ARGUMENT_INVALID")
        with self.assertRaises(sm.Refusal) as hl_err:
            tls_gateway.ensure_auto_ca(gw_root, "192.0.2.10", install_lock=str(hl_lock))
        self.assertEqual(hl_err.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertFalse((gw_root / "ca").exists())
        self.assertFalse((gw_root / "tls").exists())

        fd = os.open(hl_lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cli_inh = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                    "auto-ca",
                    "--root",
                    str(gw_root),
                    "--bind",
                    "192.0.2.10",
                    "--install-lock",
                    str(hl_lock),
                    "--in-install-lock",
                    "--install-lock-fd",
                    str(fd),
                ],
                pass_fds=(fd,),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(cli_inh.returncode, 0)
            self.assertIn("TLS_ARGUMENT_INVALID", cli_inh.stderr)
            self.assertFalse((gw_root / "ca").exists())
        finally:
            os.close(fd)

        # Parent install.lock hard-linked to .tls-gateway.lock must also be refused without hanging or issuing.
        parent_hl = gw_root.parent / "install.lock"
        os.link(gw_root / tls_gateway._GATEWAY_LOCK_NAME, parent_hl)
        with self.assertRaises(sm.Refusal) as par_err:
            tls_gateway.ensure_auto_ca(gw_root, "192.0.2.10")
        self.assertEqual(par_err.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertFalse((gw_root / "ca").exists())
        self.assertFalse((gw_root / "tls").exists())

    def test_dl86_direct_apis_reject_symlinked_secrets_boundary_and_allow_linked_home(self):
        elsewhere = self.tmp / "sym-sec-elsewhere"
        elsewhere.mkdir()
        dep_dir = self.tmp / "sym-sec-deploy"
        dep_dir.mkdir()
        (dep_dir / "secrets").symlink_to(elsewhere, target_is_directory=True)
        gw_bad = dep_dir / "secrets" / "mega2"
        eff = self.tmp / "sym-sec-eff.json"
        eff.write_text(json.dumps({
            "services": {
                "postgres": {"ports": [{"host_ip": "127.0.0.1", "published": 15433, "target": 5432}]},
                "redis": {"ports": [{"host_ip": "127.0.0.1", "published": 16380, "target": 6379}]},
                "rustfs": {"ports": [{"host_ip": "127.0.0.1", "published": 29000, "target": 9000}]},
                "mega2": {"network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"], "environment": {}},
            }
        }), encoding="utf-8")
        ov_bad = self.tmp / "sym-sec-ov.json"

        with self.assertRaises(schema.ConfigError) as e_ca:
            tls_gateway.ensure_auto_ca(gw_bad, "192.0.2.10")
        self.assertEqual(e_ca.exception.code, "UNSAFE_PATH")
        with self.assertRaises(schema.ConfigError) as e_ov:
            app.gateway_overlay(
                str(eff), str(ov_bad), str(gw_bad), "192.0.2.10", "", "8443", "9443", "10443",
                owner_pid=os.getpid(),
            )
        self.assertEqual(e_ov.exception.code, "UNSAFE_PATH")
        self.assertFalse((elsewhere / "mega2").exists())
        self.assertFalse(ov_bad.exists())

        real_home = self.tmp / "real-home"
        (real_home / "deploy" / "secrets").mkdir(parents=True)
        linked_home = self.tmp / "linked-home"
        linked_home.symlink_to(real_home, target_is_directory=True)
        gw_ok = linked_home / "deploy" / "secrets" / "mega2"
        tls_gateway.ensure_auto_ca(gw_ok, "192.0.2.10")
        self.assertTrue((real_home / "deploy" / "secrets" / "mega2" / "ca" / "ca.crt").is_file())

    def test_dl86_install_lock_inside_managed_state_refused_preserving_empty_ca(self):
        absent_gw = self.tmp / "absent-managed-gw"
        with self.assertRaises(sm.Refusal) as e_abs:
            tls_gateway.init_install_lock(absent_gw, install_lock=str(absent_gw / "ca" / "install.lock"))
        self.assertEqual(e_abs.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertFalse(absent_gw.exists())

        gw_managed = self.tmp / "managed-lock-gw"
        ca_dir = gw_managed / "ca"
        ca_dir.mkdir(parents=True)
        for rel_bad in (
            gw_managed / "ca" / "install.lock",
            gw_managed / "tls" / "install.lock",
            gw_managed / tls_gateway._PENDING_AUTO_CA_NAME,
            gw_managed / ".ca-custom.lock",
        ):
            with self.subTest(lock_path=str(rel_bad)):
                with self.assertRaises(sm.Refusal) as e_init:
                    tls_gateway.init_install_lock(gw_managed, install_lock=str(rel_bad))
                self.assertEqual(e_init.exception.code, "TLS_ARGUMENT_INVALID")
                with self.assertRaises(sm.Refusal) as e_ca:
                    tls_gateway.ensure_auto_ca(gw_managed, "192.0.2.10", install_lock=str(rel_bad))
                self.assertEqual(e_ca.exception.code, "TLS_ARGUMENT_INVALID")
        self.assertEqual(list(ca_dir.iterdir()), [])
        self.assertFalse((gw_managed / "tls").exists())
        self.assertFalse((gw_managed / tls_gateway._PENDING_AUTO_CA_NAME).exists())


if __name__ == "__main__":
    unittest.main()
