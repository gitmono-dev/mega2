"""DL-29: tls.mode=custom certificate preflight, atomic publish, trust checks and custom gateway overlay."""

import base64
from contextlib import contextmanager, redirect_stderr
import errno
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import options_schema as schema
from deploy_local.py import secrets_mgr as sm
from deploy_local.py import tls_gateway


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy-local.sh"


def _openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def _openssl_supports_x509_not_before():
    help_text = subprocess.run(["openssl", "x509", "-help"], capture_output=True, text=True)
    blob = (help_text.stdout or "") + (help_text.stderr or "")
    return "-not_before" in blob


@contextmanager
def _system_trust(ca_cert):
    """Point OpenSSL/LibreSSL verification at a fixture CA without relying on one env var."""
    ca_cert = Path(ca_cert)
    digest = subprocess.check_output(
        ["openssl", "x509", "-hash", "-noout", "-in", str(ca_cert)],
        text=True,
    ).strip()
    hashed = ca_cert.parent / "hashed-certs"
    hashed.mkdir(exist_ok=True)
    target = hashed / f"{digest}.0"
    if not target.exists():
        target.write_bytes(ca_cert.read_bytes())
    with unittest.mock.patch.dict(
        "os.environ",
        {"SSL_CERT_FILE": str(ca_cert), "SSL_CERT_DIR": str(hashed)},
    ):
        yield


class TlsCustomTests(unittest.TestCase):
    def _storage_compose_file(self):
        # The isolated shard contains the builder but no checkout Compose files.
        state = schema.load_state(cli_values={
            "deployment.mode": "storage-only", "deployment.platform": "linux",
            "deployment.project_name": "alpha", "deployment.deploy_dir": str(self.root / "state"),
        })
        path = self.root / "linux-storage-only-compose.yml"
        path.write_text(json.dumps(compose_gen.build_model(state)), encoding="utf-8")
        return path

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ca_key = self.root / "ca.key"
        self.ca_cert = self.root / "ca.crt"
        self._issue_ca(self.ca_key, self.ca_cert, "/CN=TestRootCA")
        self.key = self.root / "server.key"
        self.cert = self.root / "server.crt"
        self._issue_leaf(
            self.key,
            self.cert,
            "IP:127.0.0.1,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )

    def _issue_ca(self, key, cert, subj):
        cnf = self.root / f"{key.stem}.cnf"
        cnf.write_text(
            "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
            f"[dn]\nCN={subj.split('=', 1)[-1]}\n"
            "[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:1\n"
            "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
            encoding="utf-8",
        )
        _openssl(
            "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
            "-config", str(cnf), "-keyout", str(key), "-out", str(cert),
        )

    def _issue_leaf(
        self,
        key,
        cert,
        san,
        *,
        ca_key=None,
        ca_cert=None,
        days=2,
        not_before=None,
        not_after=None,
        extended_key_usage="serverAuth",
    ):
        csr = self.root / f"{key.stem}.csr"
        _openssl(
            "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=mega2-gateway",
            "-keyout", str(key), "-out", str(csr),
        )
        ext = self.root / f"{key.stem}.ext"
        ext.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            f"extendedKeyUsage={extended_key_usage}\n"
            "subjectAltName=" + san + "\n",
            encoding="utf-8",
        )
        if not_before and not_after:
            self._issue_dated_leaf(
                csr,
                cert,
                ext,
                ca_key=ca_key,
                ca_cert=ca_cert,
                sign_key=key,
                not_before=not_before,
                not_after=not_after,
            )
        else:
            args = ["x509", "-req", "-in", str(csr)]
            if ca_key and ca_cert:
                args.extend(["-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial"])
            else:
                args.extend(["-signkey", str(key)])
            args.extend(["-days", str(days), "-extfile", str(ext), "-out", str(cert)])
            _openssl(*args)
        os.chmod(key, 0o600)

    def _issue_dated_leaf(self, csr, cert, ext, *, ca_key, ca_cert, sign_key, not_before, not_after):
        if _openssl_supports_x509_not_before() and ca_key and ca_cert:
            _openssl(
                "x509", "-req", "-in", str(csr),
                "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
                "-not_before", not_before, "-not_after", not_after,
                "-extfile", str(ext), "-out", str(cert),
            )
            return
        if not (ca_key and ca_cert):
            raise AssertionError("dated certificates require a CA signer")
        ca_dir = self.root / f"ca-db-{cert.stem}"
        (ca_dir / "newcerts").mkdir(parents=True)
        (ca_dir / "index.txt").write_text("", encoding="utf-8")
        (ca_dir / "serial").write_text("01\n", encoding="utf-8")
        cnf = ca_dir / "ca.cnf"
        cnf.write_text(
            "[ ca ]\ndefault_ca = CA_default\n"
            "[ CA_default ]\n"
            f"dir = {ca_dir}\n"
            "database = $dir/index.txt\n"
            "new_certs_dir = $dir/newcerts\n"
            f"certificate = {ca_cert}\n"
            f"private_key = {ca_key}\n"
            "serial = $dir/serial\n"
            "default_md = sha256\n"
            "policy = policy_any\n"
            "email_in_dn = no\n"
            "unique_subject = no\n"
            "copy_extensions = copy\n"
            "[ policy_any ]\ncommonName = supplied\n",
            encoding="utf-8",
        )
        _openssl(
            "ca", "-batch", "-config", str(cnf), "-extfile", str(ext),
            "-in", str(csr), "-out", str(cert),
            "-startdate", not_before, "-enddate", not_after,
        )

    def test_dl29_custom_options_are_registered_and_required(self):
        for key, env in (
            ("tls.mode", "MEGA2_TLS_MODE"),
            ("tls.cert_file", "MEGA2_TLS_CERT_FILE"),
            ("tls.key_file", "MEGA2_TLS_KEY_FILE"),
            ("tls.ca_file", "MEGA2_TLS_CA_FILE"),
        ):
            self.assertIn(key, schema.OPTIONS)
            self.assertEqual(schema.OPTIONS[key]["env"], env)
        self.assertEqual(schema.OPTIONS["tls.mode"]["choices"], ["auto-ca", "custom"])
        with self.assertRaises(schema.ConfigError) as invalid_mode:
            schema.load_state(environ={"MEGA2_TLS_MODE": "customm"})
        self.assertEqual(invalid_mode.exception.code, "INVALID_VALUE")
        with self.assertRaises(schema.ConfigError) as caught:
            schema.load_state(cli_values={"tls.mode": "custom"})
        self.assertEqual(caught.exception.code, "TLS_CUSTOM_FILES_REQUIRED")
        state = schema.load_state(
            cli_values={
                "tls.mode": "custom",
                "tls.cert_file": str(self.cert),
                "tls.key_file": str(self.key),
            }
        )
        self.assertEqual(state["values"]["tls.mode"], "custom")

    def test_dl29_untrusted_self_signed_leaf_rejected_without_ca_file(self):
        self_key = self.root / "self.key"
        self_cert = self.root / "self.crt"
        self._issue_leaf(self_key, self_cert, "IP:127.0.0.1,DNS:gateway.example.test")
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(self_cert, self_key, "127.0.0.1", "gateway.example.test")
        self.assertEqual(caught.exception.code, "TLS_CHAIN_INVALID")

    def test_dl29_modulus_pairing_and_chain_are_verified(self):
        result = tls_gateway.custom_preflight(
            self.cert, self.key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
        )
        self.assertEqual(result["mode"], "custom")
        self.assertEqual(result["chain"], "provided")

        # Fullchain (leaf + intermediate) against root CA passes cleanly.
        inter_key = self.root / "inter.key"
        inter_csr = self.root / "inter.csr"
        inter_cert = self.root / "inter.crt"
        inter_cnf = self.root / "inter.ext"
        inter_cnf.write_text(
            "basicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\n",
            encoding="utf-8",
        )
        _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=InterCA",
                 "-keyout", str(inter_key), "-out", str(inter_csr))
        _openssl("x509", "-req", "-in", str(inter_csr), "-CA", str(self.ca_cert), "-CAkey", str(self.ca_key),
                 "-CAcreateserial", "-days", "10", "-extfile", str(inter_cnf), "-out", str(inter_cert))
        leaf_i_key = self.root / "leaf_i.key"
        leaf_i_cert = self.root / "leaf_i.crt"
        self._issue_leaf(leaf_i_key, leaf_i_cert, "IP:127.0.0.1", ca_key=inter_key, ca_cert=inter_cert)
        fullchain = self.root / "fullchain.crt"
        fullchain.write_text(
            leaf_i_cert.read_text(encoding="utf-8") + inter_cert.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        full_res = tls_gateway.custom_preflight(fullchain, leaf_i_key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(full_res["chain"], "provided")

        other = self.root / "other.key"
        self._issue_leaf(other, self.root / "other.crt", "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(self.cert, other, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(caught.exception.code, "TLS_CERT_KEY_MISMATCH")

        wrong_ca_key = self.root / "wrong_ca.key"
        wrong_ca = self.root / "wrong_ca.crt"
        self._issue_ca(wrong_ca_key, wrong_ca, "/CN=WrongCA")
        with _system_trust(self.ca_cert):
            with self.assertRaises(sm.Refusal) as wrong_caught:
                tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=wrong_ca)
            self.assertEqual(wrong_caught.exception.code, "TLS_CHAIN_INVALID")

            # Private key whose public component matches leaf but private components are inconsistent must fail TLS_KEY_INVALID.
            inconsistent_key = self.root / "inconsistent-rsa.key"
            pem_bytes = self.key.read_bytes()
            pem_lines = pem_bytes.splitlines()
            body_lines = [line for line in pem_lines if line.strip() and not line.startswith(b"-----")]
            der_bytes = bytearray(base64.b64decode(b"".join(body_lines)))
            der_bytes[-5] ^= 0x01
            inconsistent_key.write_bytes(
                pem_lines[0] + b"\n" + base64.encodebytes(bytes(der_bytes)) + pem_lines[-1] + b"\n"
            )
            os.chmod(inconsistent_key, 0o600)
            pub_good = subprocess.check_output(
                ["openssl", "pkey", "-in", str(self.key), "-passin", "pass:", "-pubout"]
            )
            pub_inconsistent = subprocess.check_output(
                ["openssl", "pkey", "-in", str(inconsistent_key), "-passin", "pass:", "-pubout"]
            )
            self.assertEqual(pub_good, pub_inconsistent)
            chk_proc = subprocess.run(
                ["openssl", "pkey", "-in", str(inconsistent_key), "-passin", "pass:", "-check", "-noout"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(chk_proc.returncode, 0)
            with self.assertRaises(sm.Refusal) as key_caught:
                tls_gateway.custom_preflight(
                    self.cert, inconsistent_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                )
            self.assertEqual(key_caught.exception.code, "TLS_KEY_INVALID")

            # LibreSSL-style pkey -help (no -check): fall back to per-algorithm validation.
            ec_key = self.root / "ec-leaf.key"
            ec_csr = self.root / "ec-leaf.csr"
            ec_cert = self.root / "ec-leaf.crt"
            ec_ext = self.root / "ec-leaf.ext"
            ec_ext.write_text(
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectAltName=IP:127.0.0.1,DNS:gateway.example.test\n",
                encoding="utf-8",
            )
            _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(ec_key))
            os.chmod(ec_key, 0o600)
            _openssl("req", "-new", "-key", str(ec_key), "-subj", "/CN=ec-gateway", "-out", str(ec_csr))
            _openssl(
                "x509", "-req", "-in", str(ec_csr),
                "-CA", str(self.ca_cert), "-CAkey", str(self.ca_key), "-CAcreateserial",
                "-days", "2", "-extfile", str(ec_ext), "-out", str(ec_cert),
            )
            ec_other = self.root / "ec-other.key"
            _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(ec_other))
            os.chmod(ec_other, 0o600)

            ec_bad_scalar = self.root / "ec-bad-scalar.key"
            ec_pem_lines = ec_key.read_bytes().splitlines()
            ec_body = [ln for ln in ec_pem_lines if ln.strip() and not ln.startswith(b"-----")]
            ec_der = bytearray(base64.b64decode(b"".join(ec_body)))
            ec_der[12] ^= 0x01
            ec_bad_scalar.write_bytes(
                ec_pem_lines[0] + b"\n" + base64.encodebytes(bytes(ec_der)) + ec_pem_lines[-1] + b"\n"
            )
            os.chmod(ec_bad_scalar, 0o600)

            with unittest.mock.patch.object(tls_gateway, "_openssl_pkey_help", return_value="Usage: pkey [options]\n-pubout\n"):
                rsa_fb = tls_gateway.custom_preflight(
                    self.cert, self.key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                )
                self.assertEqual(rsa_fb["chain"], "provided")
                ec_fb = tls_gateway.custom_preflight(
                    ec_cert, ec_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                )
                self.assertEqual(ec_fb["chain"], "provided")
                with self.assertRaises(sm.Refusal) as fb_bad_rsa:
                    tls_gateway.custom_preflight(
                        self.cert, inconsistent_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                    )
                self.assertEqual(fb_bad_rsa.exception.code, "TLS_KEY_INVALID")
                with self.assertRaises(sm.Refusal) as fb_mismatch_ec:
                    tls_gateway.custom_preflight(
                        ec_cert, ec_other, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                    )
                self.assertEqual(fb_mismatch_ec.exception.code, "TLS_CERT_KEY_MISMATCH")
                with unittest.mock.patch.object(tls_gateway, "_openssl_ec_help", return_value="Usage: ec [options]\n-passin\n"):
                    ec_libressl_sim = tls_gateway.custom_preflight(
                        ec_cert, ec_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                    )
                    self.assertEqual(ec_libressl_sim["chain"], "provided")
                    with self.assertRaises(sm.Refusal) as fb_bad_ec:
                        tls_gateway.custom_preflight(
                            ec_cert, ec_bad_scalar, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                        )
                    self.assertEqual(fb_bad_ec.exception.code, "TLS_KEY_INVALID")
                with unittest.mock.patch.object(tls_gateway, "_openssl_rsa_help", return_value="Usage: rsa [options]\n"):
                    with self.assertRaises(sm.Refusal) as unavail_caught:
                        tls_gateway.custom_preflight(
                            self.cert, self.key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                        )
                    self.assertEqual(unavail_caught.exception.code, "TLS_KEY_INVALID")

            # If stock /usr/bin/openssl (e.g. macOS LibreSSL) is present on host, verify real execution end-to-end.
            sys_openssl = Path("/usr/bin/openssl")
            if sys_openssl.is_file():
                ver_probe = subprocess.run([str(sys_openssl), "version"], capture_output=True, text=True)
                if ver_probe.returncode == 0:
                    libressl_env = {k: v for k, v in os.environ.items() if k != "PATH"}
                    libressl_env["PATH"] = "/usr/bin:/bin"
                    cli_path = str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py")
                    for label, crt_p, key_p, expect_rc, expect_code in (
                        ("rsa-valid", self.cert, self.key, 0, None),
                        ("ec-valid", ec_cert, ec_key, 0, None),
                        ("rsa-corrupt", self.cert, inconsistent_key, 2, "TLS_KEY_INVALID"),
                        ("ec-corrupt", ec_cert, ec_bad_scalar, 2, "TLS_KEY_INVALID"),
                    ):
                        with self.subTest(system_openssl=label):
                            proc = subprocess.run(
                                [
                                    sys.executable, "-I", "-B", cli_path,
                                    "custom-preflight",
                                    "--cert", str(crt_p),
                                    "--key", str(key_p),
                                    "--bind", "127.0.0.1",
                                    "--domain", "gateway.example.test",
                                    "--ca", str(self.ca_cert),
                                ],
                                env=libressl_env,
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                            self.assertEqual(proc.returncode, expect_rc, proc.stderr + proc.stdout)
                            if expect_rc == 0:
                                self.assertEqual(json.loads(proc.stdout)["chain"], "provided")
                            else:
                                self.assertEqual(json.loads(proc.stderr)["error"]["code"], expect_code)

    def test_dl29_public_ca_mode_verifies_system_trust_without_ca_file(self):
        with _system_trust(self.ca_cert):
            result = tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", "gateway.example.test")
            self.assertIsNone(result["ca_file"])
            self.assertEqual(result["chain"], "system")
            self.assertEqual(
                result["mounts"],
                [
                    f"{self.cert}:/etc/mega-tls/server.crt:ro",
                    f"{self.key}:/etc/mega-tls/key.pem:ro",
                ],
            )
            untrusted_key = self.root / "untrusted.key"
            untrusted_cert = self.root / "untrusted.crt"
            self._issue_leaf(untrusted_key, untrusted_cert, "IP:127.0.0.1")
            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.custom_preflight(untrusted_cert, untrusted_key, "127.0.0.1")
            self.assertEqual(caught.exception.code, "TLS_CHAIN_INVALID")

    def test_dl29_expired_and_future_certificates_are_refused(self):
        expired = self.root / "expired.crt"
        expired_key = self.root / "expired.key"
        self._issue_leaf(
            expired_key,
            expired,
            "IP:127.0.0.1",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
            not_before="20200101000000Z",
            not_after="20200102000000Z",
        )
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(expired, expired_key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(caught.exception.code, "TLS_CERT_EXPIRED")

        future = self.root / "future.crt"
        future_key = self.root / "future.key"
        self._issue_leaf(
            future_key,
            future,
            "IP:127.0.0.1",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
            not_before="20990101000000Z",
            not_after="20991231000000Z",
        )
        with self.assertRaises(sm.Refusal) as future_caught:
            tls_gateway.custom_preflight(future, future_key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(future_caught.exception.code, "TLS_CERT_NOT_YET_VALID")

    def test_dl29_san_must_cover_bound_ip_and_supports_wildcard_dns(self):
        with self.assertRaises(sm.Refusal) as ip_missing:
            tls_gateway.custom_preflight(self.cert, self.key, "10.0.0.9", ca_file=self.ca_cert)
        self.assertEqual(ip_missing.exception.code, "TLS_SAN_MISSING")
        with self.assertRaises(sm.Refusal) as dns_missing:
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", "other.example.test", ca_file=self.ca_cert)
        self.assertEqual(dns_missing.exception.code, "TLS_SAN_MISSING")

        wild_key = self.root / "wild.key"
        wild_cert = self.root / "wild.crt"
        self._issue_leaf(
            wild_key,
            wild_cert,
            "IP:127.0.0.1,DNS:*.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        ok = tls_gateway.custom_preflight(wild_cert, wild_key, "127.0.0.1", "gw.example.test", ca_file=self.ca_cert)
        self.assertEqual(ok["mode"], "custom")
        with self.assertRaises(sm.Refusal) as multi_label:
            tls_gateway.custom_preflight(
                wild_cert, wild_key, "127.0.0.1", "a.b.example.test", ca_file=self.ca_cert
            )
        self.assertEqual(multi_label.exception.code, "TLS_SAN_MISSING")

    def test_dl29_spoofed_dns_san_with_embedded_ip_text_is_refused(self):
        spoof_key = self.root / "spoof.key"
        spoof_csr = self.root / "spoof.csr"
        spoof_ext = self.root / "spoof.ext"
        spoof_cert = self.root / "spoof.crt"
        spoof_ext.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectAltName=@a\n"
            "[a]\n"
            "DNS.1=x.test, IP Address:192.168.1.10\n",
            encoding="utf-8",
        )
        _openssl(
            "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-keyout", str(spoof_key), "-out", str(spoof_csr), "-subj", "/CN=s",
        )
        _openssl(
            "x509", "-req", "-in", str(spoof_csr),
            "-CA", str(self.ca_cert), "-CAkey", str(self.ca_key), "-CAcreateserial",
            "-out", str(spoof_cert), "-extfile", str(spoof_ext), "-days", "5",
        )
        os.chmod(spoof_key, 0o600)

        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(spoof_cert, spoof_key, "192.168.1.10", ca_file=self.ca_cert)
        self.assertEqual(caught.exception.code, "TLS_SAN_MISSING")

        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", str(script_path),
                "custom-preflight",
                "--cert", str(spoof_cert),
                "--key", str(spoof_key),
                "--ca", str(self.ca_cert),
                "--bind", "192.168.1.10",
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_SAN_MISSING")

        v6_key = self.root / "v6.key"
        v6_cert = self.root / "v6.crt"
        self._issue_leaf(v6_key, v6_cert, "IP:::1,DNS:v6.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        v6_ok = tls_gateway.custom_preflight(v6_cert, v6_key, "::1", "v6.example.test", ca_file=self.ca_cert)
        self.assertIn(["IP Address", "::1"], [list(item) for item in v6_ok["sans"]])

    def test_dl29_private_key_permissions_are_enforced(self):
        os.chmod(self.key, 0o644)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(caught.exception.code, "TLS_KEY_PERMISSIONS")
        os.chmod(self.key, 0o700)
        with self.assertRaises(sm.Refusal) as exec_caught:
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(exec_caught.exception.code, "TLS_KEY_PERMISSIONS")
        os.chmod(self.key, 0o1600)
        if stat.S_IMODE(self.key.stat().st_mode) == 0o1600:
            with self.assertRaises(sm.Refusal) as sticky_caught:
                tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
            self.assertEqual(sticky_caught.exception.code, "TLS_KEY_PERMISSIONS")
        os.chmod(self.key, 0o600)
        key_stat = self.key.stat()
        real_stat = os.stat
        for bad_mode in (0o1600, 0o000):
            def fake_fstat(fd, *, _bad_mode=bad_mode, _real=real_stat, _key_stat=key_stat):
                st = _real(fd)
                if st.st_ino == _key_stat.st_ino and st.st_dev == _key_stat.st_dev:
                    vals = list(st)
                    vals[stat.ST_MODE] = stat.S_IFREG | _bad_mode
                    return os.stat_result(vals)
                return st
            with unittest.mock.patch("os.fstat", side_effect=fake_fstat):
                with self.assertRaises(sm.Refusal) as mocked_caught:
                    tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
                self.assertEqual(mocked_caught.exception.code, "TLS_KEY_PERMISSIONS")
        os.chmod(self.key, 0o400)
        self.assertEqual(
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)["mode"],
            "custom",
        )
        os.chmod(self.key, 0o600)
        self.assertEqual(
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)["mode"],
            "custom",
        )

    def test_dl29_custom_gateway_overlay_mounts_ro_at_mega_tls_and_skips_ca(self):
        state = schema.load_state(
            cli_values={
                "deployment.mode": "megaui",
                "deployment.platform": "linux",
                "deployment.project_name": "p1",
                "deployment.deploy_dir": str(self.root / "deploy"),
            }
        )
        model = compose_gen.build_model(state)
        # Seed minimal effective config shape expected by gateway overlay builders.
        model["services"]["mega2"].setdefault("environment", {}).update(
            {
                "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://127.0.0.1:7001",
                "MEGA_RUSTFS__S3_PORT": "9000",
            }
        )
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"]["megaui-next"]["network_mode"] = "host"
        model["services"]["megaui-next"].setdefault("environment", {})["PORT"] = "7001"
        model["services"]["megaui-collab"]["network_mode"] = "host"
        model["services"]["megaui-collab"].setdefault("environment", {})["MEGA_COLLAB_PORT"] = "7002"
        model["services"]["rustfs"]["ports"] = [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}]

        gw_key = self.root / "gw.key"
        gw_cert = self.root / "gw.crt"
        self._issue_leaf(
            gw_key,
            gw_cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )

        effective_path = self.root / "effective.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway"
        gateway_json = self.root / "gateway.json"

        with _system_trust(self.ca_cert):
            payload = tls_gateway.custom_gateway_overlay(
                effective_path,
                gateway_json,
                gateway_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=gw_cert,
                key_file=gw_key,
            )

        self.assertEqual(payload["chain"], "system")
        self.assertFalse((gateway_dir / "ca").exists())
        pub_cert = Path(payload["published"]["cert_file"])
        pub_key = Path(payload["published"]["key_file"])
        self.assertEqual(pub_cert.read_bytes(), gw_cert.read_bytes())
        self.assertEqual(pub_key.read_bytes(), gw_key.read_bytes())
        self.assertEqual(stat.S_IMODE(pub_key.stat().st_mode), 0o600)

        overlay = json.loads(gateway_json.read_text(encoding="utf-8"))
        volumes = overlay["services"]["nginx"]["volumes"]
        cert_mount = next(v for v in volumes if v["target"] == "/etc/mega-tls/server.crt")
        key_mount = next(v for v in volumes if v["target"] == "/etc/mega-tls/key.pem")
        self.assertEqual(cert_mount["source"], str(pub_cert))
        self.assertIs(cert_mount["read_only"], True)
        self.assertEqual(key_mount["source"], str(pub_key))
        self.assertIs(key_mount["read_only"], True)
        self.assertFalse(any(v["target"].startswith("/etc/mega2/tls") for v in volumes))

    def test_dl29_atomic_publish_failure_preserves_prior_pair(self):
        gateway_dir = self.root / "gateway-atomic"
        res_a = tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        pub_a = tls_gateway.publish_custom_material(gateway_dir, res_a)
        cert_a_bytes = Path(pub_a["cert_file"]).read_bytes()
        key_a_bytes = Path(pub_a["key_file"]).read_bytes()

        key_b = self.root / "b.key"
        cert_b = self.root / "b.crt"
        self._issue_leaf(key_b, cert_b, "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert)
        res_b = tls_gateway.custom_preflight(cert_b, key_b, "127.0.0.1", ca_file=self.ca_cert)
        Path(res_b["staged_key_file"]).unlink()

        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.publish_custom_material(gateway_dir, res_b)
        self.assertEqual(caught.exception.code, "TLS_FILE_UNREADABLE")
        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), cert_a_bytes)
        self.assertEqual((gateway_dir / "tls" / "key.pem").read_bytes(), key_a_bytes)

    def test_dl29_wizard_rejects_invalid_mode_and_selects_health_check_flags(self):
        base_env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        base_env.update({
            "TMPDIR": str(self.root),
            "HOME": str(self.root),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        })

        # 1. Invalid TLS mode in wizard apply_stack must abort before touching GATEWAY_DIR or install.lock.
        bad_gw = self.root / "bad-gateway"
        bad_proc = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; ENGINE_SNAPSHOT="{\"DaemonID\":\"test-daemon\",\"ServerAPIVersion\":\"1.47\",\"endpoint\":\"unix:///var/run/docker.sock\",\"mode\":\"rootful\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\"version\":\"2.24.4\",\"override\":true,\"pull_policy\":\"never\",\"up\":{\"pull\":true},\"run\":{\"pull\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\"warnings\":[],\"compose\":{\"up\":{\"pull\":true},\"run\":{\"pull\":true}},\"digests\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack',
                "bash", str(DEPLOY), str(bad_gw), str(self.root / "tmp-bad"),
            ],
            env=dict(base_env, MEGA2_TLS_MODE="customm"),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertFalse(bad_gw.exists())
        self.assertIn("Invalid TLS configuration", bad_proc.stderr)
        self.assertIn("INVALID_VALUE", bad_proc.stderr)
        self.assertIn("tls.mode", bad_proc.stderr)

        # 2. start_gateway health-check curl flags across custom (system), custom (ca_file), and auto-ca.
        for label, tls_mode, ca_arg, expected_cacert in (
            ("custom-system", "custom", "", ""),
            ("custom-ca", "custom", str(self.ca_cert), str(self.root / "gw-health-custom-ca" / "tls" / "ca.crt")),
            ("auto-ca", "auto-ca", "", str(self.root / "gw-health-auto-ca" / "ca" / "ca.crt")),
        ):
            with self.subTest(label=label):
                gw = self.root / f"gw-health-{label}"
                (gw / "tls").mkdir(parents=True, exist_ok=True)
                (gw / "ca").mkdir(parents=True, exist_ok=True)
                (gw / "tls" / "server.crt").write_bytes(self.cert.read_bytes())
                (gw / "tls" / "ca.crt").write_bytes(self.ca_cert.read_bytes())
                (gw / "ca" / "ca.crt").write_bytes(self.ca_cert.read_bytes())
                curl_log = self.root / f"curl-{label}.log"
                script = (
                    'source "$1"; '
                    'MODE=storage ACCESS=external PLATFORM=linux DOMAIN="" BIND_IP=127.0.0.1 '
                    'DEPLOY_PULL_POLICY=always '
                    'GW_WEB="" GW_GIT=9443 GW_S3=10443 SSH_ENABLED=false GW_SSH="" '
                    'GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
                    'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; '
                    'DL29_TLS_MODE="$4"; DL29_TLS_CA_FILE="$5"; CURL_LOG="$6"; '
                    'tui_run() { "$@"; }; '
                    'docker_compose() { return 0; }; '
                    'curl() { printf "%s\\n" "$*" >>"$CURL_LOG"; return 0; }; '
                    'start_gateway'
                )
                proc = subprocess.run(
                    [
                        "bash", "-c", script, "bash", str(DEPLOY),
                        str(gw), str(self.root / f"tmp-{label}"),
                        tls_mode, ca_arg, str(curl_log),
                    ],
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                recorded = curl_log.read_text(encoding="utf-8")
                if expected_cacert:
                    self.assertIn(f"--cacert {expected_cacert}", recorded)
                else:
                    self.assertNotIn("--cacert", recorded)

        # 3. Bundled dl29_tls_preflight wiring via SSL_CERT_FILE (system trust) and error handling.
        script = 'source "$1"; dl29_tls_preflight "$2" 127.0.0.1 gateway.example.test'
        with _system_trust(self.ca_cert):
            hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
            ok = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(self.root / "gateway-cli")],
                env=dict(
                    base_env,
                    MEGA2_TLS_MODE="custom",
                    MEGA2_TLS_CERT_FILE=str(self.cert),
                    MEGA2_TLS_KEY_FILE=str(self.key),
                    SSL_CERT_FILE=str(self.ca_cert),
                    SSL_CERT_DIR=hashed_dir,
                ),
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        payload = json.loads(ok.stdout)
        self.assertEqual(payload["mode"], "custom")
        self.assertEqual(payload["chain"], "system")
        self.assertTrue(payload["staged_key_file"].endswith("key.pem"))
        self.assertNotIn("published", payload)
        self.assertFalse((self.root / "gateway-cli" / "tls").exists())
        self.assertFalse((self.root / "gateway-cli" / "tls-releases").exists())

        self._issue_leaf(self.root / "other.key", self.root / "other.crt", "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert)
        bad = subprocess.run(
            ["bash", "-c", script, "bash", str(DEPLOY), str(self.root / "gateway2")],
            env=dict(
                base_env,
                MEGA2_TLS_MODE="custom",
                MEGA2_TLS_CERT_FILE=str(self.cert),
                MEGA2_TLS_KEY_FILE=str(self.root / "other.key"),
                MEGA2_TLS_CA_FILE=str(self.ca_cert),
            ),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stderr)["error"]["code"], "TLS_CERT_KEY_MISMATCH")

    def _effective_overlay_model(self):
        state = schema.load_state(
            cli_values={
                "deployment.mode": "megaui",
                "deployment.platform": "linux",
                "deployment.project_name": "p1",
                "deployment.deploy_dir": str(self.root / "deploy-overlay"),
            }
        )
        model = compose_gen.build_model(state)
        model["services"]["mega2"].setdefault("environment", {}).update(
            {
                "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://127.0.0.1:7001",
                "MEGA_RUSTFS__S3_PORT": "9000",
            }
        )
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"]["megaui-next"]["network_mode"] = "host"
        model["services"]["megaui-next"].setdefault("environment", {})["PORT"] = "7001"
        model["services"]["megaui-collab"]["network_mode"] = "host"
        model["services"]["megaui-collab"].setdefault("environment", {})["MEGA_COLLAB_PORT"] = "7002"
        model["services"]["rustfs"]["ports"] = [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}]
        return model

    def _effective_storage_model(self):
        state = schema.load_state(
            cli_values={
                "deployment.mode": "storage-only",
                "deployment.platform": "linux",
                "deployment.project_name": "p1",
                "deployment.deploy_dir": str(self.root / "deploy-storage"),
            }
        )
        model = compose_gen.build_model(state)
        for service, spec in model["services"].items():
            spec.setdefault("image", f"fixture/{service}:1")
        model["services"]["mega2"].setdefault("environment", {}).update(
            {
                "MEGA_RUSTFS__S3_PORT": "9000",
            }
        )
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"].setdefault("rustfs", {}).setdefault("ports", [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}])
        return model

    def _storage_upgrade_config(self):
        model = self._effective_storage_model()
        services = model["services"]
        image = services["mega2"]["image"]
        services["mega2-data-migrate"] = {"image": image, "network_mode": "none"}
        services["mega2-snowflake-cutover"] = {
            "image": image, "profiles": ["upgrade"], "network_mode": "host",
            "command": ["service", "migrate", "--confirm-snowflake-cutover"],
        }
        self._issue_leaf(self.key, self.cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        effective = self.root / "storage-upgrade.json"
        effective.write_text(json.dumps(model), encoding="utf-8")
        return effective

    def test_dl29_publish_uses_preflight_staged_bytes_after_host_overwrite(self):
        gateway_dir = self.root / "gateway-toctou"
        result = tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        original_cert = self.cert.read_bytes()
        original_key = self.key.read_bytes()
        self._issue_leaf(
            self.key,
            self.cert,
            "IP:192.0.2.10",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        published = tls_gateway.publish_custom_material(gateway_dir, result)
        self.assertEqual(Path(published["cert_file"]).read_bytes(), original_cert)
        self.assertEqual(Path(published["key_file"]).read_bytes(), original_key)
        self.assertNotEqual(self.cert.read_bytes(), original_cert)
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(caught.exception.code, "TLS_SAN_MISSING")

        gone_dir = self.root / "gateway-toctou-gone"
        gone = tls_gateway.custom_preflight(
            self.root / "server.crt",
            self.root / "server.key",
            "192.0.2.10",
            ca_file=self.ca_cert,
        )
        staged_cert = Path(gone["staged_cert_file"]).read_bytes()
        self.cert.unlink()
        self.key.unlink()
        published_gone = tls_gateway.publish_custom_material(gone_dir, gone)
        self.assertEqual(Path(published_gone["cert_file"]).read_bytes(), staged_cert)

    def test_dl29_late_overlay_write_failure_preserves_previous_tls_release(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-late.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-late"
        gateway_json = self.root / "gateway-late.json"
        gw_key = self.root / "late-a.key"
        gw_cert = self.root / "late-a.crt"
        self._issue_leaf(
            gw_key,
            gw_cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        with _system_trust(self.ca_cert):
            first = tls_gateway.custom_gateway_overlay(
                effective_path,
                gateway_json,
                gateway_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=gw_cert,
                key_file=gw_key,
            )
            previous_overlay = gateway_json.read_bytes()
            previous_tls_cert = (gateway_dir / "tls" / "server.crt").read_bytes()
            previous_tls_key = (gateway_dir / "tls" / "key.pem").read_bytes()
            previous_release = Path(first["published"]["cert_file"]).read_bytes()

            key_b = self.root / "late-b.key"
            cert_b = self.root / "late-b.crt"
            self._issue_leaf(
                key_b,
                cert_b,
                "IP:192.0.2.10,DNS:gateway.example.test",
                ca_key=self.ca_key,
                ca_cert=self.ca_cert,
            )
            dest_dir = self.root / "gateway-late-dest"
            dest_dir.mkdir()
            with self.assertRaises(IsADirectoryError):
                tls_gateway.custom_gateway_overlay(
                    effective_path,
                    dest_dir,
                    gateway_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=cert_b,
                    key_file=key_b,
                )

        self.assertEqual(gateway_json.read_bytes(), previous_overlay)
        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), previous_tls_cert)
        self.assertEqual((gateway_dir / "tls" / "key.pem").read_bytes(), previous_tls_key)
        self.assertEqual(Path(first["published"]["cert_file"]).read_bytes(), previous_release)
        self.assertEqual(previous_tls_cert, gw_cert.read_bytes())

    def test_dl29_resolve_tls_honors_config_file_and_skips_unrelated_port_conflicts(self):
        deploy_dir = self.root / "tls-deploy"
        deploy_dir.mkdir()
        (deploy_dir / "deploy-state.json").write_text(
            json.dumps({"schema_version": 1, "values": {"ports.web": 7002}}),
            encoding="utf-8",
        )
        config_path = self.root / "tls-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "tls.mode": "custom",
                    "tls.cert_file": str(self.cert),
                    "tls.key_file": str(self.key),
                    "tls.ca_file": str(self.ca_cert),
                }
            ),
            encoding="utf-8",
        )
        resolved = tls_gateway.resolve_tls_from_state(
            environ={
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
                "MEGA2_CONFIG": str(config_path),
                "HOME": str(self.root),
            }
        )
        self.assertEqual(resolved["mode"], "custom")
        self.assertEqual(resolved["cert_file"], str(self.cert))

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update(
            {
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
                "DL_CONFIG_FILE": str(config_path),
                "NO_COLOR": "1",
            }
        )
        proc = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; dl29_resolve_tls; printf "%s\\n" "$DL29_TLS_MODE"',
                "bash",
                str(DEPLOY),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "custom")

        local_tmp = self.root / "tmp-local-ports"
        local_tmp.mkdir()
        local = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; ACCESS=local; MODE=storage; '
                'PORT_WEB=7001; PORT_COLLAB=7002; ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack',
                "bash",
                str(DEPLOY),
                str(self.root / "local-gw"),
                str(local_tmp),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        combined = (local.stdout or "") + (local.stderr or "")
        self.assertNotIn("Invalid TLS configuration", combined)
        self.assertNotIn("TLS 配置无效", combined)

        # In local mode, unreadable/non-existent custom paths pass dl29_resolve_tls (external preflight enforces file readability),
        # whereas missing settings (TLS_CUSTOM_FILES_REQUIRED) fail closed even in local mode.
        local_custom_env = dict(
            env,
            MEGA2_TLS_MODE="custom",
            MEGA2_TLS_CERT_FILE=str(self.root / "missing-local.crt"),
            MEGA2_TLS_KEY_FILE=str(self.root / "missing-local.key"),
        )
        local_custom = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; ACCESS=local; MODE=storage; '
                'PORT_WEB=7001; PORT_COLLAB=7002; ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack',
                "bash",
                str(DEPLOY),
                str(self.root / "local-custom-gw"),
                str(self.root / "tmp-local-custom"),
            ],
            env=local_custom_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        local_custom_out = (local_custom.stdout or "") + (local_custom.stderr or "")
        self.assertNotIn("Invalid TLS configuration", local_custom_out)
        self.assertNotIn("TLS 配置无效", local_custom_out)

        local_missing_env = {k: v for k, v in env.items() if k != "DL_CONFIG_FILE"}
        local_missing_env["MEGA2_TLS_MODE"] = "custom"
        local_missing = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; ACCESS=local; MODE=storage; '
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; dl_ensure_modules; dl_post_deploy_test() { [[ "$1" == --state-dir ]]; }; apply_stack',
                "bash",
                str(DEPLOY),
                str(self.root / "local-missing-gw"),
                str(self.root / "tmp-local-missing"),
            ],
            env=local_missing_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(local_missing.returncode, 0)
        self.assertIn("TLS_CUSTOM_FILES_REQUIRED", local_missing.stderr)
        self.assertIn("Invalid TLS configuration", local_missing.stderr)

    def test_dl29_apply_stack_custom_mode_mounts_tls_and_aborts_on_bad_pair(self):
        gw_dir = self.root / "apply-custom-gw"
        gw_dir.mkdir(mode=0o700)
        tmp_dir = self.root / "apply-custom-tmp"
        tmp_dir.mkdir(mode=0o700)
        model = self._effective_storage_model()
        effective_path = tmp_dir / "effective-fixture.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gw_key = self.root / "apply.key"
        gw_cert = self.root / "apply.crt"
        self._issue_leaf(
            gw_key,
            gw_cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.root / "apply-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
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
run_py() {{
  printf '%s\\n' "$*" >>"$TMP_DIR/run_py.log"
  if [[ "${{1:-}}" == gateway ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -I -B "{ROOT / 'scripts' / 'deploy_local' / 'py' / '_bootstrap.py'}" "$@"
    return $?
  fi
  return 0
}}
docker() {{ if [[ "$*" == *"ps -aq"* ]]; then return 0; fi; return 0; }}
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
cp "$TMP_DIR/gateway.json" "{gw_dir}/overlay.json"
"""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update(
            {
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(gw_cert),
                "MEGA2_TLS_KEY_FILE": str(gw_key),
                "MEGA2_TLS_CA_FILE": str(self.ca_cert),
                "SSL_CERT_FILE": str(self.ca_cert),
                "SSL_CERT_DIR": hashed_dir,
            }
        )
        with _system_trust(self.ca_cert):
            proc = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertFalse((gw_dir / "ca").exists())
            run_py_calls = (tmp_dir / "run_py.log").read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(line.startswith("audit-bindings ") for line in run_py_calls), run_py_calls)
            self.assertFalse(any(line.startswith("gateway ") for line in run_py_calls), run_py_calls)
            tui_log_text = (tmp_dir / "tui.log").read_text(encoding="utf-8")
            self.assertIn("tls_leaf_sha256=", tui_log_text)
            self.assertIn("validity=", tui_log_text)
            for forbidden in ("staged_key_file", "apply.key", '"sans"', "tls-releases", "release_dir", "dl29-validated"):
                self.assertNotIn(forbidden, tui_log_text)
            overlay = json.loads((gw_dir / "overlay.json").read_text(encoding="utf-8"))
            self.assertEqual(
                overlay["services"]["mega2"]["environment"]["MEGA_HTTP__PUBLIC_BASE_URL"],
                "https://gateway.example.test:9443",
            )
            volumes = overlay["services"]["nginx"]["volumes"]
            conf_mount = next(v for v in volumes if v["target"] == "/etc/nginx/conf.d/default.conf")
            nginx_conf = Path(conf_mount["source"]).read_text(encoding="utf-8")
            self.assertIn("server_name gateway.example.test;", nginx_conf)
            self.assertIn("map $upstream_addr $mega_upstream_seen", nginx_conf)
            self.assertIn("proxy_hide_header X-Mega-Upstream;", nginx_conf)
            self.assertIn("add_header X-Mega-Upstream $mega_probe_result always;", nginx_conf)
            cert_mount = next(v for v in volumes if v["target"] == "/etc/mega-tls/server.crt")
            key_mount = next(v for v in volumes if v["target"] == "/etc/mega-tls/key.pem")
            self.assertIs(cert_mount["read_only"], True)
            self.assertIs(key_mount["read_only"], True)
            self.assertTrue(
                "/tls-releases/" in cert_mount["source"] or cert_mount["source"].endswith("/tls/server.crt")
            )
            self.assertTrue((gw_dir / "tls" / "server.crt").is_file())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), gw_cert.read_bytes())

            expired_key = self.root / "apply-expired.key"
            expired_cert = self.root / "apply-expired.crt"
            self._issue_leaf(
                expired_key,
                expired_cert,
                "IP:192.0.2.10,DNS:gateway.example.test",
                ca_key=self.ca_key,
                ca_cert=self.ca_cert,
                not_before="20200101000000Z",
                not_after="20200102000000Z",
            )
            bad_env = dict(env, MEGA2_TLS_CERT_FILE=str(expired_cert), MEGA2_TLS_KEY_FILE=str(expired_key))
            bad = subprocess.run(
                ["bash", "-c", script],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("TLS_CERT_EXPIRED", bad.stderr + (tmp_dir / "tui.log").read_text(encoding="utf-8"))
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), gw_cert.read_bytes())

            # Control check: auto-ca mode using the exact same run_py wrapper invokes `gateway` and creates ca/ca.crt.
            auto_gw_dir = self.root / "apply-autoca-gw"
            auto_gw_dir.mkdir(mode=0o700)
            auto_tmp_dir = self.root / "apply-autoca-tmp"
            auto_tmp_dir.mkdir(mode=0o700)
            (auto_tmp_dir / "effective-fixture.json").write_bytes(effective_path.read_bytes())
            auto_state_dir = self.root / "apply-autoca-state"
            auto_script = str(auto_gw_dir).join(script.split(str(gw_dir)))
            auto_script = str(auto_tmp_dir).join(auto_script.split(str(tmp_dir)))
            auto_script = str(auto_state_dir).join(auto_script.split(str(self.root / "apply-state")))
            auto_env = {
                k: v
                for k, v in env.items()
                if k not in ("MEGA2_TLS_MODE", "MEGA2_TLS_CERT_FILE", "MEGA2_TLS_KEY_FILE", "MEGA2_TLS_CA_FILE")
            }
            auto_env["MEGA2_TLS_MODE"] = "auto-ca"
            auto_proc = subprocess.run(
                ["bash", "-c", auto_script],
                env=auto_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(auto_proc.returncode, 0, auto_proc.stderr + auto_proc.stdout)
            auto_calls = (auto_tmp_dir / "run_py.log").read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(line.startswith("gateway ") for line in auto_calls), auto_calls)
            self.assertTrue((auto_gw_dir / "ca" / "ca.crt").is_file())

    def _release_dirs(self, gateway_dir):
        releases = Path(gateway_dir) / "tls-releases"
        if not releases.is_dir():
            return []
        return sorted(
            path.name
            for path in releases.iterdir()
            if path.is_dir() and not path.name.startswith("prev-")
        )

    def test_dl29_wizard_preflight_keeps_active_tls_until_custom_gateway(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-interrupt.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-interrupt"
        gateway_json = self.root / "gateway-interrupt.json"
        key_a = self.root / "interrupt-a.key"
        cert_a = self.root / "interrupt-a.crt"
        self._issue_leaf(
            key_a,
            cert_a,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path,
                gateway_json,
                gateway_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=cert_a,
                key_file=key_a,
            )
            cert_a_bytes = (gateway_dir / "tls" / "server.crt").read_bytes()
            releases_before = self._release_dirs(gateway_dir)
            self.assertEqual(cert_a_bytes, cert_a.read_bytes())
            self.assertEqual(len(releases_before), 1)

            key_b = self.root / "interrupt-b.key"
            cert_b = self.root / "interrupt-b.crt"
            self._issue_leaf(
                key_b,
                cert_b,
                "IP:192.0.2.10,DNS:gateway.example.test",
                ca_key=self.ca_key,
                ca_cert=self.ca_cert,
            )
            tmp_dir = self.root / "interrupt-tmp"
            tmp_dir.mkdir()
            script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gateway_dir}"
dl29_tls_preflight "$GATEWAY_DIR" "192.0.2.10" "gateway.example.test"
"""
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "MEGA2_TLS_MODE", "MEGA2_TLS_CERT_FILE", "MEGA2_TLS_KEY_FILE", "MEGA2_TLS_CA_FILE",
                )
            }
            env.update({
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
                "SSL_CERT_FILE": str(self.ca_cert),
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(cert_b),
                "MEGA2_TLS_KEY_FILE": str(key_b),
            })
            preflight = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(preflight.returncode, 0, preflight.stderr + preflight.stdout)
            preflight_doc = json.loads(preflight.stdout.strip().splitlines()[-1])
            self.assertEqual(preflight_doc["mode"], "custom")
            self.assertEqual(preflight_doc["cert_file"], str(cert_b))
            self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), cert_a_bytes)
            self.assertEqual(self._release_dirs(gateway_dir), releases_before)

            missing_env = dict(env, MEGA2_TLS_CERT_FILE=str(self.root / "nonexistent.crt"))
            missing = subprocess.run(
                ["bash", "-c", script],
                env=missing_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("TLS_FILE_UNREADABLE", missing.stderr)

            tls_gateway.custom_gateway_overlay(
                effective_path,
                gateway_json,
                gateway_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=cert_b,
                key_file=key_b,
            )

        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
        releases_after = self._release_dirs(gateway_dir)
        created = [name for name in releases_after if name not in releases_before]
        self.assertEqual(len(created), 1)
        self.assertLessEqual(len(releases_after), 2)

    def test_dl29_overlay_fsync_failure_preserves_existing_destination(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-fsync.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-fsync"
        gateway_json = self.root / "gateway-fsync.json"
        key_a = self.root / "fsync-a.key"
        cert_a = self.root / "fsync-a.crt"
        self._issue_leaf(
            key_a,
            cert_a,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        original_fsync = tls_gateway._fsync_path
        with _system_trust(self.ca_cert):
            try:
                first = tls_gateway.custom_gateway_overlay(
                    effective_path,
                    gateway_json,
                    gateway_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=cert_a,
                    key_file=key_a,
                )
                previous_overlay = gateway_json.read_bytes()
                previous_tls_cert = (gateway_dir / "tls" / "server.crt").read_bytes()
                previous_tls_key = (gateway_dir / "tls" / "key.pem").read_bytes()
                overlay = json.loads(previous_overlay.decode("utf-8"))
                referenced = next(
                    volume["source"]
                    for volume in overlay["services"]["nginx"]["volumes"]
                    if volume["target"] == "/etc/mega-tls/server.crt"
                )
                referenced_bytes = Path(referenced).read_bytes()

                key_b = self.root / "fsync-b.key"
                cert_b = self.root / "fsync-b.crt"
                self._issue_leaf(
                    key_b,
                    cert_b,
                    "IP:192.0.2.10,DNS:gateway.example.test",
                    ca_key=self.ca_key,
                    ca_cert=self.ca_cert,
                )

                def boom(path):
                    if Path(path) == gateway_json:
                        raise OSError("injected overlay fsync failure")
                    return original_fsync(path)

                tls_gateway._fsync_path = boom
                with self.assertRaises(OSError):
                    tls_gateway.custom_gateway_overlay(
                        effective_path,
                        gateway_json,
                        gateway_dir,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=cert_b,
                        key_file=key_b,
                    )
            finally:
                tls_gateway._fsync_path = original_fsync

        self.assertEqual(gateway_json.read_bytes(), previous_overlay)
        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), previous_tls_cert)
        self.assertEqual((gateway_dir / "tls" / "key.pem").read_bytes(), previous_tls_key)
        self.assertTrue(Path(referenced).is_file())
        self.assertEqual(Path(referenced).read_bytes(), referenced_bytes)
        self.assertEqual(Path(first["published"]["cert_file"]).read_bytes(), previous_tls_cert)

    def test_dl29_apply_stack_custom_ca_without_ssl_cert_file(self):
        gw_dir = self.root / "apply-ca-gw"
        gw_dir.mkdir(mode=0o700)
        tmp_dir = self.root / "apply-ca-tmp"
        tmp_dir.mkdir(mode=0o700)
        model = self._effective_storage_model()
        effective_path = tmp_dir / "effective-fixture.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gw_key = self.root / "apply-ca.key"
        gw_cert = self.root / "apply-ca.crt"
        self._issue_leaf(
            gw_key,
            gw_cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.root / "apply-ca-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
die() {{ echo "$1" >&2; exit 2; }}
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
run_py() {{
  printf '%s\\n' "$*" >>"$TMP_DIR/run_py.log"
  if [[ "${{1:-}}" == gateway ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -I -B "{ROOT / 'scripts' / 'deploy_local' / 'py' / '_bootstrap.py'}" "$@"
    return $?
  fi
  printf '%s\\n' "$*"
}}
docker() {{ if [[ "$*" == *"ps -aq"* ]]; then return 0; fi; return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{effective_path}"
    return 0
  fi
  return 0
}}
curl() {{
  if [[ "$*" == *"--cacert"* ]]; then
    printf 'cacert:%s\\n' "$*" >>"$TMP_DIR/curl.log"
  fi
  if [[ "$*" == *"/api/openapi.json"* ]]; then
    printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'
    return 0
  fi
  return 0
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
print_install_summary 0 0 "" 1
"""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in (
                "SCRIPT_RUNTIME_DIR",
                "TMP_DIR",
                "DL_OWNED_RUNTIME_DIR",
                "DL_OWNED_TMP_DIR",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
            )
        }
        env.update(
            {
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(gw_cert),
                "MEGA2_TLS_KEY_FILE": str(gw_key),
                "MEGA2_TLS_CA_FILE": str(self.ca_cert),
            }
        )
        self.assertNotIn("SSL_CERT_FILE", env)
        proc = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertFalse((gw_dir / "ca").exists())
        ca_run_py_calls = (tmp_dir / "run_py.log").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(line.startswith("audit-bindings ") for line in ca_run_py_calls), ca_run_py_calls)
        self.assertFalse(any(line.startswith("gateway ") for line in ca_run_py_calls), ca_run_py_calls)
        self.assertTrue((gw_dir / "tls" / "ca.crt").is_file())
        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), gw_cert.read_bytes())
        combined = (proc.stdout or "") + (proc.stderr or "")
        self.assertIn("tls/ca.crt", combined)
        self.assertIn("tls/server.crt", combined)
        self.assertNotIn("ca/ca.crt", combined)
        self.assertIn("Leaf SHA-256", combined)
        self.assertIn("CA SHA-256", combined)
        leaf_fp = subprocess.check_output(
            ["openssl", "x509", "-in", str(gw_dir / "tls" / "server.crt"), "-noout", "-sha256", "-fingerprint"],
            text=True,
        ).strip().split("=", 1)[1]
        ca_fp = subprocess.check_output(
            ["openssl", "x509", "-in", str(gw_dir / "tls" / "ca.crt"), "-noout", "-sha256", "-fingerprint"],
            text=True,
        ).strip().split("=", 1)[1]
        self.assertNotEqual(leaf_fp, ca_fp)
        self.assertIn(leaf_fp[:48], combined)
        self.assertIn(ca_fp[:48], combined)
        curl_log = (tmp_dir / "curl.log").read_text(encoding="utf-8")
        self.assertIn("--cacert", curl_log)
        self.assertIn(str(gw_dir / "tls" / "ca.crt"), curl_log)


    def test_dl29_failed_retries_keep_release_mounted_by_restored_overlay(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-retry.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-retry"
        gateway_json = self.root / "gateway-retry.json"
        key_a = self.root / "retry-a.key"
        cert_a = self.root / "retry-a.crt"
        self._issue_leaf(
            key_a,
            cert_a,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        with _system_trust(self.ca_cert):
            first = tls_gateway.custom_gateway_overlay(
                effective_path,
                gateway_json,
                gateway_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=cert_a,
                key_file=key_a,
            )
            overlay_a = gateway_json.read_bytes()
            tls_a = (gateway_dir / "tls" / "server.crt").read_bytes()
            release_a = Path(first["published"]["cert_file"])
            release_a_bytes = release_a.read_bytes()
            referenced_a = next(
                volume["source"]
                for volume in json.loads(overlay_a.decode("utf-8"))["services"]["nginx"]["volumes"]
                if volume["target"] == "/etc/mega-tls/server.crt"
            )

            def publish_then_restore(label):
                key = self.root / f"retry-{label}.key"
                cert = self.root / f"retry-{label}.crt"
                self._issue_leaf(
                    key,
                    cert,
                    "IP:192.0.2.10,DNS:gateway.example.test",
                    ca_key=self.ca_key,
                    ca_cert=self.ca_cert,
                )
                tls_gateway.custom_gateway_overlay(
                    effective_path,
                    gateway_json,
                    gateway_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=cert,
                    key_file=key,
                )
                gateway_json.write_bytes(overlay_a)
                (gateway_dir / "tls" / "server.crt").write_bytes(tls_a)
                (gateway_dir / "tls" / "key.pem").write_bytes(key_a.read_bytes())

            publish_then_restore("b")
            publish_then_restore("c")

        self.assertTrue(Path(referenced_a).is_file())
        self.assertEqual(Path(referenced_a).read_bytes(), release_a_bytes)
        self.assertTrue(release_a.is_file())
        self.assertEqual(release_a.read_bytes(), cert_a.read_bytes())
        self.assertEqual(gateway_json.read_bytes(), overlay_a)
        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), tls_a)

    def test_dl29_activation_root_fsync_failure_restores_previous_tls_pair(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-activate-fsync.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-activate-fsync"
        gateway_json = self.root / "gateway-activate-fsync.json"
        key_a = self.root / "activate-a.key"
        cert_a = self.root / "activate-a.crt"
        self._issue_leaf(
            key_a,
            cert_a,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        original_fsync = tls_gateway._fsync_path
        with _system_trust(self.ca_cert):
            try:
                tls_gateway.custom_gateway_overlay(
                    effective_path,
                    gateway_json,
                    gateway_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=cert_a,
                    key_file=key_a,
                )
                previous_overlay = gateway_json.read_bytes()
                previous_tls_cert = (gateway_dir / "tls" / "server.crt").read_bytes()
                previous_tls_key = (gateway_dir / "tls" / "key.pem").read_bytes()

                key_b = self.root / "activate-b.key"
                cert_b = self.root / "activate-b.crt"
                self._issue_leaf(
                    key_b,
                    cert_b,
                    "IP:192.0.2.10,DNS:gateway.example.test",
                    ca_key=self.ca_key,
                    ca_cert=self.ca_cert,
                )

                def boom(path):
                    live = gateway_dir / "tls" / "server.crt"
                    if Path(path) == gateway_dir and live.is_file() and live.read_bytes() == cert_b.read_bytes():
                        raise OSError("injected root fsync after tls activation")
                    return original_fsync(path)

                tls_gateway._fsync_path = boom
                with self.assertRaises(OSError):
                    tls_gateway.custom_gateway_overlay(
                        effective_path,
                        gateway_json,
                        gateway_dir,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=cert_b,
                        key_file=key_b,
                    )
            finally:
                tls_gateway._fsync_path = original_fsync

        self.assertEqual(gateway_json.read_bytes(), previous_overlay)
        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), previous_tls_cert)
        self.assertEqual((gateway_dir / "tls" / "key.pem").read_bytes(), previous_tls_key)
        self.assertEqual(previous_tls_cert, cert_a.read_bytes())

    def test_dl29_activation_syncs_tls_releases_between_renames_and_recovers_failed_sync(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-activate-order.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-activate-order"
        gateway_json = self.root / "gateway-activate-order.json"
        key_a = self.root / "order-a.key"
        cert_a = self.root / "order-a.crt"
        key_b = self.root / "order-b.key"
        cert_b = self.root / "order-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        original_replace = os.replace
        original_fsync = tls_gateway._fsync_path
        with _system_trust(self.ca_cert):
            try:
                tls_gateway.custom_gateway_overlay(
                    effective_path, gateway_json, gateway_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_a, key_file=key_a,
                )
                overlay_a = gateway_json.read_bytes()

                # 1. Inject transient failure on tls-releases fsync -> journaled rollback restores A
                #    and syncs both gateway_dir and gateway_dir / "tls-releases".
                releases_dir = gateway_dir / "tls-releases"
                injected = {"done": False}
                rollback_syncs = []

                def fail_releases_fsync_once(path):
                    p = Path(path)
                    if not injected["done"] and p == releases_dir and not (gateway_dir / "tls").exists():
                        injected["done"] = True
                        raise OSError("injected tls-releases fsync failure")
                    if injected["done"]:
                        rollback_syncs.append(p)
                    return original_fsync(path)

                tls_gateway._fsync_path = fail_releases_fsync_once
                with self.assertRaises(OSError):
                    tls_gateway.custom_gateway_overlay(
                        effective_path, gateway_json, gateway_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                    )
                tls_gateway._fsync_path = original_fsync
                self.assertTrue(injected["done"])
                self.assertIn(gateway_dir, rollback_syncs)
                self.assertIn(releases_dir, rollback_syncs)
                self.assertEqual(gateway_json.read_bytes(), overlay_a)
                self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                self.assertFalse((gateway_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())

                # 2. Record real os.replace and _fsync_path during B publication and assert
                #    _fsync_path(gw_dir / "tls-releases") occurs strictly between the two renames.
                events = []

                def traced_replace(src, dst):
                    events.append(("replace", Path(src), Path(dst)))
                    return original_replace(src, dst)

                def traced_fsync(path):
                    events.append(("fsync", Path(path)))
                    return original_fsync(path)

                tls_gateway.os.replace = traced_replace
                tls_gateway._fsync_path = traced_fsync
                tls_gateway.custom_gateway_overlay(
                    effective_path, gateway_json, gateway_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_b, key_file=key_b,
                )

                tls_path = gateway_dir / "tls"
                backup_idx = next(
                    idx for idx, ev in enumerate(events)
                    if ev[0] == "replace" and ev[1] == tls_path and ev[2].parent == releases_dir and ev[2].name.startswith("prev-")
                )
                install_idx = next(
                    idx for idx, ev in enumerate(events)
                    if ev[0] == "replace" and ev[1].parent == gateway_dir and ev[1].name.startswith(".tls-next-") and ev[2] == tls_path
                )
                self.assertLess(backup_idx, install_idx)
                between = events[backup_idx + 1 : install_idx]
                self.assertIn(("fsync", releases_dir), between)
            finally:
                tls_gateway.os.replace = original_replace
                tls_gateway._fsync_path = original_fsync


    def test_dl29_gateway_overlay_uses_one_shared_builder(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-shared.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")

        auto_dir = self.root / "auto-gw"
        auto_dir.mkdir(mode=0o700)
        auto_out = self.root / "auto-gw.json"
        app.gateway_overlay(
            str(effective_path),
            str(auto_out),
            str(auto_dir),
            "192.0.2.10",
            "gateway.example.test",
            "8443",
            "9443",
            "10443",
        )
        auto_doc = json.loads(auto_out.read_text(encoding="utf-8"))
        self.assertTrue((auto_dir / "ca" / "ca.crt").is_file())

        key = self.root / "shared.key"
        cert = self.root / "shared.crt"
        self._issue_leaf(
            key,
            cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        custom_dir = self.root / "custom-gw"
        custom_out = self.root / "custom-gw.json"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path,
                custom_out,
                custom_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=cert,
                key_file=key,
            )
        custom_doc = json.loads(custom_out.read_text(encoding="utf-8"))
        self.assertFalse((custom_dir / "ca").exists())
        self.assertEqual(set(custom_doc["services"]), set(auto_doc["services"]))
        self.assertEqual(
            custom_doc["services"]["nginx"].get("network_mode"),
            auto_doc["services"]["nginx"].get("network_mode"),
        )
        self.assertEqual(
            custom_doc["services"]["nginx"].get("ports"),
            auto_doc["services"]["nginx"].get("ports"),
        )
        self.assertEqual(
            custom_doc["services"]["nginx"].get("healthcheck"),
            auto_doc["services"]["nginx"].get("healthcheck"),
        )
        self.assertEqual(
            {m["target"]: m["read_only"] for m in custom_doc["services"]["nginx"]["volumes"] if m["target"].startswith("/etc/mega-tls/")},
            {"/etc/mega-tls/server.crt": True, "/etc/mega-tls/key.pem": True},
        )

    def test_dl29_failed_b_rollback_then_c_commit_preserves_a_on_prune(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-prune-order.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gateway_dir = self.root / "gateway-prune-order"
        gateway_json = self.root / "gateway-prune-order.json"

        def issue_for(label):
            k = self.root / f"prune-{label}.key"
            c = self.root / f"prune-{label}.crt"
            self._issue_leaf(
                k, c, "IP:192.0.2.10,DNS:gateway.example.test",
                ca_key=self.ca_key, ca_cert=self.ca_cert,
            )
            return k, c

        key_a, cert_a = issue_for("a")
        key_b, cert_b = issue_for("b")
        key_c, cert_c = issue_for("c")
        with _system_trust(self.ca_cert):
            first = tls_gateway.custom_gateway_overlay(
                effective_path, gateway_json, gateway_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            overlay_a = gateway_json.read_bytes()
            tls_a_cert = (gateway_dir / "tls" / "server.crt").read_bytes()
            tls_a_key = (gateway_dir / "tls" / "key.pem").read_bytes()
            release_a = Path(first["published"]["release_dir"])
            referenced_a = Path(first["published"]["cert_file"])
            os.utime(release_a, (1700000100, 1700000100))

            # Simulate failed candidate B followed by rollback to A (overlay_a + tls_a).
            failed_b = tls_gateway.custom_gateway_overlay(
                effective_path, gateway_json, gateway_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
            )
            release_b = Path(failed_b["published"]["release_dir"])
            os.utime(release_b, (1700000200, 1700000200))
            gateway_json.write_bytes(overlay_a)
            (gateway_dir / "tls" / "server.crt").write_bytes(tls_a_cert)
            (gateway_dir / "tls" / "key.pem").write_bytes(tls_a_key)

            # Publish C successfully and run prune_tls_releases as the wizard does.
            third = tls_gateway.custom_gateway_overlay(
                effective_path, gateway_json, gateway_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_c, key_file=key_c,
            )
            release_c = Path(third["published"]["release_dir"])
            os.utime(release_c, (1700000300, 1700000300))
            tls_gateway.prune_tls_releases(gateway_dir, overlay_path=gateway_json)

        self.assertTrue(referenced_a.is_file())
        self.assertEqual(referenced_a.read_bytes(), cert_a.read_bytes())
        self.assertTrue((release_c / "server.crt").is_file())
        self.assertFalse(release_b.exists())

    def test_dl29_crash_recovery_at_both_activation_boundaries(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-crash.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "crash-a.key"
        cert_a = self.root / "crash-a.crt"
        key_b = self.root / "crash-b.key"
        cert_b = self.root / "crash-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            for boundary in ("after_move_aside", "after_tls_replace"):
                with self.subTest(boundary=boundary):
                    gw_dir = self.root / f"gw-{boundary}"
                    gw_json = self.root / f"gw-{boundary}.json"
                    tls_gateway.custom_gateway_overlay(
                        effective_path, gw_json, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_a, key_file=key_a,
                    )
                    overlay_a = gw_json.read_bytes()
                    cert_a_bytes = cert_a.read_bytes()
                    key_a_bytes = key_a.read_bytes()

                    child_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
real_replace = os.replace
gw_dir = Path({str(gw_dir)!r})
gw_json = Path({str(gw_json)!r})
boundary = {boundary!r}
def crash_replace(src, dst):
    if boundary == "after_move_aside" and Path(src) == gw_dir / "tls" and "prev-" in Path(dst).name:
        real_replace(src, dst)
        os._exit(91)
    if boundary == "after_tls_replace" and Path(dst) == gw_dir / "tls" and ".tls-next-" in Path(src).name:
        real_replace(src, dst)
        os._exit(92)
    return real_replace(src, dst)
os.replace = crash_replace
tls_gateway.custom_gateway_overlay(
    {str(effective_path)!r}, {str(gw_json)!r}, {str(gw_dir)!r},
    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
    cert_file={str(cert_b)!r}, key_file={str(key_b)!r},
)
"""
                    child_env = dict(os.environ, SSL_CERT_FILE=str(self.ca_cert), TMPDIR=str(self.root))
                    crashed = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", child_code],
                        env=child_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertIn(crashed.returncode, (91, 92))
                    self.assertTrue((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).is_file())
                    self.assertEqual(gw_json.read_bytes(), overlay_a)
                    if boundary == "after_move_aside":
                        self.assertFalse((gw_dir / "tls").exists())
                    else:
                        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())

                    # Reconcile via CLI recover-gateway under lock.
                    rec = subprocess.run(
                        [sys.executable, "-I", "-B", str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                         "recover-gateway", "--gateway-dir", str(gw_dir)],
                        env=child_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(rec.returncode, 0, rec.stderr)
                    self.assertEqual(json.loads(rec.stdout), {"action": "rolled_back", "recovered": True})
                    self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                    self.assertEqual(gw_json.read_bytes(), overlay_a)
                    self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a_bytes)
                    self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a_bytes)
                    self.assertEqual(list(self.root.glob("dl29-validated-*")), [])
                    self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

    def test_dl29_combined_cert_and_key_bundle_is_rejected(self):
        key = self.root / "bundle.key"
        cert = self.root / "bundle-leaf.crt"
        self._issue_leaf(
            key,
            cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        combined_cert = self.root / "combined-cert.pem"
        combined_cert.write_bytes(cert.read_bytes() + b"\n" + key.read_bytes())
        os.chmod(combined_cert, 0o600)
        with self.assertRaises(tls_gateway.sm.Refusal) as caught:
            tls_gateway.custom_preflight(
                combined_cert, key, "192.0.2.10", domain="gateway.example.test", ca_file=self.ca_cert
            )
        self.assertEqual(caught.exception.code, "TLS_CERT_INVALID")

        combined_ca = self.root / "combined-ca.pem"
        combined_ca.write_bytes(self.ca_cert.read_bytes() + b"\n" + key.read_bytes())
        os.chmod(combined_ca, 0o600)
        with self.assertRaises(tls_gateway.sm.Refusal) as ca_caught:
            tls_gateway.custom_preflight(
                cert, key, "192.0.2.10", domain="gateway.example.test", ca_file=combined_ca
            )
        self.assertEqual(ca_caught.exception.code, "TLS_CERT_INVALID")

    def test_dl29_incomplete_pending_journal_fails_closed_and_preserves_live_tls(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-incomplete.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "inc-a.key"
        cert_a = self.root / "inc-a.crt"
        self._issue_leaf(
            key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        gw_dir = self.root / "gw-incomplete"
        gw_json = self.root / "gw-incomplete.json"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
        pending.write_text("{}", encoding="utf-8")
        os.chmod(pending, 0o600)
        rec = subprocess.run(
            [
                sys.executable, "-I", "-B",
                str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                "recover-gateway", "--gateway-dir", str(gw_dir),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(rec.returncode, 2)
        self.assertEqual(json.loads(rec.stderr)["error"]["code"], "TLS_RECOVERY_JOURNAL_INVALID")
        self.assertTrue(pending.is_file())
        self.assertEqual(pending.read_text(encoding="utf-8"), "{}")
        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
        self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())

    def test_dl29_failed_rollback_preserves_journal_and_recovers_on_restart(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-second-fault.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "sf-a.key"
        cert_a = self.root / "sf-a.crt"
        key_b = self.root / "sf-b.key"
        cert_b = self.root / "sf-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        gw_dir = self.root / "gw-second-fault"
        gw_json = self.root / "gw-second-fault.json"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            overlay_a = gw_json.read_bytes()
            original_fsync = tls_gateway._fsync_path
            original_restore_dest = tls_gateway._restore_destination
            fsync_faulted = [False]

            def fail_dest_fsync(path):
                if Path(path) == gw_json and not fsync_faulted[0]:
                    fsync_faulted[0] = True
                    raise OSError("simulated fsync fault after overlay replace")
                return original_fsync(path)

            def fail_restore_dest(dest_path, prior_bytes, prior_mode):
                if Path(dest_path) == gw_json:
                    raise OSError("simulated second fault during overlay rollback")
                return original_restore_dest(dest_path, prior_bytes, prior_mode)

            tls_gateway._fsync_path = fail_dest_fsync
            tls_gateway._restore_destination = fail_restore_dest
            try:
                with self.assertRaises(OSError):
                    tls_gateway.custom_gateway_overlay(
                        effective_path, gw_json, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                    )
            finally:
                tls_gateway._fsync_path = original_fsync
                tls_gateway._restore_destination = original_restore_dest

            pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            self.assertTrue(pending.is_file())
            self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["phase"], "rolling_back")
            self.assertNotEqual(gw_json.read_bytes(), overlay_a)
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())

            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
            self.assertFalse(pending.exists())
            self.assertEqual(gw_json.read_bytes(), overlay_a)
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())

    def test_dl29_wizard_interruption_after_custom_gateway_reconciles_with_fresh_tmpdir(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-wiz-interrupt.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "wi-a.key"
        cert_a = self.root / "wi-a.crt"
        key_b = self.root / "wi-b.key"
        cert_b = self.root / "wi-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-wiz-int"
        gw_dir.mkdir(mode=0o700)
        override_file = gw_dir / "deploy-local.compose.yml"
        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            init = tls_gateway.custom_gateway_overlay(
                effective_path, override_file, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            release_a_dir = Path(init["published"]["release_dir"])
            overlay_a_bytes = override_file.read_bytes()

            tmp1 = self.root / "tmp-attempt-1"
            tmp1.mkdir(mode=0o700)
            stop_script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp1}"; TUI_LOG="{tmp1}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.root / "wi-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets"
OVERRIDE_FILE="{override_file}"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl07_backup_publication() {{ :; }}; dl07_arm_rollback_traps() {{ :; }}; dl07_restore_publication() {{ :; }}
dlwb_prepare_override() {{ exit 95; }}
run_builder() {{ echo unchanged; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then cat "{effective_path}"; return 0; fi
  return 0
}}
dl_credentials() {{ return 0; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({
                "TMPDIR": str(self.root), "HOME": str(self.root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(cert_b),
                "MEGA2_TLS_KEY_FILE": str(key_b),
                "MEGA2_TLS_CA_FILE": str(self.ca_cert),
                "SSL_CERT_FILE": str(self.ca_cert),
                "SSL_CERT_DIR": hashed_dir,
            })
            crashed = subprocess.run(["bash", "-c", stop_script], env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(crashed.returncode, 95, crashed.stderr)
            pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            self.assertTrue(pending.is_file())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
            self.assertEqual(override_file.read_bytes(), overlay_a_bytes)

            # Delete ephemeral TMP_DIR_1 before restart recovery (fresh TMP_DIR on restart).
            shutil.rmtree(tmp1)
            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
            self.assertFalse(pending.exists())
            self.assertEqual(override_file.read_bytes(), overlay_a_bytes)
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertTrue((release_a_dir / "server.crt").is_file())
            self.assertIn(str(release_a_dir.resolve()), tls_gateway._overlay_release_dirs(gw_dir, override_file))

    def test_dl29_dual_fault_root_fsync_and_prev_rename_recovers_on_restart(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-dual-fault.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "df-a.key"
        cert_a = self.root / "df-a.crt"
        key_b = self.root / "df-b.key"
        cert_b = self.root / "df-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-dual-fault"
        gw_json = self.root / "gw-dual-fault.json"
        original_fsync = tls_gateway._fsync_path
        original_replace = os.replace
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            overlay_a = gw_json.read_bytes()

            def fail_root_fsync(path):
                live = gw_dir / "tls" / "server.crt"
                if Path(path) == gw_dir and live.is_file() and live.read_bytes() == cert_b.read_bytes():
                    raise OSError("injected root fsync after tls activation")
                return original_fsync(path)

            def fail_prev_rename(src, dst):
                src_p = Path(src)
                dst_p = Path(dst)
                if src_p.name.startswith("prev-") and dst_p == gw_dir / "tls":
                    raise OSError("injected prev-* -> tls rename failure")
                return original_replace(src, dst)

            tls_gateway._fsync_path = fail_root_fsync
            os.replace = fail_prev_rename
            try:
                with self.assertRaises(OSError):
                    tls_gateway.custom_gateway_overlay(
                        effective_path, gw_json, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                    )
            finally:
                tls_gateway._fsync_path = original_fsync
                os.replace = original_replace

            pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            self.assertTrue(pending.is_file())
            self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["phase"], "rolling_back")
            self.assertFalse((gw_dir / "tls").exists())
            self.assertEqual(gw_json.read_bytes(), overlay_a)
            prev_dirs = list((gw_dir / "tls-releases").glob("prev-*"))
            self.assertEqual(len(prev_dirs), 1)
            self.assertEqual((prev_dirs[0] / "server.crt").read_bytes(), cert_a.read_bytes())

            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
            self.assertFalse(pending.exists())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual(gw_json.read_bytes(), overlay_a)

    def test_dl29_wizard_tls_backup_restore_skips_matching_and_stages_swap(self):
        gw_dir = self.root / "gw-bak-restore"
        (gw_dir / "tls").mkdir(parents=True, mode=0o700)
        (gw_dir / "tls" / "server.crt").write_bytes(b"CERT-A")
        (gw_dir / "tls" / "key.pem").write_bytes(b"KEY-A")
        os.chmod(gw_dir / "tls" / "server.crt", 0o644)
        os.chmod(gw_dir / "tls" / "key.pem", 0o600)
        bak_tls = self.root / "bak-tls"
        bak_tls.mkdir(mode=0o700)
        (bak_tls / "server.crt").write_bytes(b"CERT-A")
        (bak_tls / "key.pem").write_bytes(b"KEY-A")
        os.chmod(bak_tls / "server.crt", 0o644)
        os.chmod(bak_tls / "key.pem", 0o600)

        cert_ino_before = (gw_dir / "tls" / "server.crt").stat().st_ino
        rep_skip = tls_gateway.restore_tls_backup(gw_dir, "TLS_PRESENT", bak_tls)
        self.assertEqual(rep_skip, {"status": "skipped"})
        self.assertEqual((gw_dir / "tls" / "server.crt").stat().st_ino, cert_ino_before)

        # When live TLS differs, stage + verify + fsync before swapping, with restart recovery covering interruption.
        (gw_dir / "tls" / "server.crt").write_bytes(b"CERT-B")
        real_replace = os.replace

        def crash_on_swap(src, dst):
            if Path(dst) == gw_dir / "tls" and ".tls-restore-" in Path(src).name:
                raise SystemExit(97)
            return real_replace(src, dst)

        with unittest.mock.patch("os.replace", side_effect=crash_on_swap):
            with self.assertRaises(SystemExit):
                tls_gateway.restore_tls_backup(gw_dir, "TLS_PRESENT", bak_tls)

        self.assertTrue((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).is_file())
        self.assertFalse((gw_dir / "tls").exists())
        rec = tls_gateway.recover_pending_tls_activation(gw_dir)
        self.assertEqual(rec, {"recovered": True, "action": "restored_backup"})
        self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), b"CERT-A")
        self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), b"KEY-A")
        self.assertEqual(stat.S_IMODE((gw_dir / "tls" / "key.pem").stat().st_mode), 0o600)

    def test_dl29_contradictory_tls_absent_backup_journal_fails_closed(self):
        # 1. Pre-swap contradictory TLS_ABSENT journal (live tls/ + staged_dir + present-only fields) preserves all files.
        gw_pre = self.root / "gw-contra-pre"
        (gw_pre / "tls").mkdir(parents=True, mode=0o700)
        (gw_pre / "tls" / "server.crt").write_bytes(b"CERT-LIVE")
        (gw_pre / "tls" / "key.pem").write_bytes(b"KEY-LIVE")
        os.chmod(gw_pre / "tls" / "server.crt", 0o644)
        os.chmod(gw_pre / "tls" / "key.pem", 0o600)
        pre_staged = gw_pre / ".tls-restore-pre01"
        pre_staged.mkdir(mode=0o700)
        (pre_staged / "server.crt").write_bytes(b"CERT-BAK")
        (pre_staged / "key.pem").write_bytes(b"KEY-BAK")
        pre_pending = gw_pre / tls_gateway._PENDING_ACTIVATION_NAME
        pre_record = {
            "version": 1,
            "kind": "restore_backup",
            "action": "TLS_ABSENT",
            "tls_dir": str(gw_pre / "tls"),
            "staged_dir": str(pre_staged),
            "failed_dir": None,
            "expected_tls_digests": {
                "server.crt": tls_gateway.hashlib.sha256(b"CERT-BAK").hexdigest(),
                "key.pem": tls_gateway.hashlib.sha256(b"KEY-BAK").hexdigest(),
            },
            "backup_files": {
                "server.crt": [base64.b64encode(b"CERT-BAK").decode("ascii"), 0o644],
                "key.pem": [base64.b64encode(b"KEY-BAK").decode("ascii"), 0o600],
            },
        }
        pre_bytes = (json.dumps(pre_record, sort_keys=True) + "\n").encode("utf-8")
        pre_pending.write_bytes(pre_bytes)
        with self.assertRaises(tls_gateway.sm.Refusal) as pre_err:
            tls_gateway.recover_pending_tls_activation(gw_pre)
        self.assertEqual(pre_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
        self.assertEqual(pre_pending.read_bytes(), pre_bytes)
        self.assertEqual((gw_pre / "tls" / "server.crt").read_bytes(), b"CERT-LIVE")
        self.assertEqual((pre_staged / "server.crt").read_bytes(), b"CERT-BAK")

        # 2. Interrupted-swap contradictory TLS_ABSENT journal preserves failed_dir, staged_dir, and journal.
        gw_int = self.root / "gw-contra-int"
        (gw_int / "tls").mkdir(parents=True, mode=0o700)
        (gw_int / "tls" / "server.crt").write_bytes(b"CERT-B")
        (gw_int / "tls" / "key.pem").write_bytes(b"KEY-B")
        os.chmod(gw_int / "tls" / "server.crt", 0o644)
        os.chmod(gw_int / "tls" / "key.pem", 0o600)
        bak_tls = self.root / "bak-contra-int"
        bak_tls.mkdir(mode=0o700)
        (bak_tls / "server.crt").write_bytes(b"CERT-A")
        (bak_tls / "key.pem").write_bytes(b"KEY-A")
        os.chmod(bak_tls / "server.crt", 0o644)
        os.chmod(bak_tls / "key.pem", 0o600)

        real_replace = os.replace

        def crash_on_swap(src, dst):
            if Path(dst) == gw_int / "tls" and ".tls-restore-" in Path(src).name:
                raise SystemExit(97)
            return real_replace(src, dst)

        with unittest.mock.patch("os.replace", side_effect=crash_on_swap):
            with self.assertRaises(SystemExit):
                tls_gateway.restore_tls_backup(gw_int, "TLS_PRESENT", bak_tls)

        int_pending = gw_int / tls_gateway._PENDING_ACTIVATION_NAME
        int_doc = json.loads(int_pending.read_text(encoding="utf-8"))
        int_failed = Path(int_doc["failed_dir"])
        int_staged = Path(int_doc["staged_dir"])
        self.assertTrue(int_failed.is_dir())
        self.assertTrue(int_staged.is_dir())
        self.assertFalse((gw_int / "tls").exists())

        int_doc["action"] = "TLS_ABSENT"
        tampered_bytes = (json.dumps(int_doc, sort_keys=True) + "\n").encode("utf-8")
        int_pending.write_bytes(tampered_bytes)
        with self.assertRaises(tls_gateway.sm.Refusal) as int_err:
            tls_gateway.recover_pending_tls_activation(gw_int)
        self.assertEqual(int_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
        self.assertEqual(int_pending.read_bytes(), tampered_bytes)
        self.assertTrue(int_failed.is_dir())
        self.assertEqual((int_failed / "server.crt").read_bytes(), b"CERT-B")
        self.assertTrue(int_staged.is_dir())
        self.assertEqual((int_staged / "server.crt").read_bytes(), b"CERT-A")
        self.assertFalse((gw_int / "tls").exists())

        # Restoring action=TLS_PRESENT finishes recovery cleanly.
        int_doc["action"] = "TLS_PRESENT"
        int_pending.write_bytes((json.dumps(int_doc, sort_keys=True) + "\n").encode("utf-8"))
        rec = tls_gateway.recover_pending_tls_activation(gw_int)
        self.assertEqual(rec, {"recovered": True, "action": "restored_backup"})
        self.assertEqual((gw_int / "tls" / "server.crt").read_bytes(), b"CERT-A")
        self.assertEqual(stat.S_IMODE((gw_int / "tls" / "key.pem").lstat().st_mode), 0o600)

    def _assert_foreign_overlay_preserved(self, gateway, overlay):
        pending = gateway / tls_gateway._PENDING_ACTIVATION_NAME
        evidence = (pending, overlay, gateway / "tls/server.crt", gateway / "tls/key.pem")
        before = [path.read_bytes() for path in evidence]
        with self.assertRaises(tls_gateway.sm.Refusal) as refused:
            tls_gateway.recover_pending_tls_activation(gateway)
        self.assertEqual(refused.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual([path.read_bytes() for path in evidence], before)

    def test_dl29_storage_private_volumes_finalize_and_recover(self):
        effective = self._storage_upgrade_config()
        for mode in ("finalize", "recover"):
            with self.subTest(mode=mode):
                root = self.root / mode
                durable = root / "deploy-local.compose.yml"
                staged = self.root / f"staged-{mode}.json"
                result = tls_gateway.custom_gateway_overlay(
                    effective, staged, root, "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=self.cert, key_file=self.key, ca_file=self.ca_cert,
                    defer_finalize=True, durable_dest=durable,
                )
                # The published Compose file includes base services and data mounts.
                doc = json.loads(staged.read_text(encoding="utf-8"))
                doc["services"]["mega2-data-migrate"] = json.loads(effective.read_text(encoding="utf-8"))["services"]["mega2-data-migrate"]
                doc["services"]["mega2"]["volumes"].append(
                    {"type": "volume", "source": "mega2-data", "target": "/var/lib/mega2"}
                )
                durable.write_text(json.dumps(doc), encoding="utf-8")
                staged.unlink()
                if mode == "finalize":
                    self.assertTrue(tls_gateway.finalize_tls_activation(root, durable, tx_id=result["tx_id"])["finalized"])
                else:
                    self.assertEqual(tls_gateway.recover_pending_tls_activation(root)["action"], "committed")
                self.assertFalse((root / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                self.assertEqual((root / "tls" / "server.crt").read_bytes(), self.cert.read_bytes())

    def test_dl29_storage_private_volumes_reject_changed_mounts_sources_and_files(self):
        effective = self._storage_upgrade_config()
        root = self.root / "private-gateway"
        durable = root / "deploy-local.compose.yml"
        staged = self.root / "staged.json"
        tls_gateway.custom_gateway_overlay(
            effective, staged, root, "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
            cert_file=self.cert, key_file=self.key, ca_file=self.ca_cert,
            defer_finalize=True, durable_dest=durable,
        )
        pending = root / tls_gateway._PENDING_ACTIVATION_NAME
        for case in ("writable", "copy", "subpath", "shadow", "renamed", "redirected", "missing", "config", "token"):
            with self.subTest(case=case):
                doc = json.loads(staged.read_text(encoding="utf-8"))
                mounts = doc["services"]["mega2-snowflake-cutover"]["volumes"]
                private = doc["x-mega2-private"]
                if case == "writable":
                    mounts[0]["read_only"] = False
                elif case == "copy":
                    mounts[1]["volume"]["nocopy"] = False
                elif case == "subpath":
                    mounts[0]["volume"]["subpath"] = "alternate"
                elif case == "shadow":
                    doc["services"]["mega2"]["volumes"].append("other:/run/secrets/mega2-push-token:ro")
                elif case == "renamed":
                    for key in ("mega2-config", "mega2-secrets"):
                        doc["volumes"][key]["name"] = key + "-" + "a" * 32
                elif case == "redirected":
                    duplicate = self.root / "duplicate"
                    duplicate.write_bytes((root / "push-token").read_bytes())
                    private["mega2-push-token"] = str(duplicate)
                elif case == "missing":
                    del private["config.gateway.toml"]
                else:
                    source = Path(private["config.gateway.toml" if case == "config" else "mega2-push-token"])
                    original = source.read_bytes()
                    source.write_bytes(b"changed")
                durable.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(sm.Refusal) as refused:
                    tls_gateway.finalize_tls_activation(root, durable)
                self.assertEqual(refused.exception.code, "TLS_RECOVERY_FAILED")
                self.assertTrue(pending.is_file())
                if case in ("config", "token"):
                    source.write_bytes(original)
        durable.write_bytes(staged.read_bytes())
        (root / "push-token").write_bytes(b"changed")
        self.assertEqual(tls_gateway.recover_pending_tls_activation(root)["action"], "rolled_back")
        self.assertFalse(pending.exists())

    def test_dl29_deferred_commit_requires_both_ro_mounts_and_missing_journal_fails_closed(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-omitted-key.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "okm-a.key"
        cert_a = self.root / "okm-a.crt"
        key_b = self.root / "okm-b.key"
        cert_b = self.root / "okm-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            for mode in ("finalize", "recover"):
                with self.subTest(mode=mode):
                    gw_dir = self.root / f"gw-omitted-{mode}"
                    override_file = gw_dir / "deploy-local.compose.yml"
                    tmp_overlay = self.root / f"tmp-overlay-{mode}.json"
                    tls_gateway.custom_gateway_overlay(
                        effective_path, override_file, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_a, key_file=key_a,
                    )
                    overlay_a = override_file.read_bytes()
                    tls_gateway.custom_gateway_overlay(
                        effective_path, tmp_overlay, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                        defer_finalize=True, durable_dest=override_file,
                    )
                    doc_b = json.loads(tmp_overlay.read_text(encoding="utf-8"))
                    doc_b["services"]["nginx"]["volumes"] = [
                        v for v in doc_b["services"]["nginx"]["volumes"]
                        if v.get("target") != "/etc/mega-tls/key.pem"
                    ]
                    override_file.write_text(json.dumps(doc_b, indent=2) + "\n", encoding="utf-8")
                    os.chmod(override_file, 0o600)

                    pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                    self.assertTrue(pending.is_file())
                    if mode == "finalize":
                        with self.assertRaises(tls_gateway.sm.Refusal) as fin_err:
                            tls_gateway.finalize_tls_activation(gw_dir, override_file)
                        self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_FAILED")
                        # Recovery evidence stays intact on finalize refusal.
                        self.assertTrue(pending.is_file())
                    else:
                        self._assert_foreign_overlay_preserved(gw_dir, override_file)
                        # Restore the journaled prior bytes before retrying rollback.
                        override_file.write_bytes(overlay_a)
                        rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                        self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
                        self.assertFalse(pending.exists())
                        self.assertEqual(override_file.read_bytes(), overlay_a)
                        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                        self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())

            # Tampered incoming_dir == tls_dir or overlay_tmp == dest_path in pending journal must refuse
            # TLS_RECOVERY_JOURNAL_INVALID before any cleanup/mutation in both finalize and recover.
            for tamper_field in ("incoming_dir", "overlay_tmp"):
                with self.subTest(tamper_field=tamper_field):
                    gw_tamper = self.root / f"gw-tamper-{tamper_field}"
                    dur_tamper = gw_tamper / "deploy-local.compose.yml"
                    tmp_tamper = self.root / f"tmp-tamper-{tamper_field}.json"
                    res_tamper = tls_gateway.custom_gateway_overlay(
                        effective_path, tmp_tamper, gw_tamper,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                        defer_finalize=True, durable_dest=dur_tamper,
                    )
                    dur_tamper.write_bytes(tmp_tamper.read_bytes())
                    os.chmod(dur_tamper, 0o600)
                    pending_tamper = gw_tamper / tls_gateway._PENDING_ACTIVATION_NAME
                    rec_doc = json.loads(pending_tamper.read_text(encoding="utf-8"))
                    if tamper_field == "incoming_dir":
                        rec_doc["incoming_dir"] = rec_doc["tls_dir"]
                    else:
                        rec_doc["overlay_tmp"] = rec_doc["dest_path"]
                    tampered_bytes = (json.dumps(rec_doc, sort_keys=True) + "\n").encode("utf-8")
                    pending_tamper.write_bytes(tampered_bytes)

                    with self.assertRaises(tls_gateway.sm.Refusal) as fin_tamper_err:
                        tls_gateway.finalize_tls_activation(gw_tamper, dur_tamper, tx_id=res_tamper["tx_id"])
                    self.assertEqual(fin_tamper_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                    with self.assertRaises(tls_gateway.sm.Refusal) as rec_tamper_err:
                        tls_gateway.recover_pending_tls_activation(gw_tamper)
                    self.assertEqual(rec_tamper_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")

                    self.assertEqual(pending_tamper.read_bytes(), tampered_bytes)
                    self.assertEqual((gw_tamper / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
                    self.assertEqual((gw_tamper / "tls" / "key.pem").read_bytes(), key_b.read_bytes())

            # Missing journal during finalize-gateway fails closed with non-zero rc.
            empty_gw = self.root / "gw-missing-journal"
            empty_gw.mkdir(mode=0o700)
            fin_cli = subprocess.run(
                [
                    sys.executable, "-I", "-B",
                    str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                    "finalize-gateway", "--gateway-dir", str(empty_gw),
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(fin_cli.returncode, 0)
            self.assertEqual(json.loads(fin_cli.stderr)["error"]["code"], "TLS_ACTIVATION_JOURNAL_MISSING")

    def test_dl29_empty_preexisting_tls_dir_rejected_consistently(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-empty-tls.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "empty-a.key"
        cert_a = self.root / "empty-a.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-empty-tls"
        (gw_dir / "tls").mkdir(parents=True, mode=0o700)
        overlay = self.root / "empty-tls-overlay.json"
        durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            with self.assertRaises(tls_gateway.sm.Refusal) as caught:
                tls_gateway.custom_gateway_overlay(
                    effective_path, overlay, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_a, key_file=key_a,
                    defer_finalize=True, durable_dest=durable,
                )
            self.assertEqual(caught.exception.code, "TLS_FILE_UNREADABLE")
            self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
            self.assertTrue((gw_dir / "tls").is_dir())
            self.assertEqual(list((gw_dir / "tls").iterdir()), [])

        # Wizard dl07_backup_publication also refuses an empty gateway/tls directory.
        bak_script = (
            'source "$1"; GATEWAY_DIR="$2"; TMP_DIR="$3"; mkdir -p "$TMP_DIR"; '
            'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
            'TUI_LOG="$TMP_DIR/log"; : >"$TUI_LOG"; dl07_backup_publication'
        )
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update({"TMPDIR": str(self.root), "HOME": str(self.root), "MEGA2_DEPLOY_LANG": "en"})
        bak_proc = subprocess.run(
            ["bash", "-c", bak_script, "bash", str(DEPLOY), str(gw_dir), str(self.root / "tmp-empty-bak")],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(bak_proc.returncode, 0)

    def test_dl29_deferred_recovery_fresh_temp_dir_and_durable_failure_preserves_journal(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-defer-fresh.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "df-a.key"
        cert_a = self.root / "df-a.crt"
        key_b = self.root / "df-b.key"
        cert_b = self.root / "df-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            # Case 1: Fresh temporary directory that is removed before recovery; prior durable absent -> broken durable removed.
            gw_fresh = self.root / "gw-fresh-durable-absent"
            durable_dir = self.root / "durable-dir-absent"
            durable_dir.mkdir(mode=0o700)
            durable_file = durable_dir / "deploy-local.compose.yml"
            fresh_tmp_dir = self.root / "fresh-tmp-dir"
            fresh_tmp_dir.mkdir(mode=0o700)
            tmp_overlay = fresh_tmp_dir / "gateway.json"

            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_overlay, gw_fresh,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
                defer_finalize=True, durable_dest=durable_file,
            )
            doc_a = json.loads(tmp_overlay.read_text(encoding="utf-8"))
            doc_a["services"]["nginx"]["volumes"] = [
                v for v in doc_a["services"]["nginx"]["volumes"]
                if v.get("target") != "/etc/mega-tls/key.pem"
            ]
            durable_file.write_text(json.dumps(doc_a, indent=2) + "\n", encoding="utf-8")
            os.chmod(durable_file, 0o600)
            shutil.rmtree(fresh_tmp_dir)

            self._assert_foreign_overlay_preserved(gw_fresh, durable_file)
            durable_file.unlink()
            rec_absent = tls_gateway.recover_pending_tls_activation(gw_fresh)
            self.assertEqual(rec_absent, {"action": "rolled_back", "recovered": True})
            self.assertFalse(durable_file.exists())
            self.assertFalse((gw_fresh / "tls").exists())
            self.assertFalse((gw_fresh / tls_gateway._PENDING_ACTIVATION_NAME).exists())

            # Case 2: Prior durable A exists, fresh temp dir holds staged B, durable reconciliation fails (0500 dir) ->
            # fails closed preserving journal and recovery evidence, then succeeds once dir is writable.
            gw_fail = self.root / "gw-durable-fail"
            dur_parent = self.root / "durable-dir-present"
            dur_parent.mkdir(mode=0o700)
            dur_override = dur_parent / "deploy-local.compose.yml"
            tls_gateway.custom_gateway_overlay(
                effective_path, dur_override, gw_fail,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            overlay_a = dur_override.read_bytes()
            fresh_tmp2 = self.root / "fresh-tmp-dir-2"
            fresh_tmp2.mkdir(mode=0o700)
            tmp_ov2 = fresh_tmp2 / "gateway.json"
            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, tmp_ov2, gw_fail,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_override,
            )
            doc_b = json.loads(tmp_ov2.read_text(encoding="utf-8"))
            doc_b["services"]["nginx"]["volumes"] = [
                v for v in doc_b["services"]["nginx"]["volumes"]
                if v.get("target") != "/etc/mega-tls/key.pem"
            ]
            dur_override.write_text(json.dumps(doc_b, indent=2) + "\n", encoding="utf-8")
            os.chmod(dur_override, 0o600)

            pending_file = gw_fail / tls_gateway._PENDING_ACTIVATION_NAME
            pending_present_bytes = pending_file.read_bytes()
            mutated_present = dur_override.read_bytes()
            os.chmod(dur_parent, 0o500)
            try:
                self._assert_foreign_overlay_preserved(gw_fail, dur_override)
                self.assertTrue((Path(res_b["published"]["release_dir"]) / "server.crt").is_file())
            finally:
                os.chmod(dur_parent, 0o700)

            self._assert_foreign_overlay_preserved(gw_fail, dur_override)
            self.assertEqual(pending_file.read_bytes(), pending_present_bytes)
            self.assertEqual(dur_override.read_bytes(), mutated_present)
            self.assertNotEqual(mutated_present, overlay_a)
            self.assertTrue(tmp_ov2.is_file())

            # With verified prior bytes, an I/O failure must retain rolling_back.
            dur_override.write_bytes(overlay_a)
            real_restore = tls_gateway._restore_destination

            def fail_durable(path, *args, **kwargs):
                if Path(path) == dur_override:
                    raise PermissionError("durable directory is read-only")
                return real_restore(path, *args, **kwargs)

            with unittest.mock.patch.object(tls_gateway, "_restore_destination", side_effect=fail_durable):
                with self.assertRaises(tls_gateway.sm.Refusal) as rec_err:
                    tls_gateway.recover_pending_tls_activation(gw_fail)
            self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(json.loads(pending_file.read_bytes())["phase"], "rolling_back")
            self.assertEqual(tls_gateway.recover_pending_tls_activation(gw_fail),
                             {"action": "rolled_back", "recovered": True})
            self.assertFalse(pending_file.exists())
            self.assertEqual(dur_override.read_bytes(), overlay_a)

    def test_dl29_repeated_certificate_prune_requires_verified_durable_mounts(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-repeat-cert.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key = self.root / "repeat.key"
        cert = self.root / "repeat.crt"
        self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-repeat-cert"
        ov_a = self.root / "ov-a.json"
        ov_b_durable = gw_dir / "deploy-local.compose.yml"
        missing_tmp_ov = self.root / "missing-gateway.json"

        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_a, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_a)

            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_b_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_b = Path(res_b["published"]["release_dir"]).resolve()
            self.assertNotEqual(rel_a, rel_b)

            # Missing temporary overlay must fail closed, preserve all generations, and leave .tls-committed.json untouched.
            with self.assertRaises(tls_gateway.sm.Refusal) as miss_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=missing_tmp_ov)
            self.assertEqual(miss_err.exception.code, "TLS_RECOVERY_FAILED")
            committed_mid = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(committed_mid["current"], str(rel_a))
            self.assertTrue((rel_a / "server.crt").is_file())
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_b / "key.pem").is_file())

            # Omitting overlay_path (even with explicit active_release=rel_a) or passing conflicting
            # active_release against durable Compose B must refuse without removing B or modifying ledger.
            with self.assertRaises(tls_gateway.sm.Refusal) as no_ov_err:
                tls_gateway.prune_tls_releases(gw_dir, active_release=rel_a)
            self.assertEqual(no_ov_err.exception.code, "TLS_ARGUMENT_INVALID")
            cli_no_ov = subprocess.run(
                [
                    sys.executable, "-I", "-B",
                    str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                    "prune-releases", "--gateway-dir", str(gw_dir), "--release", str(rel_a),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(cli_no_ov.returncode, 2)
            self.assertEqual(json.loads(cli_no_ov.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
            with self.assertRaises(tls_gateway.sm.Refusal) as conflict_err:
                tls_gateway.prune_tls_releases(gw_dir, active_release=rel_a, overlay_path=ov_b_durable)
            self.assertEqual(conflict_err.exception.code, "TLS_RECOVERY_FAILED")

            # Malformed or incomplete (single-mount) overlay must also refuse and preserve all generations.
            bad_ov = self.root / "bad-ov.json"
            bad_ov.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(tls_gateway.sm.Refusal) as bad_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=bad_ov)
            self.assertEqual(bad_err.exception.code, "TLS_RECOVERY_FAILED")
            doc_b = json.loads(ov_b_durable.read_text(encoding="utf-8"))
            partial_ov = self.root / "partial-ov.json"
            partial_doc = json.loads(json.dumps(doc_b))
            partial_doc["services"]["nginx"]["volumes"] = [
                v for v in partial_doc["services"]["nginx"]["volumes"]
                if v.get("target") != "/etc/mega-tls/key.pem"
            ]
            partial_ov.write_text(json.dumps(partial_doc), encoding="utf-8")
            with self.assertRaises(tls_gateway.sm.Refusal) as partial_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=partial_ov)
            self.assertEqual(partial_err.exception.code, "TLS_RECOVERY_FAILED")
            # Stale but otherwise valid overlay ov_a while durable Compose mounts rel_b must refuse and preserve rel_b.
            with self.assertRaises(tls_gateway.sm.Refusal) as stale_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_a)
            self.assertEqual(stale_err.exception.code, "TLS_RECOVERY_FAILED")
            committed_still = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(committed_still["current"], str(rel_a))
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_b / "key.pem").is_file())

            # Durable OVERRIDE_FILE with both :ro mounts updates committed.current to B and keeps both A and B.
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_b_durable)
            committed_after = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(committed_after["current"], str(rel_b))
            self.assertEqual(committed_after["previous"], str(rel_a))
            for vol in doc_b["services"]["nginx"]["volumes"]:
                if vol.get("target", "").startswith("/etc/mega-tls/"):
                    self.assertTrue(Path(vol["source"]).is_file())

    def test_dl29_prune_releases_refuses_corrupt_committed_state_and_preserves_generations(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-corrupt-committed.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key = self.root / "corrupt-comm.key"
        cert = self.root / "corrupt-comm.crt"
        self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-corrupt-committed"
        ov_a = self.root / "ov-corrupt-a.json"
        ov_b_durable = gw_dir / "deploy-local.compose.yml"

        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_a, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_a)

            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_b_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_b = Path(res_b["published"]["release_dir"]).resolve()
            self.assertNotEqual(rel_a, rel_b)

            committed_path = gw_dir / tls_gateway._COMMITTED_STATE_NAME
            bad_ledgers = [
                ("syntax", "{"),
                ("empty-object", "{}"),
                ("missing-previous-and-replaced", json.dumps({"current": str(rel_a)})),
                ("missing-replaced", json.dumps({"current": str(rel_a), "previous": None})),
                ("null-replaced", json.dumps({"current": str(rel_a), "previous": None, "replaced_sources": None})),
                ("all-empty-fields", json.dumps({"current": None, "previous": None, "replaced_sources": []})),
                ("non-release-current", json.dumps({"current": "/etc/passwd", "previous": None, "replaced_sources": []})),
                ("tls-dir-as-previous", json.dumps({"current": str(rel_a), "previous": str(gw_dir / "tls"), "replaced_sources": []})),
                ("prev-dir-as-previous", json.dumps({"current": str(rel_a), "previous": str(gw_dir / "tls-releases" / "prev-1234"), "replaced_sources": []})),
                ("missing-replaced-source", json.dumps({"current": str(rel_a), "previous": None, "replaced_sources": [str(gw_dir / "tls-releases" / "missing-rel")]})),
            ]
            for label, payload in bad_ledgers:
                with self.subTest(ledger=label):
                    committed_path.write_text(payload, encoding="utf-8")
                    with self.assertRaises(tls_gateway.sm.Refusal) as caught:
                        tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_b_durable)
                    self.assertEqual(caught.exception.code, "TLS_COMMITTED_STATE_INVALID")
                    self.assertEqual(committed_path.read_text(encoding="utf-8"), payload)
                    self.assertTrue((rel_a / "server.crt").is_file())
                    self.assertTrue((rel_a / "key.pem").is_file())
                    self.assertTrue((rel_b / "server.crt").is_file())
                    self.assertTrue((rel_b / "key.pem").is_file())

    def test_dl29_deferred_install_lock_serializes_concurrent_recover_and_prune(self):
        import fcntl

        model = self._effective_overlay_model()
        effective_path = self.root / "effective-lock-order.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "lo-a.key"
        cert_a = self.root / "lo-a.crt"
        key_b = self.root / "lo-b.key"
        cert_b = self.root / "lo-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
        with _system_trust(self.ca_cert):
            for mode, lock_rel in (("wizard-gw-lock", "in_gw"), ("default-parent-lock", "in_parent")):
                with self.subTest(mode=mode):
                    case_dir = self.root / f"case-{mode}"
                    case_dir.mkdir(mode=0o700)
                    gw_dir = case_dir / "gw"
                    gw_dir.mkdir(mode=0o700)
                    dur_override = gw_dir / "deploy-local.compose.yml"
                    tmp_ov_b = case_dir / "tmp-ov-b.json"

                    res_a = tls_gateway.custom_gateway_overlay(
                        effective_path, dur_override, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_a, key_file=key_a,
                    )
                    rel_a = Path(res_a["published"]["release_dir"]).resolve()
                    tls_gateway.prune_tls_releases(gw_dir, overlay_path=dur_override)
                    overlay_a_bytes = dur_override.read_bytes()

                    lock_path = (gw_dir / "install.lock") if lock_rel == "in_gw" else (case_dir / "install.lock")
                    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        kwargs = {"install_lock": lock_path} if lock_rel == "in_gw" else {}
                        res_b = tls_gateway.custom_gateway_overlay(
                            effective_path, tmp_ov_b, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_b, key_file=key_b,
                            defer_finalize=True, durable_dest=dur_override,
                            in_install_lock=True,
                            install_lock_fd=lock_fd,
                            **kwargs,
                        )
                        rel_b = Path(res_b["published"]["release_dir"]).resolve()
                        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                        self.assertTrue(pending.is_file())
                        pending_doc = json.loads(pending.read_text(encoding="utf-8"))
                        self.assertEqual(pending_doc["install_lock"], str(lock_path))

                        # Pause before durable overlay B publication: external recover-gateway and
                        # prune-releases without --in-install-lock, or with unverified --in-install-lock
                        # (missing --install-lock-fd, non-inherited fd, decoy fd, or unlocked fd), must refuse.
                        for subcmd_args in (
                            ["recover-gateway", "--gateway-dir", str(gw_dir)],
                            ["prune-releases", "--gateway-dir", str(gw_dir), "--overlay", str(dur_override)],
                        ):
                            proc = subprocess.run(
                                [sys.executable, "-I", "-B", str(script_path), *subcmd_args],
                                capture_output=True, text=True, timeout=30,
                            )
                            self.assertNotEqual(proc.returncode, 0)
                            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_GATEWAY_BUSY")

                        for forged_args, expected_code in (
                            (
                                ["recover-gateway", "--gateway-dir", str(gw_dir), "--in-install-lock"],
                                "TLS_ARGUMENT_INVALID",
                            ),
                            (
                                [
                                    "recover-gateway", "--gateway-dir", str(gw_dir),
                                    "--install-lock", str(lock_path), "--in-install-lock",
                                ],
                                "TLS_ARGUMENT_INVALID",
                            ),
                            (
                                [
                                    "recover-gateway", "--gateway-dir", str(gw_dir),
                                    "--install-lock", str(lock_path), "--in-install-lock", "--install-lock-fd", "8",
                                ],
                                "TLS_ARGUMENT_INVALID",
                            ),
                            (
                                [
                                    "prune-releases", "--gateway-dir", str(gw_dir), "--overlay", str(dur_override),
                                    "--install-lock", str(lock_path), "--in-install-lock", "--install-lock-fd", "8",
                                ],
                                "TLS_ARGUMENT_INVALID",
                            ),
                        ):
                            forged = subprocess.run(
                                [sys.executable, "-I", "-B", str(script_path), *forged_args],
                                capture_output=True, text=True, timeout=30,
                            )
                            self.assertNotEqual(forged.returncode, 0)
                            self.assertEqual(json.loads(forged.stderr)["error"]["code"], expected_code)

                        # Inherited fd pointing to a decoy file (even exclusively flocked) must be refused.
                        decoy_lock = case_dir / "decoy.lock"
                        decoy_fd = os.open(decoy_lock, os.O_CREAT | os.O_RDWR, 0o600)
                        try:
                            fcntl.flock(decoy_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            os.set_inheritable(decoy_fd, True)
                            decoy_proc = subprocess.run(
                                [
                                    sys.executable, "-I", "-B", str(script_path),
                                    "recover-gateway", "--gateway-dir", str(gw_dir),
                                    "--install-lock", str(lock_path), "--in-install-lock",
                                    "--install-lock-fd", str(decoy_fd),
                                ],
                                pass_fds=(decoy_fd,),
                                capture_output=True, text=True, timeout=30,
                            )
                            self.assertNotEqual(decoy_proc.returncode, 0)
                            self.assertEqual(json.loads(decoy_proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                        finally:
                            fcntl.flock(decoy_fd, fcntl.LOCK_UN)
                            os.close(decoy_fd)

                        # Inherited fd opened on real lock_path WITHOUT holding LOCK_EX while parent holds LOCK_EX -> TLS_GATEWAY_BUSY.
                        unlocked_fd = os.open(lock_path, os.O_RDONLY)
                        try:
                            os.set_inheritable(unlocked_fd, True)
                            unlocked_proc = subprocess.run(
                                [
                                    sys.executable, "-I", "-B", str(script_path),
                                    "recover-gateway", "--gateway-dir", str(gw_dir),
                                    "--install-lock", str(lock_path), "--in-install-lock",
                                    "--install-lock-fd", str(unlocked_fd),
                                ],
                                pass_fds=(unlocked_fd,),
                                capture_output=True, text=True, timeout=30,
                            )
                            self.assertNotEqual(unlocked_proc.returncode, 0)
                            self.assertEqual(json.loads(unlocked_proc.stderr)["error"]["code"], "TLS_GATEWAY_BUSY")
                        finally:
                            os.close(unlocked_fd)

                        # Direct Python mutators without lock keywords must also acquire install.lock by default
                        # and refuse TLS_GATEWAY_BUSY leaving B and its pending journal intact.
                        for busy_fn in (
                            lambda: tls_gateway.custom_gateway_overlay(
                                effective_path, case_dir / "contend-ov.json", gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_a, key_file=key_a,
                            ),
                            lambda: tls_gateway.publish_custom_material(
                                gw_dir,
                                tls_gateway.custom_preflight(
                                    cert_a, key_a, "192.0.2.10", "gateway.example.test", ca_file=self.ca_cert
                                ),
                            ),
                            lambda: tls_gateway.finalize_tls_activation(gw_dir, dur_override, tx_id=res_b["tx_id"]),
                            lambda: tls_gateway.restore_tls_backup(gw_dir, "TLS_ABSENT"),
                        ):
                            with self.assertRaises(tls_gateway.sm.Refusal) as busy_err:
                                busy_fn()
                            self.assertEqual(busy_err.exception.code, "TLS_GATEWAY_BUSY")

                        self.assertTrue(pending.is_file())
                        self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["phase"], "activating")
                        self.assertTrue(tmp_ov_b.is_file())
                        self.assertEqual(dur_override.read_bytes(), overlay_a_bytes)
                        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
                        self.assertTrue((rel_a / "server.crt").is_file())
                        self.assertTrue((rel_b / "server.crt").is_file())

                        # Publish durable overlay B and finalize via an independent child that genuinely inherits lock_fd.
                        os.replace(tmp_ov_b, dur_override)
                        os.chmod(dur_override, 0o600)
                        os.set_inheritable(lock_fd, True)
                        fin_child = subprocess.run(
                            [
                                sys.executable, "-I", "-B", str(script_path),
                                "finalize-gateway", "--gateway-dir", str(gw_dir),
                                "--overlay", str(dur_override), "--tx-id", res_b["tx_id"],
                                "--install-lock", str(lock_path), "--in-install-lock",
                                "--install-lock-fd", str(lock_fd),
                            ],
                            pass_fds=(lock_fd,),
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(fin_child.returncode, 0, fin_child.stderr + fin_child.stdout)
                        fin = json.loads(fin_child.stdout)
                        self.assertTrue(fin["finalized"])
                        self.assertFalse(pending.exists())
                        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
                    finally:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        os.close(lock_fd)

                    # Once install.lock is unlocked, an inherited fd without LOCK_EX (or with only LOCK_SH) is still refused.
                    sh_fd = os.open(lock_path, os.O_RDONLY)
                    try:
                        fcntl.flock(sh_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        os.set_inheritable(sh_fd, True)
                        sh_proc = subprocess.run(
                            [
                                sys.executable, "-I", "-B", str(script_path),
                                "prune-releases", "--gateway-dir", str(gw_dir), "--overlay", str(dur_override),
                                "--install-lock", str(lock_path), "--in-install-lock",
                                "--install-lock-fd", str(sh_fd),
                            ],
                            pass_fds=(sh_fd,),
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertNotEqual(sh_proc.returncode, 0)
                        self.assertEqual(json.loads(sh_proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                    finally:
                        fcntl.flock(sh_fd, fcntl.LOCK_UN)
                        os.close(sh_fd)

                    # Once install.lock is released, standalone prune-releases succeeds.
                    prune_ok = subprocess.run(
                        [sys.executable, "-I", "-B", str(script_path), "prune-releases", "--gateway-dir", str(gw_dir), "--overlay", str(dur_override)],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(prune_ok.returncode, 0, prune_ok.stderr)
                    committed = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
                    self.assertEqual(committed["current"], str(rel_b))
                    self.assertEqual(committed["previous"], str(rel_a))

    def test_dl29_prune_releases_requires_explicit_nonempty_gateway_dir(self):
        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
        eff_path = self.root / "empty-gw-effective.json"
        eff_path.write_text(json.dumps(self._effective_overlay_model()), encoding="utf-8")

        cli_cases = [
            ("prune-releases", []),
            ("prune-releases", ["--gateway-dir", ""]),
            ("prune-releases", ["--gateway-dir", "   "]),
            ("recover-gateway", []),
            ("recover-gateway", ["--gateway-dir", ""]),
            ("recover-gateway", ["--gateway-dir", "   "]),
            ("finalize-gateway", []),
            ("finalize-gateway", ["--gateway-dir", ""]),
            ("finalize-gateway", ["--gateway-dir", "   "]),
            ("restore-tls-backup", ["--action", "TLS_ABSENT"]),
            ("restore-tls-backup", ["--gateway-dir", "", "--action", "TLS_ABSENT"]),
            ("restore-tls-backup", ["--gateway-dir", "   ", "--action", "TLS_ABSENT"]),
            (
                "custom-gateway",
                [
                    "--config", str(eff_path),
                    "--dest", str(self.root / "empty-gw-dest.json"),
                    "--gateway-dir", "",
                    "--bind", "127.0.0.1",
                    "--webport", "8443",
                    "--gitport", "9443",
                    "--objport", "10443",
                    "--cert", str(self.cert),
                    "--key", str(self.key),
                ],
            ),
        ]
        for idx, (cmd, extra_args) in enumerate(cli_cases):
            with self.subTest(case=idx, cmd=cmd, extra_args=extra_args):
                empty_dir = self.root / f"empty-cwd-{idx}"
                (empty_dir / "tls").mkdir(parents=True, mode=0o755)
                empty_sentinel = empty_dir / "tls" / "sentinel"
                empty_sentinel.write_bytes(b"KEEP-SENTINEL")
                os.chmod(empty_dir, 0o755)
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(script_path), cmd, *extra_args],
                    cwd=str(empty_dir),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                self.assertEqual(stat.S_IMODE(empty_dir.stat().st_mode), 0o755)
                self.assertEqual(sorted(p.name for p in empty_dir.iterdir()), ["tls"])
                self.assertEqual(empty_sentinel.read_bytes(), b"KEEP-SENTINEL")
                self.assertFalse((empty_dir / tls_gateway._GATEWAY_LOCK_NAME).exists())
                self.assertFalse((empty_dir / "install.lock").exists())

        # Also verify direct tls_gateway.main(...) and Python mutating APIs refuse "", "   ", None without touching cwd.
        direct_cwd = self.root / "empty-cwd-direct"
        (direct_cwd / "tls").mkdir(parents=True, mode=0o755)
        direct_sentinel = direct_cwd / "tls" / "sentinel"
        direct_sentinel.write_bytes(b"KEEP-SENTINEL")
        os.chmod(direct_cwd, 0o755)
        saved_cwd = os.getcwd()
        try:
            os.chdir(direct_cwd)
            with redirect_stderr(io.StringIO()) as err_buf:
                self.assertEqual(
                    tls_gateway.main(["restore-tls-backup", "--gateway-dir", "", "--action", "TLS_ABSENT"]),
                    2,
                )
            self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "TLS_ARGUMENT_INVALID")
            for bad_dir in ("", "   ", None):
                for fn in (
                    lambda d=bad_dir: tls_gateway.restore_tls_backup(d, "TLS_ABSENT"),
                    lambda d=bad_dir: tls_gateway.recover_pending_tls_activation(d),
                    lambda d=bad_dir: tls_gateway.finalize_tls_activation(d),
                    lambda d=bad_dir: tls_gateway.prune_tls_releases(d),
                    lambda d=bad_dir: tls_gateway.custom_gateway_overlay(
                        eff_path, self.root / "direct-ov.json", d,
                        "127.0.0.1", "", "8443", "9443", "10443",
                        cert_file=self.cert, key_file=self.key,
                    ),
                ):
                    with self.assertRaises(tls_gateway.sm.Refusal) as caught:
                        fn()
                    self.assertEqual(caught.exception.code, "TLS_ARGUMENT_INVALID")
            self.assertEqual(stat.S_IMODE(direct_cwd.stat().st_mode), 0o755)
            self.assertEqual(sorted(p.name for p in direct_cwd.iterdir()), ["tls"])
            self.assertEqual(direct_sentinel.read_bytes(), b"KEEP-SENTINEL")
            self.assertFalse((direct_cwd / tls_gateway._GATEWAY_LOCK_NAME).exists())
        finally:
            os.chdir(saved_cwd)

    def test_dl29_concurrent_custom_gateway_publishers_do_not_delete_each_others_staging(self):
        gw_dir = self.root / "concurrent-gw"
        gw_dir.mkdir(mode=0o700)
        eff_path = self.root / "concurrent-effective.json"
        eff_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        key_a = self.root / "conc-a.key"
        cert_a = self.root / "conc-a.crt"
        key_b = self.root / "conc-b.key"
        cert_b = self.root / "conc-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            b_staged = threading.Event()
            a_done = threading.Event()
            b_tid = [None]
            real_lock = tls_gateway._tls_operation_locks

            def gated_lock(gateway_dir, **kwargs):
                if threading.get_ident() == b_tid[0]:
                    b_staged.set()
                    if not a_done.wait(timeout=30):
                        raise TimeoutError("timed out waiting for publisher A")
                return real_lock(gateway_dir, **kwargs)

            results = {}
            errors = {}

            def run_b():
                b_tid[0] = threading.get_ident()
                try:
                    results["b"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path),
                        str(self.root / "conc-b.json"),
                        str(gw_dir),
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=str(cert_b),
                        key_file=str(key_b),
                    )
                except BaseException as exc:
                    errors["b"] = exc

            with unittest.mock.patch.object(tls_gateway, "_tls_operation_locks", side_effect=gated_lock):
                t_b = threading.Thread(target=run_b)
                t_b.start()
                self.assertTrue(b_staged.wait(timeout=30))
                try:
                    results["a"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path),
                        str(self.root / "conc-a.json"),
                        str(gw_dir),
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=str(cert_a),
                        key_file=str(key_a),
                    )
                finally:
                    a_done.set()
                t_b.join(timeout=30)

            self.assertFalse(errors, errors)
            self.assertEqual(results["a"]["mode"], "custom")
            self.assertEqual(results["b"]["mode"], "custom")
            self.assertTrue((self.root / "conc-a.json").is_file())
            self.assertTrue((self.root / "conc-b.json").is_file())
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

    def test_dl29_public_ca_default_system_trust_argv_has_no_ca_flags(self):
        untrusted_key = self.root / "sys-untrusted.key"
        untrusted_cert = self.root / "sys-untrusted.crt"
        self._issue_leaf(untrusted_key, untrusted_cert, "IP:127.0.0.1,DNS:gateway.example.test")
        clean_env = {k: v for k, v in os.environ.items() if k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
        seen_verify_argvs = []
        real_run = tls_gateway.subprocess.run

        def spy_run(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and len(argv) >= 2 and argv[1] == "verify":
                seen_verify_argvs.append(list(argv))
            return real_run(argv, *args, **kwargs)

        with unittest.mock.patch.dict(os.environ, clean_env, clear=True):
            with unittest.mock.patch.object(tls_gateway.subprocess, "run", side_effect=spy_run):
                with self.assertRaises(sm.Refusal) as caught:
                    tls_gateway.custom_preflight(untrusted_cert, untrusted_key, "127.0.0.1", "gateway.example.test")
            self.assertEqual(caught.exception.code, "TLS_CHAIN_INVALID")
            self.assertEqual(len(seen_verify_argvs), 1)
            verify_argv = seen_verify_argvs[0]
            for forbidden in ("-CAfile", "-CApath", "-no-CAfile", "-no-CApath", "-no-CAstore"):
                self.assertNotIn(forbidden, verify_argv)

    def test_dl29_apply_stack_custom_mode_refuses_cert_missing_domain_san(self):
        gw_dir = self.root / "apply-missing-dom-gw"
        gw_dir.mkdir(mode=0o700)
        tmp_dir = self.root / "apply-missing-dom-tmp"
        tmp_dir.mkdir(mode=0o700)
        effective_path = tmp_dir / "effective-fixture.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        gw_key = self.root / "ip-only.key"
        gw_cert = self.root / "ip-only.crt"
        self._issue_leaf(gw_key, gw_cert, "IP:192.0.2.10", ca_key=self.ca_key, ca_cert=self.ca_cert)
        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.root / "apply-missing-dom-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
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
dl_credentials() {{ return 0; }}
prepare_host_volume_dirs() {{ :; }}
remove_our_gateway() {{ :; }}
run_py() {{
  printf '%s\\n' "$*" >>"$TMP_DIR/run_py.log"
  if [[ "${{1:-}}" == gateway ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -I -B "{ROOT / 'scripts' / 'deploy_local' / 'py' / '_bootstrap.py'}" "$@"
    return $?
  fi
  return 0
}}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then
    cat "{effective_path}"
    return 0
  fi
  return 0
}}
curl() {{ return 0; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update(
            {
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(gw_cert),
                "MEGA2_TLS_KEY_FILE": str(gw_key),
                "MEGA2_TLS_CA_FILE": str(self.ca_cert),
                "SSL_CERT_FILE": str(self.ca_cert),
                "SSL_CERT_DIR": hashed_dir,
            }
        )
        with _system_trust(self.ca_cert):
            proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(proc.returncode, 0)
            combined_log = proc.stderr + (tmp_dir / "tui.log").read_text(encoding="utf-8")
            self.assertIn("TLS_SAN_MISSING", combined_log)
            self.assertFalse((gw_dir / "tls").exists())

    def test_dl29_gateway_overlay_validates_config_before_creating_state(self):
        bad_cfg = self.root / "bad-scale-compose.json"
        bad_cfg.write_text(json.dumps({"services": {"mega2": {"scale": True}}}), encoding="utf-8")

        fresh_state = self.root / "fresh-gateway-state"
        dest_auto = self.root / "auto-dest.json"
        with self.assertRaises(compose_gen.ConfigError) as auto_err:
            app.gateway_overlay(
                bad_cfg, dest_auto, fresh_state,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
            )
        self.assertEqual(auto_err.exception.code, "INVALID_CONFIG")
        self.assertFalse(fresh_state.exists())
        self.assertFalse(dest_auto.exists())

        empty_state = self.root / "empty-gateway-state"
        empty_state.mkdir(mode=0o700)
        with self.assertRaises(compose_gen.ConfigError) as empty_err:
            app.gateway_overlay(
                bad_cfg, dest_auto, empty_state,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
            )
        self.assertEqual(empty_err.exception.code, "INVALID_CONFIG")
        self.assertEqual(list(empty_state.iterdir()), [])
        self.assertFalse((empty_state / "ca").exists())
        self.assertFalse(dest_auto.exists())

        custom_state = self.root / "custom-bad-state"
        custom_state.mkdir(mode=0o700)
        dest_custom = self.root / "custom-dest.json"
        with _system_trust(self.ca_cert):
            with self.assertRaises(compose_gen.ConfigError) as custom_err:
                tls_gateway.custom_gateway_overlay(
                    bad_cfg, dest_custom, custom_state,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=self.cert, key_file=self.key, ca_file=self.ca_cert,
                )
            self.assertEqual(custom_err.exception.code, "INVALID_CONFIG")
            self.assertEqual(list(custom_state.iterdir()), [])
            self.assertFalse(dest_custom.exists())

    def test_dl29_client_auth_only_leaf_rejected_with_tls_chain_invalid(self):
        client_key = self.root / "client-only.key"
        client_cert = self.root / "client-only.crt"
        self._issue_leaf(
            client_key,
            client_cert,
            "IP:127.0.0.1,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
            extended_key_usage="clientAuth",
        )
        with self.assertRaises(sm.Refusal) as caught:
            tls_gateway.custom_preflight(
                client_cert,
                client_key,
                "127.0.0.1",
                "gateway.example.test",
                ca_file=self.ca_cert,
            )
        self.assertEqual(caught.exception.code, "TLS_CHAIN_INVALID")

    def test_dl29_preview_tls_mode_and_wizard_details_reflect_custom_mode(self):
        cfg_file = self.root / "preview-custom.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "tls.mode": "custom",
                    "tls.cert_file": str(self.cert),
                    "tls.key_file": str(self.key),
                }
            ),
            encoding="utf-8",
        )
        preview_tmp = self.root / "preview-tmp"
        preview_tmp.mkdir(mode=0o700)
        preview_gw = self.root / "preview-gw"
        preview_gw.mkdir(mode=0o700)
        script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{preview_tmp}"; TUI_LOG="{preview_tmp}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{preview_gw}"; AUTHORITY_ROOT="{preview_gw}"; STATE_DIR="{self.root / "preview-state"}"; DEPLOY_DIR="$STATE_DIR"
COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"; OVERRIDE_FILE="{preview_gw}/deploy-local.compose.yml"
MODE="storage"; ACCESS="external"; PLATFORM="linux"; HOST_OS="linux"; VOLUME_ACTION="keep"; PROJECT="alpha"
BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB=""; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_MEGA2=9000; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=29000
VOL_DIR_RUSTFS=""; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
SSH_ENABLED="false"; ADMIN_LIST="admin"; OCI_ENABLED="false"; ARTIFACTS_ENABLED="true"
DEPLOY_PULL_POLICY="never"; DL26_RESOLVED_IMAGE_MEGA2="genedna/mega2:latest"; DL26_RESOLVED_GATEWAY_IMAGE="nginx:alpine"
tui_panel() {{
  shift 2
  while [[ $# -ge 2 ]]; do
    printf '%s=%s\\n' "$1" "$2"
    shift 2
  done
}}
printf 'PREVIEW_MODE=%s\\n' "$(dl29_preview_tls_mode)"
print_details
"""
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "SCRIPT_RUNTIME_DIR",
                "TMP_DIR",
                "DL_OWNED_RUNTIME_DIR",
                "DL_OWNED_TMP_DIR",
                "MEGA2_TLS_MODE",
                "MEGA2_TLS_CERT_FILE",
                "MEGA2_TLS_KEY_FILE",
                "MEGA2_TLS_CA_FILE",
                "DL_CONFIG_FILE",
                "MEGA2_CONFIG",
                "DL_SET_OPS_JSON",
            )
        }
        base_env.update({"TMPDIR": str(self.root), "HOME": str(self.root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

        custom_proc = subprocess.run(
            ["bash", "-c", script],
            env={**base_env, "DL_CONFIG_FILE": str(cfg_file)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(custom_proc.returncode, 0, custom_proc.stderr + custom_proc.stdout)
        self.assertIn("PREVIEW_MODE=custom\n", custom_proc.stdout)
        self.assertIn("TLS=supplied certificate; clients use system trust or the specified CA\n", custom_proc.stdout)
        self.assertNotIn("clients must trust the local CA", custom_proc.stdout)

        auto_proc = subprocess.run(
            ["bash", "-c", script],
            env=base_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(auto_proc.returncode, 0, auto_proc.stderr + auto_proc.stdout)
        self.assertIn("PREVIEW_MODE=auto-ca\n", auto_proc.stdout)
        self.assertIn("TLS=clients must trust the local CA\n", auto_proc.stdout)

    def _run_apply_stack_custom_script(
        self,
        *,
        gw_dir,
        tmp_dir,
        state_dir,
        effective_path,
        cert_file,
        key_file,
        ca_file,
        hashed_dir,
        fail_dlwb=False,
        crash_dlwb=False,
        fail_builder=False,
        extra_script="",
    ):
        dlwb_body = 'DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf \'services: {}\\n\' >"$DLWB_OVERRIDE_FILE"'
        trap_stub = ""
        if crash_dlwb:
            dlwb_body = "exit 95"
            trap_stub = "dl07_arm_rollback_traps() { :; }"
        elif fail_dlwb:
            dlwb_body = "return 1"
        builder_body = "echo unchanged"
        if fail_builder:
            builder_body = "return 1"
        script = f"""
set -euo pipefail
source "{DEPLOY}"
{trap_stub}
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{state_dir}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets" "$GATEWAY_DIR"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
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
dlwb_prepare_override() {{ {dlwb_body}; }}
dl08_cedar_install_guard() {{ :; }}
run_builder() {{ {builder_body}; }}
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
run_py() {{
  printf '%s\\n' "$*" >>"$TMP_DIR/run_py.log"
  if [[ "${{1:-}}" == gateway ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -I -B "{ROOT / 'scripts' / 'deploy_local' / 'py' / '_bootstrap.py'}" "$@"
    return $?
  fi
  return 0
}}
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
{extra_script}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update(
            {
                "TMPDIR": str(self.root),
                "HOME": str(self.root),
                "MEGA2_DEPLOY_LANG": "en",
                "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(cert_file),
                "MEGA2_TLS_KEY_FILE": str(key_file),
                "MEGA2_TLS_CA_FILE": str(ca_file),
                "SSL_CERT_FILE": str(ca_file),
                "SSL_CERT_DIR": hashed_dir,
            }
        )
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)

    def test_dl29_apply_stack_failure_after_custom_gateway_runs_real_restore_and_recover(self):
        gw_dir = self.root / "real-rb-gw"
        gw_dir.mkdir(mode=0o700)
        state_dir = self.root / "real-rb-state"
        effective_path = self.root / "real-rb-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        key_a = self.root / "rb-a.key"
        cert_a = self.root / "rb-a.crt"
        key_b = self.root / "rb-b.key"
        cert_b = self.root / "rb-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            # 1. Fresh install failure after custom-gateway must remove tls/ and reconcile pending journal.
            tmp_fresh_fail = self.root / "real-rb-tmp-fresh"
            tmp_fresh_fail.mkdir(mode=0o700)
            fresh_fail = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_fresh_fail,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                fail_dlwb=True,
            )
            self.assertNotEqual(fresh_fail.returncode, 0)
            self.assertFalse((gw_dir / "tls").exists())
            self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
            self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())

            # 2. Clean install with cert A, then fail upgrade to cert B after custom-gateway.
            tmp_a = self.root / "real-rb-tmp-a"
            tmp_a.mkdir(mode=0o700)
            ok_a = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_a,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
            )
            self.assertEqual(ok_a.returncode, 0, ok_a.stderr + ok_a.stdout)
            overlay_a_bytes = (gw_dir / "deploy-local.compose.yml").read_bytes()

            tmp_b_fail = self.root / "real-rb-tmp-b"
            tmp_b_fail.mkdir(mode=0o700)
            fail_b = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_b_fail,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_b,
                key_file=key_b,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                fail_dlwb=True,
            )
            self.assertNotEqual(fail_b.returncode, 0)
            self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual((gw_dir / "deploy-local.compose.yml").read_bytes(), overlay_a_bytes)


    def test_dl29_apply_stack_success_finalizes_commits_and_prunes_releases(self):
        gw_dir = self.root / "finalize-prune-gw"
        gw_dir.mkdir(mode=0o700)
        state_dir = self.root / "finalize-prune-state"
        effective_path = self.root / "finalize-prune-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        certs = []
        for tag in ("a", "b", "c"):
            k = self.root / f"fp-{tag}.key"
            c = self.root / f"fp-{tag}.crt"
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            certs.append((k, c))

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            releases = []
            for idx, (k, c) in enumerate(certs):
                tmp_d = self.root / f"fp-tmp-{idx}"
                tmp_d.mkdir(mode=0o700)
                proc = self._run_apply_stack_custom_script(
                    gw_dir=gw_dir,
                    tmp_dir=tmp_d,
                    state_dir=state_dir,
                    effective_path=effective_path,
                    cert_file=c,
                    key_file=k,
                    ca_file=self.ca_cert,
                    hashed_dir=hashed_dir,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertFalse((gw_dir / "ca").exists())
                fp_calls = (tmp_d / "run_py.log").read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(line.startswith("audit-bindings ") for line in fp_calls), fp_calls)
                self.assertFalse(any(line.startswith("gateway ") for line in fp_calls), fp_calls)
                self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                committed_path = gw_dir / tls_gateway._COMMITTED_STATE_NAME
                self.assertTrue(committed_path.is_file())
                committed = json.loads(committed_path.read_text(encoding="utf-8"))
                overlay_rels = tls_gateway._overlay_release_dirs(gw_dir, gw_dir / "deploy-local.compose.yml")
                self.assertEqual(len(overlay_rels), 1)
                self.assertEqual(committed["current"], overlay_rels[0])
                releases.append(Path(overlay_rels[0]).name)

            committed = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(Path(committed["current"]).name, releases[2])
            self.assertEqual(Path(committed["previous"]).name, releases[1])
            remaining = self._release_dirs(gw_dir)
            self.assertEqual(remaining, sorted([releases[1], releases[2]]))
            self.assertNotIn(releases[0], remaining)

    def test_dl29_apply_stack_start_runs_recover_gateway_and_fails_closed_on_corrupt_journal(self):
        gw_dir = self.root / "start-rec-gw"
        gw_dir.mkdir(mode=0o700)
        state_dir = self.root / "start-rec-state"
        effective_path = self.root / "start-rec-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        key_a = self.root / "sr-a.key"
        cert_a = self.root / "sr-a.crt"
        key_b = self.root / "sr-b.key"
        cert_b = self.root / "sr-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            tmp_a = self.root / "sr-tmp-a"
            tmp_a.mkdir(mode=0o700)
            ok_a = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_a,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
            )
            self.assertEqual(ok_a.returncode, 0, ok_a.stderr + ok_a.stdout)
            overlay_a_bytes = (gw_dir / "deploy-local.compose.yml").read_bytes()

            tmp_crash = self.root / "sr-tmp-crash"
            tmp_crash.mkdir(mode=0o700)
            crashed = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_crash,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_b,
                key_file=key_b,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                crash_dlwb=True,
            )
            self.assertEqual(crashed.returncode, 95, crashed.stderr)
            pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            self.assertTrue(pending.is_file())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())

            # Remove crashed TMP_DIR, then restart via apply_stack (aborting in run_builder after startup recovery).
            shutil.rmtree(tmp_crash)
            tmp_restart = self.root / "sr-tmp-restart"
            tmp_restart.mkdir(mode=0o700)
            restarted = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_restart,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                fail_builder=True,
            )
            self.assertNotEqual(restarted.returncode, 0)
            self.assertFalse(pending.exists())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual((gw_dir / "deploy-local.compose.yml").read_bytes(), overlay_a_bytes)


            # Corrupt pending journal must fail closed at apply_stack startup before run_builder.
            pending.write_text('{"version":1,"phase":"activating"}', encoding="utf-8")
            tmp_corrupt = self.root / "sr-tmp-corrupt"
            tmp_corrupt.mkdir(mode=0o700)
            corrupt = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_corrupt,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                fail_builder=True,
            )
            self.assertNotEqual(corrupt.returncode, 0)
            self.assertIn("Could not recover interrupted TLS activation state", corrupt.stderr)
            self.assertTrue(pending.is_file())

    def test_dl29_defer_finalize_requires_durable_dest_before_staging_and_rejects_incomplete_journal(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-defer-required.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "dr-a.key"
        cert_a = self.root / "dr-a.crt"
        key_b = self.root / "dr-b.key"
        cert_b = self.root / "dr-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
        with _system_trust(self.ca_cert):
            # 1. custom_gateway_overlay(defer_finalize=True) without durable_dest must fail before creating/staging anything.
            for idx, bad_durable in enumerate((None, "", "   ", "relative/compose.yml")):
                gw_api = self.root / f"gw-defer-api-{idx}"
                tmp_api = self.root / f"tmp-defer-api-{idx}"
                tmp_api.mkdir(mode=0o700)
                dest_api = tmp_api / "gateway.json"
                with self.subTest(api_bad_durable=bad_durable):
                    with self.assertRaises(sm.Refusal) as caught:
                        tls_gateway.custom_gateway_overlay(
                            effective_path,
                            dest_api,
                            gw_api,
                            "192.0.2.10",
                            "gateway.example.test",
                            "8443",
                            "9443",
                            "10443",
                            cert_file=cert_a,
                            key_file=key_a,
                            defer_finalize=True,
                            durable_dest=bad_durable,
                        )
                    self.assertEqual(caught.exception.code, "TLS_ARGUMENT_INVALID")
                    self.assertFalse(gw_api.exists())
                    self.assertFalse(dest_api.exists())
                    self.assertEqual(list(tmp_api.iterdir()), [])

            # 2. CLI custom-gateway --defer-finalize without --durable-dest (or empty/whitespace) fails before any staging/locks.
            cli_cases = [
                [],
                ["--durable-dest", ""],
                ["--durable-dest", "   "],
            ]
            for idx, extra in enumerate(cli_cases):
                gw_cli = self.root / f"gw-defer-cli-{idx}"
                tmp_cli = self.root / f"tmp-defer-cli-{idx}"
                tmp_cli.mkdir(mode=0o700)
                dest_cli = tmp_cli / "gateway.json"
                with self.subTest(cli_extra=extra):
                    proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(script_path),
                            "custom-gateway",
                            "--config", str(effective_path),
                            "--dest", str(dest_cli),
                            "--gateway-dir", str(gw_cli),
                            "--bind", "192.0.2.10",
                            "--domain", "gateway.example.test",
                            "--webport", "8443",
                            "--gitport", "9443",
                            "--objport", "10443",
                            "--cert", str(cert_a),
                            "--key", str(key_a),
                            "--defer-finalize",
                            *extra,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 2)
                    self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                    self.assertFalse(gw_cli.exists())
                    self.assertFalse(dest_cli.exists())
                    self.assertEqual(list(tmp_cli.iterdir()), [])

            # 3. Incomplete deferred journals (durable_dest_path null, missing, or empty) must fail closed before any
            #    mutation under BOTH temp-dir lifetimes (intact temp dir vs removed temp dir), on both fresh and upgrade gw.
            for mode in ("fresh", "upgrade"):
                for mutation in ("null", "missing", "empty"):
                    for temp_lifetime in ("intact", "removed"):
                        tag = f"{mode}-{mutation}-{temp_lifetime}"
                        with self.subTest(case=tag):
                            gw_dir = self.root / f"gw-inc-{tag}"
                            dur_dir = self.root / f"dur-inc-{tag}"
                            dur_dir.mkdir(mode=0o700)
                            durable_file = dur_dir / "deploy-local.compose.yml"
                            if mode == "upgrade":
                                tls_gateway.custom_gateway_overlay(
                                    effective_path,
                                    durable_file,
                                    gw_dir,
                                    "192.0.2.10",
                                    "gateway.example.test",
                                    "8443",
                                    "9443",
                                    "10443",
                                    cert_file=cert_a,
                                    key_file=key_a,
                                )
                                prior_durable_bytes = durable_file.read_bytes()
                            else:
                                prior_durable_bytes = None

                            tmp_dir = self.root / f"tmp-inc-{tag}"
                            tmp_dir.mkdir(mode=0o700)
                            tmp_overlay = tmp_dir / "gateway.json"
                            tls_gateway.custom_gateway_overlay(
                                effective_path,
                                tmp_overlay,
                                gw_dir,
                                "192.0.2.10",
                                "gateway.example.test",
                                "8443",
                                "9443",
                                "10443",
                                cert_file=cert_b,
                                key_file=key_b,
                                defer_finalize=True,
                                durable_dest=durable_file,
                            )

                            pending_path = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                            rec = json.loads(pending_path.read_text(encoding="utf-8"))
                            if mutation == "null":
                                rec["durable_dest_path"] = None
                            elif mutation == "missing":
                                rec.pop("durable_dest_path", None)
                            else:
                                rec["durable_dest_path"] = ""
                            pending_bytes = (json.dumps(rec) + "\n").encode("utf-8")
                            pending_path.write_bytes(pending_bytes)

                            tls_snap_before = tls_gateway._tls_snapshot(gw_dir / "tls")
                            rels_before = sorted(p.name for p in (gw_dir / "tls-releases").iterdir())

                            if temp_lifetime == "removed":
                                shutil.rmtree(tmp_dir)
                            else:
                                self.assertTrue(tmp_overlay.is_file())

                            with self.assertRaises(sm.Refusal) as rec_err:
                                tls_gateway.recover_pending_tls_activation(gw_dir)
                            self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")

                            with self.assertRaises(sm.Refusal) as fin_err:
                                tls_gateway.finalize_tls_activation(gw_dir, tmp_overlay)
                            self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")

                            # Zero mutations occurred on rejection.
                            self.assertEqual(pending_path.read_bytes(), pending_bytes)
                            self.assertEqual(tls_gateway._tls_snapshot(gw_dir / "tls"), tls_snap_before)
                            self.assertEqual(sorted(p.name for p in (gw_dir / "tls-releases").iterdir()), rels_before)
                            if prior_durable_bytes is not None:
                                self.assertEqual(durable_file.read_bytes(), prior_durable_bytes)
                            else:
                                self.assertFalse(durable_file.exists())

    def test_dl29_recovery_sweeps_stale_staging_residue_without_touching_live_dirs(self):
        import errno
        import fcntl

        model = self._effective_overlay_model()
        effective_path = self.root / "effective-sweep.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "sweep-a.key"
        cert_a = self.root / "sweep-a.crt"
        self._issue_leaf(
            key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )

        gw_dir = self.root / "gw-sweep"
        dur_override = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, dur_override, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            rel_a = Path(res_a["published"]["release_dir"])

            # Preflight staging dir must carry the .tls-staging.json ownership marker (0600) while active.
            preflight = tls_gateway.custom_preflight(
                cert_a, key_a, "192.0.2.10", domain="gateway.example.test", stage_parent=gw_dir
            )
            try:
                staged_dir = Path(preflight["staged_dir"])
                staged_marker = staged_dir / tls_gateway._STAGING_MARKER_NAME
                self.assertTrue(staged_marker.is_file())
                self.assertEqual(stat.S_IMODE(staged_marker.lstat().st_mode), 0o600)
                self.assertTrue(tls_gateway._is_disposable_staging_dir(staged_dir))
            finally:
                tls_gateway._release_staged_dir(preflight["staged_dir"])

            stale_dirs = [
                gw_dir / "dl29-validated-orphaned",
                gw_dir / ".tls-stage-orphaned",
                gw_dir / ".tls-next-orphaned",
            ]
            for d in stale_dirs:
                d.mkdir(mode=0o700)
                (d / "key.pem").write_bytes(b"ORPHAN-KEY")
                marker = d / tls_gateway._STAGING_MARKER_NAME
                marker.write_text(
                    json.dumps({"version": 1, "managed": "tls-gateway", "kind": "disposable-staging"}),
                    encoding="utf-8",
                )
                os.chmod(marker, 0o600)

            manual_dirs = [
                (gw_dir / "dl29-validated-manual", b"KEEP"),
                (gw_dir / ".tls-stage-manual", b"KEEP-MANUAL"),
                (gw_dir / ".tls-next-manual", b"KEEP-NEXT"),
            ]
            for manual_dir, content in manual_dirs:
                manual_dir.mkdir(mode=0o700)
                (manual_dir / "keep.txt").write_bytes(content)

            active_dir = gw_dir / "dl29-validated-active"
            active_dir.mkdir(mode=0o700)
            (active_dir / "key.pem").write_bytes(b"ACTIVE-KEY")
            active_marker = active_dir / tls_gateway._STAGING_MARKER_NAME
            active_marker.write_text(
                json.dumps({"version": 1, "managed": "tls-gateway", "kind": "disposable-staging"}),
                encoding="utf-8",
            )
            os.chmod(active_marker, 0o600)
            (gw_dir / "ca").mkdir(mode=0o700)
            (gw_dir / "ca" / "sentinel").write_bytes(b"KEEP-CA")

            active_fd = os.open(active_dir, os.O_RDONLY)
            try:
                fcntl.flock(active_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                self.assertEqual(rec, {"recovered": False})
                for d in stale_dirs:
                    self.assertFalse(d.exists())
                self.assertTrue(active_dir.is_dir())
                for manual_dir, content in manual_dirs:
                    self.assertEqual((manual_dir / "keep.txt").read_bytes(), content)
            finally:
                os.close(active_fd)

            rec2 = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec2, {"recovered": False})
            self.assertFalse(active_dir.exists())
            for manual_dir, content in manual_dirs:
                self.assertEqual((manual_dir / "keep.txt").read_bytes(), content)

            # Lock error (non-EWOULDBLOCK/EAGAIN OSError) must preserve marked staging directory.
            lockerr_dir = gw_dir / "dl29-validated-lockerr"
            lockerr_dir.mkdir(mode=0o700)
            (lockerr_dir / "keep-locked.txt").write_bytes(b"LOCKERR-KEEP")
            lockerr_marker = lockerr_dir / tls_gateway._STAGING_MARKER_NAME
            lockerr_marker.write_text(
                json.dumps({"version": 1, "managed": "tls-gateway", "kind": "disposable-staging"}),
                encoding="utf-8",
            )
            os.chmod(lockerr_marker, 0o600)

            real_flock = tls_gateway.fcntl.flock
            def flock_with_err(fd, op):
                if op == (fcntl.LOCK_EX | fcntl.LOCK_NB):
                    try:
                        if os.stat(fd).st_ino == lockerr_dir.stat().st_ino:
                            raise OSError(errno.EIO, "simulated flock error")
                    except FileNotFoundError:
                        pass
                return real_flock(fd, op)

            with unittest.mock.patch.object(tls_gateway.fcntl, "flock", side_effect=flock_with_err):
                rec3 = tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec3, {"recovered": False})
            self.assertTrue(lockerr_dir.is_dir())
            self.assertEqual((lockerr_dir / "keep-locked.txt").read_bytes(), b"LOCKERR-KEEP")

            # Unmarked manual directories must also survive custom publication and pruning.
            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, dur_override, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            rel_b = Path(res_b["published"]["release_dir"])
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=dur_override)
            for manual_dir, content in manual_dirs:
                self.assertEqual((manual_dir / "keep.txt").read_bytes(), content)
            self.assertFalse(lockerr_dir.exists())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertFalse((gw_dir / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())
            self.assertFalse((rel_a / tls_gateway._STAGING_MARKER_NAME).exists())
            self.assertFalse((rel_b / tls_gateway._STAGING_MARKER_NAME).exists())
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertEqual((gw_dir / "ca" / "sentinel").read_bytes(), b"KEEP-CA")

    def test_dl29_refuses_symlinked_tls_releases_without_mutating_target(self):
        state = schema.load_state(
            cli_values={
                "deployment.mode": "megaui",
                "deployment.platform": "linux",
                "deployment.project_name": "p1",
                "deployment.deploy_dir": str(self.root / "deploy-symlink-rel"),
            }
        )
        model = compose_gen.build_model(state)
        for service, spec in model["services"].items():
            spec.setdefault("image", f"fixture/{service}:1")
        model["services"]["mega2"].setdefault("environment", {}).update(
            {
                "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://127.0.0.1:7001",
                "MEGA_RUSTFS__S3_PORT": "9000",
            }
        )
        model["services"]["mega2"]["network_mode"] = "host"
        model["services"]["mega2"]["command"] = ["--host", "127.0.0.1", "-p", "8000"]
        model["services"]["megaui-next"]["network_mode"] = "host"
        model["services"]["megaui-next"].setdefault("environment", {})["PORT"] = "7001"
        model["services"]["megaui-collab"]["network_mode"] = "host"
        model["services"]["megaui-collab"].setdefault("environment", {})["MEGA_COLLAB_PORT"] = "7002"
        model["services"]["rustfs"]["ports"] = [{"published": 9000, "target": 9000, "host_ip": "127.0.0.1"}]

        gw_key = self.root / "sym-gw.key"
        gw_cert = self.root / "sym-gw.crt"
        self._issue_leaf(
            gw_key,
            gw_cert,
            "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key,
            ca_cert=self.ca_cert,
        )
        effective_path = self.root / "effective-symlink-rel.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")

        gw_dir = self.root / "gateway-symlink-rel"
        gw_dir.mkdir(mode=0o700)
        sibling = self.root / "sibling-releases-target"
        sibling.mkdir(mode=0o750)
        os.chmod(sibling, 0o750)
        (gw_dir / "tls-releases").symlink_to(sibling)
        gateway_json = self.root / "gateway-symlink-rel.json"

        with _system_trust(self.ca_cert):
            with self.assertRaises(tls_gateway.sm.Refusal) as caught:
                tls_gateway.custom_gateway_overlay(
                    effective_path,
                    gateway_json,
                    gw_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=gw_cert,
                    key_file=gw_key,
                )
            self.assertEqual(caught.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o750)
            self.assertEqual(list(sibling.iterdir()), [])
            self.assertFalse(gateway_json.exists())
            self.assertFalse((gw_dir / "tls").exists())
            self.assertEqual(list(gw_dir.glob("gateway-*")), [])
            self.assertEqual(list(gw_dir.glob(".tls-stage-*")), [])
            self.assertEqual(list(gw_dir.glob(".tls-next-*")), [])
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

            preflight = tls_gateway.custom_preflight(gw_cert, gw_key, "192.0.2.10", domain="gateway.example.test")
            try:
                with self.assertRaises(tls_gateway.sm.Refusal) as pub_err:
                    tls_gateway.publish_custom_material(gw_dir, preflight)
                self.assertEqual(pub_err.exception.code, "TLS_FILE_UNREADABLE")
            finally:
                tls_gateway._release_staged_dir(preflight["staged_dir"])
            with self.assertRaises(tls_gateway.sm.Refusal) as rec_err:
                tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec_err.exception.code, "TLS_FILE_UNREADABLE")
            with self.assertRaises(tls_gateway.sm.Refusal) as prune_err:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=gateway_json)
            self.assertEqual(prune_err.exception.code, "TLS_FILE_UNREADABLE")

            self.assertEqual(stat.S_IMODE(sibling.stat().st_mode), 0o750)
            self.assertEqual(list(sibling.iterdir()), [])

    def test_dl29_interrupted_publish_keeps_staging_marker_for_recovery_sweep(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-int-sweep.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "int-a.key"
        cert_a = self.root / "int-a.crt"
        key_b = self.root / "int-b.key"
        cert_b = self.root / "int-b.crt"
        self._issue_leaf(
            key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        self._issue_leaf(
            key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )

        with _system_trust(self.ca_cert):
            for point in ("before_pending_journal", "before_release_rename"):
                with self.subTest(point=point):
                    gw_dir = self.root / f"gw-int-{point}"
                    gw_json = self.root / f"gw-int-{point}.json"
                    res_a = tls_gateway.custom_gateway_overlay(
                        effective_path, gw_json, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_a, key_file=key_a,
                    )
                    rel_a = Path(res_a["published"]["release_dir"])
                    self.assertFalse((gw_dir / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())
                    self.assertFalse((rel_a / tls_gateway._STAGING_MARKER_NAME).exists())

                    manual_validated = gw_dir / "dl29-validated-manual"
                    manual_validated.mkdir(mode=0o700)
                    (manual_validated / "keep.txt").write_bytes(b"KEEP-VALIDATED")
                    manual_stage = gw_dir / ".tls-stage-manual"
                    manual_stage.mkdir(mode=0o700)
                    (manual_stage / "keep.txt").write_bytes(b"KEEP-STAGE")
                    manual_next = gw_dir / ".tls-next-manual"
                    manual_next.mkdir(mode=0o700)
                    (manual_next / "keep.txt").write_bytes(b"KEEP-NEXT")

                    child_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
gw_dir = Path({str(gw_dir)!r})
point = {point!r}
real_write_json = tls_gateway._write_json_atomic
real_replace = os.replace
def crash_write_json(target, payload, mode=0o600):
    if point == "before_pending_journal" and Path(target) == gw_dir / tls_gateway._PENDING_ACTIVATION_NAME:
        os._exit(93)
    return real_write_json(target, payload, mode=mode)
def crash_replace(src, dst):
    if (
        point == "before_release_rename"
        and Path(src).parent == gw_dir
        and Path(src).name.startswith(".tls-stage-")
        and Path(dst).parent == gw_dir / "tls-releases"
    ):
        os._exit(94)
    return real_replace(src, dst)
tls_gateway._write_json_atomic = crash_write_json
os.replace = crash_replace
tls_gateway.custom_gateway_overlay(
    {str(effective_path)!r}, {str(gw_json)!r}, {str(gw_dir)!r},
    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
    cert_file={str(cert_b)!r}, key_file={str(key_b)!r},
)
"""
                    child_env = dict(os.environ, SSL_CERT_FILE=str(self.ca_cert), TMPDIR=str(self.root))
                    crashed = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", child_code],
                        env=child_env, capture_output=True, text=True, timeout=60,
                    )
                    self.assertIn(crashed.returncode, (93, 94))
                    self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())

                    if point == "before_pending_journal":
                        orphaned = [
                            p for p in gw_dir.glob(".tls-next-*") if p.name != ".tls-next-manual"
                        ]
                        self.assertEqual(len(orphaned), 1)
                        self.assertTrue((orphaned[0] / "key.pem").is_file())
                        self.assertTrue((orphaned[0] / tls_gateway._STAGING_MARKER_NAME).is_file())
                    else:
                        orphaned = [
                            p for p in gw_dir.glob(".tls-stage-*") if p.name != ".tls-stage-manual"
                        ]
                        self.assertEqual(len(orphaned), 1)
                        self.assertTrue((orphaned[0] / "key.pem").is_file())
                        self.assertTrue((orphaned[0] / tls_gateway._STAGING_MARKER_NAME).is_file())

                    rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                    self.assertEqual(rec, {"recovered": False})

                    self.assertEqual([p.name for p in gw_dir.glob(".tls-next-*")], [".tls-next-manual"])
                    self.assertEqual([p.name for p in gw_dir.glob(".tls-stage-*")], [".tls-stage-manual"])
                    self.assertEqual([p.name for p in gw_dir.glob("dl29-validated-*")], ["dl29-validated-manual"])
                    self.assertEqual((manual_validated / "keep.txt").read_bytes(), b"KEEP-VALIDATED")
                    self.assertEqual((manual_stage / "keep.txt").read_bytes(), b"KEEP-STAGE")
                    self.assertEqual((manual_next / "keep.txt").read_bytes(), b"KEEP-NEXT")
                    self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                    self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
                    if point == "before_pending_journal":
                        remaining_keys = sorted((gw_dir / "tls-releases").glob("*/key.pem"))
                        self.assertEqual(remaining_keys, [rel_a / "key.pem"])

    def test_dl29_recovery_rejects_nested_and_traversal_tls_dir(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-nested-tls.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "nest-a.key"
        cert_a = self.root / "nest-a.crt"
        key_b = self.root / "nest-b.key"
        cert_b = self.root / "nest-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            for scenario in ("first-install", "renewal"):
                for bad_kind in ("nested", "traversal"):
                    with self.subTest(scenario=scenario, bad_kind=bad_kind):
                        gw_dir = self.root / f"gw-nest-{scenario}-{bad_kind}"
                        dur_ov = gw_dir / "deploy-local.compose.yml"
                        tmp_ov = self.root / f"tmp-nest-{scenario}-{bad_kind}.json"
                        if scenario == "renewal":
                            tls_gateway.custom_gateway_overlay(
                                effective_path, dur_ov, gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_a, key_file=key_a,
                            )
                        res_b = tls_gateway.custom_gateway_overlay(
                            effective_path, tmp_ov, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_b, key_file=key_b,
                            defer_finalize=True, durable_dest=dur_ov,
                        )
                        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                        rec_doc = json.loads(pending.read_text(encoding="utf-8"))
                        if bad_kind == "nested":
                            rec_doc["tls_dir"] = str(gw_dir / "unused" / "tls")
                        else:
                            rec_doc["tls_dir"] = f"{gw_dir}/unused/../tls"
                        tampered = (json.dumps(rec_doc, sort_keys=True) + "\n").encode("utf-8")
                        pending.write_bytes(tampered)

                        with self.assertRaises(tls_gateway.sm.Refusal) as rec_err:
                            tls_gateway.recover_pending_tls_activation(gw_dir)
                        self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                        with self.assertRaises(tls_gateway.sm.Refusal) as fin_err:
                            tls_gateway.finalize_tls_activation(gw_dir, dur_ov, tx_id=res_b["tx_id"])
                        self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                        self.assertEqual(pending.read_bytes(), tampered)
                        self.assertTrue((Path(res_b["published"]["release_dir"]) / "server.crt").is_file())
                        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())

            # Also verify restore_backup journals reject nested/traversal tls_dir before mutating anything.
            gw_rb = self.root / "gw-nest-rb"
            (gw_rb / "tls").mkdir(parents=True, mode=0o700)
            (gw_rb / "tls" / "server.crt").write_bytes(b"KEEP-CERT")
            (gw_rb / "tls" / "key.pem").write_bytes(b"KEEP-KEY")
            rb_pending = gw_rb / tls_gateway._PENDING_ACTIVATION_NAME
            rb_bytes = (
                json.dumps(
                    {
                        "version": 1,
                        "kind": "restore_backup",
                        "action": "TLS_ABSENT",
                        "tls_dir": str(gw_rb / "unused" / "tls"),
                        "failed_dir": str(gw_rb / ".tls-failed-nest01"),
                    },
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            rb_pending.write_bytes(rb_bytes)
            with self.assertRaises(tls_gateway.sm.Refusal) as rb_err:
                tls_gateway.recover_pending_tls_activation(gw_rb)
            self.assertEqual(rb_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
            self.assertEqual(rb_pending.read_bytes(), rb_bytes)
            self.assertEqual((gw_rb / "tls" / "server.crt").read_bytes(), b"KEEP-CERT")

            # Missing failed_dir or explicit null failed_dir with a real live tls/ directory must refuse
            # TLS_RECOVERY_JOURNAL_INVALID without mutating the journal or deleting live TLS files.
            for variant, payload in (
                (
                    "missing_failed_dir",
                    {
                        "version": 1,
                        "kind": "restore_backup",
                        "action": "TLS_ABSENT",
                        "tls_dir": str(gw_rb / "tls"),
                    },
                ),
                (
                    "null_failed_dir",
                    {
                        "version": 1,
                        "kind": "restore_backup",
                        "action": "TLS_ABSENT",
                        "tls_dir": str(gw_rb / "tls"),
                        "failed_dir": None,
                    },
                ),
            ):
                with self.subTest(variant=variant):
                    raw_bytes = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
                    rb_pending.write_bytes(raw_bytes)
                    with self.assertRaises(tls_gateway.sm.Refusal) as abs_err:
                        tls_gateway.recover_pending_tls_activation(gw_rb)
                    self.assertEqual(abs_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                    self.assertEqual(rb_pending.read_bytes(), raw_bytes)
                    self.assertEqual((gw_rb / "tls" / "server.crt").read_bytes(), b"KEEP-CERT")
                    self.assertEqual((gw_rb / "tls" / "key.pem").read_bytes(), b"KEEP-KEY")

            # Valid interrupted TLS_ABSENT restore (both pre-move and post-move crash points) removes
            # live tls/ and the transaction's failed_dir while preserving unrelated sibling directories.
            for crash_stage in ("before_move", "before_rmtree"):
                with self.subTest(crash_stage=crash_stage):
                    gw_abs = self.root / f"gw-abs-valid-{crash_stage}"
                    (gw_abs / "tls").mkdir(parents=True, mode=0o700)
                    (gw_abs / "tls" / "server.crt").write_bytes(b"ABS-CERT")
                    (gw_abs / "tls" / "key.pem").write_bytes(b"ABS-KEY")
                    os.chmod(gw_abs / "tls" / "key.pem", 0o600)
                    unrelated_sib = gw_abs / ".tls-failed-unrelated"
                    unrelated_sib.mkdir(mode=0o700)
                    (unrelated_sib / "keep.txt").write_bytes(b"KEEP-SIBLING")

                    real_replace = os.replace
                    real_rmtree = shutil.rmtree

                    def interrupt_absent(arg1, *args, **kwargs):
                        if crash_stage == "before_move" and Path(arg1) == gw_abs / "tls":
                            raise SystemExit(98)
                        return real_replace(arg1, *args, **kwargs)

                    def interrupt_rmtree(target, *args, **kwargs):
                        if (
                            crash_stage == "before_rmtree"
                            and Path(target).parent == gw_abs
                            and Path(target).name.startswith(".tls-failed-")
                            and Path(target) != unrelated_sib
                        ):
                            raise SystemExit(99)
                        return real_rmtree(target, *args, **kwargs)

                    if crash_stage == "before_move":
                        with unittest.mock.patch("os.replace", side_effect=interrupt_absent):
                            with self.assertRaises(SystemExit):
                                tls_gateway.restore_tls_backup(gw_abs, "TLS_ABSENT")
                    else:
                        with unittest.mock.patch("shutil.rmtree", side_effect=interrupt_rmtree):
                            with self.assertRaises(SystemExit):
                                tls_gateway.restore_tls_backup(gw_abs, "TLS_ABSENT")

                    abs_pending = gw_abs / tls_gateway._PENDING_ACTIVATION_NAME
                    self.assertTrue(abs_pending.is_file())
                    abs_doc = json.loads(abs_pending.read_text(encoding="utf-8"))
                    recorded_failed = Path(abs_doc["failed_dir"])
                    self.assertEqual(recorded_failed.parent.resolve(), gw_abs.resolve())
                    if crash_stage == "before_move":
                        self.assertTrue((gw_abs / "tls" / "key.pem").is_file())
                        self.assertFalse(recorded_failed.exists())
                    else:
                        self.assertFalse((gw_abs / "tls").exists())
                        self.assertTrue((recorded_failed / "key.pem").is_file())

                    rec_abs = tls_gateway.recover_pending_tls_activation(gw_abs)
                    self.assertEqual(rec_abs, {"recovered": True, "action": "restored_absent"})
                    self.assertFalse(abs_pending.exists())
                    self.assertFalse((gw_abs / "tls").exists())
                    self.assertFalse(recorded_failed.exists())
                    self.assertEqual((unrelated_sib / "keep.txt").read_bytes(), b"KEEP-SIBLING")

    def test_dl29_rollback_enforces_0600_mode_on_key_pem(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-rb-mode.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "rbm-a.key"
        cert_a = self.root / "rbm-a.crt"
        key_b = self.root / "rbm-b.key"
        cert_b = self.root / "rbm-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            # 1. Slow path: previous_dir/key.pem weakened to 0644 before recovery -> repaired to 0600.
            gw_slow = self.root / "gw-rbm-slow"
            ov_slow = gw_slow / "deploy-local.compose.yml"
            tmp_slow = self.root / "tmp-rbm-slow.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_slow, gw_slow,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            ov_a_bytes = ov_slow.read_bytes()
            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_slow, gw_slow,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=ov_slow,
            )
            pending_slow = gw_slow / tls_gateway._PENDING_ACTIVATION_NAME
            prev_dir = Path(json.loads(pending_slow.read_text(encoding="utf-8"))["previous_dir"])
            os.chmod(prev_dir / "key.pem", 0o644)

            rec_slow = tls_gateway.recover_pending_tls_activation(gw_slow)
            self.assertEqual(rec_slow, {"recovered": True, "action": "rolled_back"})
            self.assertFalse(pending_slow.exists())
            self.assertEqual(ov_slow.read_bytes(), ov_a_bytes)
            self.assertEqual((gw_slow / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual(stat.S_IMODE((gw_slow / "tls" / "key.pem").lstat().st_mode), 0o600)

            # 2. Fast path: live tls/ already matches prior_tls_digests with key.pem at 0644 -> repaired to 0600.
            gw_fast = self.root / "gw-rbm-fast"
            ov_fast = gw_fast / "deploy-local.compose.yml"
            tmp_fast = self.root / "tmp-rbm-fast.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_fast, gw_fast,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_fast, gw_fast,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=ov_fast,
            )
            pending_fast = gw_fast / tls_gateway._PENDING_ACTIVATION_NAME
            prev_fast = Path(json.loads(pending_fast.read_text(encoding="utf-8"))["previous_dir"])
            shutil.rmtree(gw_fast / "tls")
            shutil.copytree(prev_fast, gw_fast / "tls")
            os.chmod(gw_fast / "tls" / "key.pem", 0o644)

            rec_fast = tls_gateway.recover_pending_tls_activation(gw_fast)
            self.assertEqual(rec_fast, {"recovered": True, "action": "rolled_back"})
            self.assertFalse(pending_fast.exists())
            self.assertEqual((gw_fast / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual(stat.S_IMODE((gw_fast / "tls" / "key.pem").lstat().st_mode), 0o600)

            # 3. Unrepairable mode failure preserves pending journal and refuses TLS_RECOVERY_FAILED.
            gw_fail = self.root / "gw-rbm-fail"
            ov_fail = gw_fail / "deploy-local.compose.yml"
            tmp_fail = self.root / "tmp-rbm-fail.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_fail, gw_fail,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_fail, gw_fail,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=ov_fail,
            )
            pending_fail = gw_fail / tls_gateway._PENDING_ACTIVATION_NAME
            prev_fail = Path(json.loads(pending_fail.read_text(encoding="utf-8"))["previous_dir"])
            prev_key_ino = (prev_fail / "key.pem").stat().st_ino
            os.chmod(prev_fail / "key.pem", 0o644)
            real_fchmod = os.fchmod

            def fail_key_fchmod(fd, mode):
                if os.stat(fd).st_ino == prev_key_ino:
                    raise OSError("cannot fchmod")
                return real_fchmod(fd, mode)

            with unittest.mock.patch("os.fchmod", side_effect=fail_key_fchmod):
                with self.assertRaises(tls_gateway.sm.Refusal) as fail_err:
                    tls_gateway.recover_pending_tls_activation(gw_fail)
            self.assertEqual(fail_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertTrue(pending_fail.is_file())

            # 4a. Wizard restore_tls_backup normalizes permissive backup key.pem (0644) to 0600 on restore & skip.
            gw_wbak = self.root / "gw-rbm-wbak"
            (gw_wbak / "tls").mkdir(parents=True, mode=0o700)
            (gw_wbak / "tls" / "server.crt").write_bytes(b"CERT-NEW")
            (gw_wbak / "tls" / "key.pem").write_bytes(b"KEY-NEW")
            os.chmod(gw_wbak / "tls" / "server.crt", 0o644)
            os.chmod(gw_wbak / "tls" / "key.pem", 0o600)
            bak_perm = self.root / "bak-wbak-0644"
            bak_perm.mkdir(mode=0o700)
            (bak_perm / "server.crt").write_bytes(b"CERT-OLD")
            (bak_perm / "key.pem").write_bytes(b"KEY-OLD")
            os.chmod(bak_perm / "server.crt", 0o644)
            os.chmod(bak_perm / "key.pem", 0o644)

            rep_wbak = tls_gateway.restore_tls_backup(gw_wbak, "TLS_PRESENT", bak_perm)
            self.assertEqual(rep_wbak, {"status": "restored"})
            self.assertEqual((gw_wbak / "tls" / "server.crt").read_bytes(), b"CERT-OLD")
            self.assertEqual((gw_wbak / "tls" / "key.pem").read_bytes(), b"KEY-OLD")
            self.assertEqual(stat.S_IMODE((gw_wbak / "tls" / "key.pem").lstat().st_mode), 0o600)

            # Matching bytes with live key.pem at 0644 must NOT skip; it repairs live key.pem back to 0600.
            os.chmod(gw_wbak / "tls" / "key.pem", 0o644)
            rep_repair = tls_gateway.restore_tls_backup(gw_wbak, "TLS_PRESENT", bak_perm)
            self.assertEqual(rep_repair, {"status": "restored"})
            self.assertEqual(stat.S_IMODE((gw_wbak / "tls" / "key.pem").lstat().st_mode), 0o600)

            # 4b. Restart recovery of a restore_backup journal with 0644 recorded in backup_files repairs to 0600.
            gw_wrec = self.root / "gw-rbm-wrec"
            (gw_wrec / "tls").mkdir(parents=True, mode=0o700)
            (gw_wrec / "tls" / "server.crt").write_bytes(b"CERT-BAD")
            (gw_wrec / "tls" / "key.pem").write_bytes(b"KEY-BAD")
            os.chmod(gw_wrec / "tls" / "server.crt", 0o644)
            os.chmod(gw_wrec / "tls" / "key.pem", 0o644)
            (gw_wrec / tls_gateway._PENDING_ACTIVATION_NAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "kind": "restore_backup",
                        "action": "TLS_PRESENT",
                        "tls_dir": str(gw_wrec / "tls"),
                        "staged_dir": None,
                        "failed_dir": None,
                        "expected_tls_digests": {
                            "server.crt": tls_gateway.hashlib.sha256(b"CERT-OLD").hexdigest(),
                            "key.pem": tls_gateway.hashlib.sha256(b"KEY-OLD").hexdigest(),
                        },
                        "backup_files": {
                            "server.crt": [base64.b64encode(b"CERT-OLD").decode("ascii"), 0o644],
                            "key.pem": [base64.b64encode(b"KEY-OLD").decode("ascii"), 0o644],
                        },
                    },
                    sort_keys=True,
                ) + "\n",
                encoding="utf-8",
            )
            rec_w = tls_gateway.recover_pending_tls_activation(gw_wrec)
            self.assertEqual(rec_w, {"recovered": True, "action": "restored_backup"})
            self.assertEqual((gw_wrec / "tls" / "key.pem").read_bytes(), b"KEY-OLD")
            self.assertEqual(stat.S_IMODE((gw_wrec / "tls" / "key.pem").lstat().st_mode), 0o600)

            # 4c. Wizard dl07_backup_publication + dl07_restore_publication normalizes 0644 tls/key.pem to 0600.
            wiz_root = self.root / "gw-wiz-0644"
            wiz_gw = wiz_root / "secrets"
            wiz_gw.mkdir(parents=True, mode=0o700)
            (wiz_gw / "tls").mkdir(mode=0o700)
            (wiz_gw / "tls" / "server.crt").write_bytes(b"CERT-WIZ")
            (wiz_gw / "tls" / "key.pem").write_bytes(b"KEY-WIZ")
            os.chmod(wiz_gw / "tls" / "server.crt", 0o644)
            os.chmod(wiz_gw / "tls" / "key.pem", 0o644)
            (wiz_gw / ".generation.json").write_text('{"generation":1}\n', encoding="utf-8")
            os.chmod(wiz_gw / ".generation.json", 0o600)
            for fname in (
                "deploy-local.compose.yml", "dlwb-override.yml", "gateway.json", "scope-labels.yml",
                "rustfs-secret", "admin-token", "auth-secret", "collab-token", "mail-token", "push-token",
            ):
                fp = wiz_gw / fname
                fp.write_text("dummy\n", encoding="utf-8")
                os.chmod(fp, 0o600)
            (wiz_gw / "private").mkdir(mode=0o700)
            (wiz_gw / "private" / "ENTERPRISE_OTP_HMAC_KEY").write_bytes(b"otp-key")
            os.chmod(wiz_gw / "private" / "ENTERPRISE_OTP_HMAC_KEY", 0o600)
            wiz_tmp = self.root / "wiz-0644-tmp"
            wiz_tmp.mkdir(mode=0o700)
            wiz_script = f"""
set -euo pipefail
source "{DEPLOY}"
GATEWAY_DIR="{wiz_gw}"
STATE_DIR="{wiz_root}"
DEPLOY_DIR="{wiz_root}"
TMP_DIR="{wiz_tmp}"
TUI_LOG="{wiz_tmp}/tui.log"; : >"$TUI_LOG"
OVERRIDE_FILE="{wiz_gw}/deploy-local.compose.yml"
FINAL_COMPOSE_FILE=""
dl07_backup_publication
python3 -I -B -c 'import os,stat,sys; assert stat.S_IMODE(os.lstat(sys.argv[1]).st_mode) == 0o600' "$DL07_BACKUP_DIR/tls/key.pem"
printf 'MUTATED-CERT' >"$GATEWAY_DIR/tls/server.crt"
printf 'MUTATED-KEY' >"$GATEWAY_DIR/tls/key.pem"
chmod 644 "$GATEWAY_DIR/tls/key.pem"
dl07_restore_publication
"""
            wiz_env = {k: v for k, v in os.environ.items() if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")}
            wiz_env.update({"TMPDIR": str(self.root), "HOME": str(self.root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})
            wiz_proc = subprocess.run(["bash", "-c", wiz_script], env=wiz_env, capture_output=True, text=True, timeout=60)
            self.assertEqual(wiz_proc.returncode, 0, wiz_proc.stderr + wiz_proc.stdout)
            self.assertEqual((wiz_gw / "tls" / "server.crt").read_bytes(), b"CERT-WIZ")
            self.assertEqual((wiz_gw / "tls" / "key.pem").read_bytes(), b"KEY-WIZ")
            self.assertEqual(stat.S_IMODE((wiz_gw / "tls" / "key.pem").lstat().st_mode), 0o600)

    def test_dl29_stage_parent_and_empty_capath_and_nofollow_reads(self):
        # P2-1: custom_preflight(stage_parent=gw_dir) stages validation temp dir inside gw_dir, not shared TMPDIR.
        gw_dir = self.root / "gw-p21"
        gw_dir.mkdir(mode=0o700)
        seen_stage_dirs = []
        real_tmp = tls_gateway.tempfile.TemporaryDirectory

        class SpyTempDir:
            def __init__(self, *args, **kwargs):
                self._inner = real_tmp(*args, **kwargs)
                seen_stage_dirs.append(Path(self._inner.name))

            def __enter__(self):
                return self._inner.__enter__()

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        with unittest.mock.patch.object(tls_gateway.tempfile, "TemporaryDirectory", side_effect=SpyTempDir):
            res = tls_gateway.custom_preflight(
                self.cert, self.key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert, stage_parent=gw_dir
            )
        try:
            self.assertTrue(seen_stage_dirs)
            for sd in seen_stage_dirs:
                if sd.name.startswith(".tls-stage-"):
                    self.assertEqual(sd.parent.resolve(), gw_dir.resolve())
            self.assertEqual(Path(res["staged_dir"]).parent.resolve(), gw_dir.resolve())
        finally:
            tls_gateway._release_staged_dir(res["staged_dir"])
        self.assertEqual(list(gw_dir.glob(".tls-stage-*")), [])

        # P2-2: when OpenSSL lacks -no-CApath/-no-CAstore, chain=provided passes -CApath <empty_dir>.
        seen_verify = []
        real_run = tls_gateway.subprocess.run

        def spy_run(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and len(argv) >= 2 and argv[1] == "verify":
                seen_verify.append(list(argv))
            return real_run(argv, *args, **kwargs)

        with unittest.mock.patch.object(tls_gateway, "_exclusive_cafile_flags", return_value=[]):
            with unittest.mock.patch.object(tls_gateway.subprocess, "run", side_effect=spy_run):
                res_capath = tls_gateway.custom_preflight(
                    self.cert, self.key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert, stage_parent=gw_dir
                )
                tls_gateway._release_staged_dir(res_capath["staged_dir"])
        self.assertEqual(len(seen_verify), 1)
        self.assertIn("-CApath", seen_verify[0])
        self.assertIn("-CAfile", seen_verify[0])

        # P2-3: cert and CA reads use O_NOFOLLOW + fstat(S_ISREG), refusing symlinks swapped after _require_regular_file.
        real_req = tls_gateway._require_regular_file
        sym_cert = self.root / "sym-swap.crt"
        sym_cert.symlink_to(self.cert)

        def swap_cert_check(path, code):
            if Path(path) == sym_cert:
                return Path(path)
            return real_req(path, code)

        with unittest.mock.patch.object(tls_gateway, "_require_regular_file", side_effect=swap_cert_check):
            with self.assertRaises(sm.Refusal) as sym_err:
                tls_gateway.custom_preflight(sym_cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        self.assertEqual(sym_err.exception.code, "TLS_FILE_UNREADABLE")

    def test_dl29_deferred_commit_rejects_missing_or_tampered_gateway_bind_files(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-gw-bind.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "gwb-a.key"
        cert_a = self.root / "gwb-a.crt"
        key_b = self.root / "gwb-b.key"
        cert_b = self.root / "gwb-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            synced_dirs = []
            real_sync_dir = tls_gateway.sm.sync_dir

            def spy_sync_dir(path):
                synced_dirs.append(Path(path).resolve())
                return real_sync_dir(path)

            for scenario in ("missing_default_conf", "tampered_default_conf"):
                for mode in ("finalize", "recover"):
                    with self.subTest(scenario=scenario, mode=mode):
                        gw_dir = self.root / f"gw-bind-{scenario}-{mode}"
                        override_file = gw_dir / "deploy-local.compose.yml"
                        tmp_overlay = self.root / f"tmp-bind-{scenario}-{mode}.json"
                        tls_gateway.custom_gateway_overlay(
                            effective_path, override_file, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_a, key_file=key_a,
                        )
                        overlay_a = override_file.read_bytes()

                        synced_dirs.clear()
                        with unittest.mock.patch.object(tls_gateway.sm, "sync_dir", side_effect=spy_sync_dir):
                            tls_gateway.custom_gateway_overlay(
                                effective_path, tmp_overlay, gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_b, key_file=key_b,
                                defer_finalize=True, durable_dest=override_file,
                            )
                        doc_b = json.loads(tmp_overlay.read_text(encoding="utf-8"))
                        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                        pending_doc = json.loads(pending.read_text(encoding="utf-8"))
                        gw_rel_b = Path(pending_doc["gateway_release_dir"]).resolve()
                        self.assertIn(gw_rel_b, synced_dirs)
                        self.assertIn("default.conf", pending_doc["expected_gateway_digests"])

                        override_file.write_text(json.dumps(doc_b, indent=2) + "\n", encoding="utf-8")
                        os.chmod(override_file, 0o600)

                        conf_mount = next(
                            v for v in doc_b["services"]["nginx"]["volumes"]
                            if v.get("target") == "/etc/nginx/conf.d/default.conf"
                        )
                        conf_source = Path(conf_mount["source"])
                        if scenario == "missing_default_conf":
                            conf_source.unlink()
                        else:
                            conf_source.write_text("server { listen 1; }\n", encoding="utf-8")

                        if mode == "finalize":
                            with self.assertRaises(tls_gateway.sm.Refusal) as fin_err:
                                tls_gateway.finalize_tls_activation(gw_dir, override_file)
                            self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_FAILED")
                            self.assertTrue(pending.is_file())
                        else:
                            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                            self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
                            self.assertFalse(pending.exists())
                            self.assertEqual(override_file.read_bytes(), overlay_a)
                            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())

    def test_dl29_concurrent_recovery_sweep_preserves_both_preflight_stages(self):
        import errno

        gw_dir = self.root / "concurrent-sweep-gw"
        gw_dir.mkdir(mode=0o700)
        eff_path = self.root / "concurrent-sweep-effective.json"
        eff_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        key_b = self.root / "sweep-conc-b.key"
        cert_b = self.root / "sweep-conc-b.crt"
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            # Stage 1: pause publisher B inside _validate_staged_material right after .tls-stage-* marker write.
            stage1_entered = threading.Event()
            stage1_resume = threading.Event()
            b_tid_1 = [None]
            observed_stage1 = []
            real_validate = tls_gateway._validate_staged_material

            def gated_validate(stage_dir, *args, **kwargs):
                if threading.get_ident() == b_tid_1[0]:
                    observed_stage1.append(Path(stage_dir))
                    stage1_entered.set()
                    if not stage1_resume.wait(timeout=30):
                        raise TimeoutError("timed out waiting at stage 1 barrier")
                return real_validate(stage_dir, *args, **kwargs)

            res_1 = {}
            err_1 = {}

            def run_b_stage1():
                b_tid_1[0] = threading.get_ident()
                try:
                    res_1["b"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path),
                        str(self.root / "sweep-conc-1.json"),
                        str(gw_dir),
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=str(cert_b),
                        key_file=str(key_b),
                    )
                except BaseException as exc:
                    err_1["b"] = exc

            with unittest.mock.patch.object(tls_gateway, "_validate_staged_material", side_effect=gated_validate):
                t1 = threading.Thread(target=run_b_stage1)
                t1.start()
                self.assertTrue(stage1_entered.wait(timeout=30))
                try:
                    self.assertEqual(len(observed_stage1), 1)
                    self.assertTrue((observed_stage1[0] / tls_gateway._STAGING_MARKER_NAME).is_file())
                    rec_1 = tls_gateway.recover_pending_tls_activation(gw_dir)
                    self.assertEqual(rec_1, {"recovered": False})
                    self.assertTrue(observed_stage1[0].is_dir())
                finally:
                    stage1_resume.set()
                t1.join(timeout=30)

            self.assertFalse(err_1, err_1)
            self.assertEqual(res_1["b"]["mode"], "custom")
            self.assertEqual(list(gw_dir.glob(".tls-stage-*")), [])
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

            # Stage 2: pause publisher B after dl29-validated-* marker write, before _tls_operation_locks.
            stage2_entered = threading.Event()
            stage2_resume = threading.Event()
            b_tid_2 = [None]
            real_lock = tls_gateway._tls_operation_locks

            def gated_lock(gateway_dir, **kwargs):
                if threading.get_ident() == b_tid_2[0]:
                    stage2_entered.set()
                    if not stage2_resume.wait(timeout=30):
                        raise TimeoutError("timed out waiting at stage 2 barrier")
                return real_lock(gateway_dir, **kwargs)

            res_2 = {}
            err_2 = {}

            def run_b_stage2():
                b_tid_2[0] = threading.get_ident()
                try:
                    res_2["b"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path),
                        str(self.root / "sweep-conc-2.json"),
                        str(gw_dir),
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=str(cert_b),
                        key_file=str(key_b),
                    )
                except BaseException as exc:
                    err_2["b"] = exc

            with unittest.mock.patch.object(tls_gateway, "_tls_operation_locks", side_effect=gated_lock):
                t2 = threading.Thread(target=run_b_stage2)
                t2.start()
                self.assertTrue(stage2_entered.wait(timeout=30))
                try:
                    validated_dirs = list(gw_dir.glob("dl29-validated-*"))
                    self.assertEqual(len(validated_dirs), 1)
                    rec_2 = tls_gateway.recover_pending_tls_activation(gw_dir)
                    self.assertEqual(rec_2, {"recovered": False})
                    self.assertTrue(validated_dirs[0].is_dir())
                finally:
                    stage2_resume.set()
                t2.join(timeout=30)

            self.assertFalse(err_2, err_2)
            self.assertEqual(res_2["b"]["mode"], "custom")
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

            # Locking errors on either preflight stage must abort cleanly instead of continuing unlocked.
            with unittest.mock.patch.object(
                tls_gateway.fcntl, "flock", side_effect=OSError(errno.EIO, "simulated dir lock failure")
            ):
                with self.assertRaises(tls_gateway.sm.Refusal) as lock_err1:
                    tls_gateway.custom_preflight(
                        cert_b, key_b, "192.0.2.10", domain="gateway.example.test",
                        ca_file=self.ca_cert, stage_parent=gw_dir,
                    )
                self.assertEqual(lock_err1.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual(list(gw_dir.glob(".tls-stage-*")), [])

            real_acquire = tls_gateway._acquire_staging_dir_lock

            def fail_second_stage_lock(stage_dir):
                if Path(stage_dir).name.startswith("dl29-validated-"):
                    raise tls_gateway.sm.Refusal("TLS_GATEWAY_BUSY")
                return real_acquire(stage_dir)

            with unittest.mock.patch.object(
                tls_gateway, "_acquire_staging_dir_lock", side_effect=fail_second_stage_lock
            ):
                with self.assertRaises(tls_gateway.sm.Refusal) as lock_err2:
                    tls_gateway.custom_preflight(
                        cert_b, key_b, "192.0.2.10", domain="gateway.example.test",
                        ca_file=self.ca_cert, stage_parent=gw_dir,
                    )
                self.assertEqual(lock_err2.exception.code, "TLS_GATEWAY_BUSY")
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

    def test_dl29_private_key_must_be_single_unencrypted_pem(self):
        model = self._effective_overlay_model()
        eff_path = self.root / "effective-key-fmt.json"
        eff_path.write_text(json.dumps(model), encoding="utf-8")

        gw_key = self.root / "gw-fmt.key"
        gw_cert = self.root / "gw-fmt.crt"
        self._issue_leaf(
            gw_key, gw_cert, "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key, ca_cert=self.ca_cert,
        )

        def make_bad_variants(base_key, tag):
            der_key = self.root / f"{tag}.der"
            _openssl("pkey", "-in", str(base_key), "-outform", "DER", "-out", str(der_key))
            os.chmod(der_key, 0o600)

            enc_empty_key = self.root / f"{tag}-enc-empty.pem"
            _openssl(
                "pkcs8", "-topk8", "-in", str(base_key),
                "-v2", "aes-256-cbc", "-passout", "pass:", "-out", str(enc_empty_key),
            )
            os.chmod(enc_empty_key, 0o600)

            legacy_enc_key = self.root / f"{tag}-legacy-enc.pem"
            legacy_enc_key.write_text(
                "-----BEGIN RSA PRIVATE KEY-----\n"
                "Proc-Type: 4,ENCRYPTED\n"
                "DEK-Info: AES-256-CBC,00112233445566778899AABBCCDDEEFF\n\n"
                + base64.encodebytes(b"not-unencrypted").decode("ascii")
                + "-----END RSA PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            os.chmod(legacy_enc_key, 0o600)

            multi_block_key = self.root / f"{tag}-multi-block.pem"
            multi_block_key.write_bytes(self.cert.read_bytes() + base_key.read_bytes())
            os.chmod(multi_block_key, 0o600)

            bad_pem_key = self.root / f"{tag}-bad-pem.pem"
            bad_pem_key.write_text(
                "-----BEGIN PRIVATE KEY-----\n!not-valid-base64!\n-----END PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            os.chmod(bad_pem_key, 0o600)
            return [der_key, enc_empty_key, legacy_enc_key, multi_block_key, bad_pem_key]

        preflight_bad_keys = make_bad_variants(self.key, "server")
        gateway_bad_keys = make_bad_variants(gw_key, "gw-fmt")

        pkcs8_key = self.root / "server-pkcs8.pem"
        _openssl("pkcs8", "-topk8", "-nocrypt", "-in", str(self.key), "-out", str(pkcs8_key))
        os.chmod(pkcs8_key, 0o600)

        with _system_trust(self.ca_cert):
            for idx, (pre_bad_key, gw_bad_key) in enumerate(zip(preflight_bad_keys, gateway_bad_keys)):
                with self.subTest(bad_key=pre_bad_key.name):
                    with self.assertRaises(sm.Refusal) as pre_err:
                        tls_gateway.custom_preflight(
                            self.cert, pre_bad_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
                        )
                    self.assertEqual(pre_err.exception.code, "TLS_KEY_INVALID")

                    gw_dir = self.root / f"gw-bad-key-{idx}"
                    ov_path = self.root / f"ov-bad-key-{idx}.json"
                    with self.assertRaises(sm.Refusal) as ov_err:
                        tls_gateway.custom_gateway_overlay(
                            eff_path, ov_path, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=gw_cert, key_file=gw_bad_key, ca_file=self.ca_cert,
                        )
                    self.assertEqual(ov_err.exception.code, "TLS_KEY_INVALID")
                    self.assertFalse((gw_dir / "tls").exists())
                    self.assertFalse((gw_dir / "tls-releases").exists())
                    self.assertFalse(ov_path.exists())

            # Unencrypted PKCS#8 PRIVATE KEY PEM succeeds cleanly.
            ok_res = tls_gateway.custom_preflight(
                self.cert, pkcs8_key, "127.0.0.1", "gateway.example.test", ca_file=self.ca_cert
            )
            try:
                self.assertEqual(ok_res["mode"], "custom")
                self.assertEqual(ok_res["chain"], "provided")
            finally:
                tls_gateway._release_staged_dir(ok_res["staged_dir"])

    def test_dl29_publish_refuses_tampered_staged_material_and_keeps_active_cert(self):
        gateway_dir = self.root / "gateway-staged-tamper"
        initial_res = tls_gateway.custom_preflight(
            self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert
        )
        initial_pub = tls_gateway.publish_custom_material(gateway_dir, initial_res)
        active_cert_bytes = Path(initial_pub["cert_file"]).read_bytes()
        active_key_bytes = Path(initial_pub["key_file"]).read_bytes()
        initial_rel = Path(initial_pub["release_dir"])

        second_key = self.root / "second-127.key"
        second_cert = self.root / "second-127.crt"
        self._issue_leaf(
            second_key, second_cert, "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        result = tls_gateway.custom_preflight(
            second_cert, second_key, "127.0.0.1", ca_file=self.ca_cert
        )
        try:
            replacement_key = self.root / "tamper-192.key"
            replacement_cert = self.root / "tamper-192.crt"
            self._issue_leaf(
                replacement_key,
                replacement_cert,
                "IP:192.0.2.10",
                ca_key=self.ca_key,
                ca_cert=self.ca_cert,
            )
            Path(result["staged_cert_file"]).write_bytes(replacement_cert.read_bytes())
            Path(result["staged_key_file"]).write_bytes(replacement_key.read_bytes())
            os.chmod(result["staged_key_file"], 0o600)

            with self.assertRaises(sm.Refusal) as caught:
                tls_gateway.publish_custom_material(gateway_dir, result)
            self.assertEqual(caught.exception.code, "TLS_PREFLIGHT_MISMATCH")
        finally:
            tls_gateway._release_staged_dir(result["staged_dir"])

        self.assertEqual((gateway_dir / "tls" / "server.crt").read_bytes(), active_cert_bytes)
        self.assertEqual((gateway_dir / "tls" / "key.pem").read_bytes(), active_key_bytes)
        self.assertEqual(
            sorted((gateway_dir / "tls-releases").glob("*/key.pem")),
            [initial_rel / "key.pem"],
        )

        # custom_gateway_overlay must also refuse when host inputs change after preflight digest binding.
        eff_path = self.root / "effective-expect-digest.json"
        eff_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        ov_path = self.root / "ov-expect-digest.json"
        gw_ov_dir = self.root / "gateway-expect-digest"
        with _system_trust(self.ca_cert):
            good_key = self.root / "exp-good.key"
            good_cert = self.root / "exp-good.crt"
            self._issue_leaf(
                good_key, good_cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
            )
            ok_ov = tls_gateway.custom_gateway_overlay(
                eff_path, ov_path, gw_ov_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=good_cert, key_file=good_key, ca_file=self.ca_cert,
            )
            ok_rel = Path(ok_ov["published"]["release_dir"])
            pre_bind = tls_gateway.custom_preflight(
                good_cert, good_key, "192.0.2.10", "gateway.example.test", ca_file=self.ca_cert
            )
            try:
                digests = pre_bind["staged_digests"]
            finally:
                tls_gateway._release_staged_dir(pre_bind["staged_dir"])

            swapped_key = self.root / "exp-swap.key"
            swapped_cert = self.root / "exp-swap.crt"
            self._issue_leaf(
                swapped_key, swapped_cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
            )
            with self.assertRaises(sm.Refusal) as ov_err:
                tls_gateway.custom_gateway_overlay(
                    eff_path, ov_path, gw_ov_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=swapped_cert, key_file=swapped_key, ca_file=self.ca_cert,
                    expected_cert_sha256=digests["server.crt"],
                    expected_key_sha256=digests["key.pem"],
                    expected_ca_sha256=digests["ca.crt"],
                )
            self.assertEqual(ov_err.exception.code, "TLS_PREFLIGHT_MISMATCH")
            self.assertEqual((gw_ov_dir / "tls" / "server.crt").read_bytes(), good_cert.read_bytes())
            self.assertEqual(
                sorted((gw_ov_dir / "tls-releases").glob("*/key.pem")),
                [ok_rel / "key.pem"],
            )

        # Resolved ca Path is emitted in advisory mounts even when ca_file was passed relative.
        saved_cwd = os.getcwd()
        try:
            os.chdir(self.root)
            rel_pre = tls_gateway.custom_preflight(
                self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert.name
            )
            try:
                self.assertEqual(
                    rel_pre["mounts"][-1],
                    f"{self.ca_cert.resolve()}:/etc/mega-tls/ca.crt:ro",
                )
            finally:
                tls_gateway._release_staged_dir(rel_pre["staged_dir"])
        finally:
            os.chdir(saved_cwd)

    def test_dl29_first_install_holds_canonical_install_lock_before_gateway_lock(self):
        import fcntl

        eff_path = self.root / "effective-first-lock.json"
        eff_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        key_b = self.root / "first-lock-b.key"
        cert_b = self.root / "first-lock-b.crt"
        self._issue_leaf(
            key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test",
            ca_key=self.ca_key, ca_cert=self.ca_cert,
        )

        with _system_trust(self.ca_cert):
            # 1. If main thread takes gw_dir/install.lock before B enters _tls_operation_locks, B refuses TLS_GATEWAY_BUSY.
            gw_busy = self.root / "fresh-lock-busy"
            ov_busy = self.root / "fresh-lock-busy.json"
            b_entered = threading.Event()
            b_release = threading.Event()
            b_tid = [None]
            real_op_locks = tls_gateway._tls_operation_locks
            errors_busy = {}
            results_busy = {}

            def gated_op_locks(gateway_dir, **kwargs):
                if threading.get_ident() == b_tid[0]:
                    b_entered.set()
                    if not b_release.wait(timeout=30):
                        raise TimeoutError("timed out waiting for main thread lock")
                return real_op_locks(gateway_dir, **kwargs)

            def run_b_busy():
                b_tid[0] = threading.get_ident()
                try:
                    results_busy["b"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path), str(ov_busy), str(gw_busy),
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=str(cert_b), key_file=str(key_b),
                    )
                except BaseException as exc:
                    errors_busy["b"] = exc

            lock_fd = None
            with unittest.mock.patch.object(tls_gateway, "_tls_operation_locks", side_effect=gated_op_locks):
                t_b = threading.Thread(target=run_b_busy)
                t_b.start()
                self.assertTrue(b_entered.wait(timeout=30))
                try:
                    gw_busy.mkdir(mode=0o700, exist_ok=True)
                    lock_fd = os.open(gw_busy / "install.lock", os.O_CREAT | os.O_RDWR, 0o600)
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    b_release.set()
                try:
                    t_b.join(timeout=30)
                finally:
                    if lock_fd is not None:
                        os.close(lock_fd)

            self.assertNotIn("b", results_busy)
            self.assertIsInstance(errors_busy.get("b"), tls_gateway.sm.Refusal)
            self.assertEqual(errors_busy["b"].code, "TLS_GATEWAY_BUSY")
            self.assertFalse(ov_busy.exists())
            self.assertFalse((gw_busy / "tls").exists())
            self.assertFalse((gw_busy / "tls-releases").exists())

            # 2. On first install with no pre-existing install.lock, B creates and holds gw_dir/install.lock
            #    (0600, LOCK_EX) BEFORE entering _tls_gateway_lock.
            gw_order = self.root / "fresh-lock-order"
            ov_order = self.root / "fresh-lock-order.json"
            order_entered = threading.Event()
            order_release = threading.Event()
            order_tid = [None]
            real_gw_lock = tls_gateway._tls_gateway_lock
            order_errors = {}
            order_results = {}

            def gated_gw_lock(gateway_dir):
                if threading.get_ident() == order_tid[0]:
                    order_entered.set()
                    if not order_release.wait(timeout=30):
                        raise TimeoutError("timed out waiting at _tls_gateway_lock")
                return real_gw_lock(gateway_dir)

            def run_b_order():
                order_tid[0] = threading.get_ident()
                try:
                    order_results["b"] = tls_gateway.custom_gateway_overlay(
                        str(eff_path), str(ov_order), str(gw_order),
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=str(cert_b), key_file=str(key_b),
                    )
                except BaseException as exc:
                    order_errors["b"] = exc

            with unittest.mock.patch.object(tls_gateway, "_tls_gateway_lock", side_effect=gated_gw_lock):
                t_ord = threading.Thread(target=run_b_order)
                t_ord.start()
                self.assertTrue(order_entered.wait(timeout=30))
                try:
                    canon_lock = gw_order / "install.lock"
                    self.assertTrue(canon_lock.is_file())
                    self.assertFalse(canon_lock.is_symlink())
                    self.assertEqual(stat.S_IMODE(canon_lock.lstat().st_mode), 0o600)
                    probe_fd = os.open(canon_lock, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        with self.assertRaises(OSError) as flock_err:
                            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertIn(flock_err.exception.errno, (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK))
                    finally:
                        os.close(probe_fd)
                finally:
                    order_release.set()
                t_ord.join(timeout=30)

            self.assertFalse(order_errors, order_errors)
            self.assertEqual(order_results["b"]["mode"], "custom")
            self.assertTrue((gw_order / "tls" / "server.crt").is_file())

            # 3. Symlinked install.lock is rejected fail-closed by init-install-lock.
            sym_gw = self.root / "sym-install-lock-gw"
            sym_gw.mkdir(mode=0o700)
            target_file = self.root / "sym-lock-target"
            target_file.write_text("", encoding="utf-8")
            (sym_gw / "install.lock").symlink_to(target_file)
            with self.assertRaises(tls_gateway.sm.Refusal) as sym_err:
                tls_gateway.init_install_lock(sym_gw)
            self.assertEqual(sym_err.exception.code, "TLS_FILE_UNREADABLE")

    def test_dl29_stage_sibling_file_does_not_double_close_fd(self):
        target = self.root / "sibling-target.json"
        reused = {"fd": None, "path": None}
        real_fsync = tls_gateway._fsync_path

        def hook_fsync(path):
            if Path(path).name.startswith(".sibling-target.json."):
                fd_new, tmp_other = tempfile.mkstemp(prefix="reused-slot-", dir=str(self.root))
                reused["fd"] = fd_new
                reused["path"] = tmp_other
                raise OSError(errno.EIO, "simulated sync failure")
            return real_fsync(path)

        try:
            with unittest.mock.patch.object(tls_gateway, "_fsync_path", side_effect=hook_fsync):
                with self.assertRaises(OSError):
                    tls_gateway._stage_sibling_file(target, b'{"ok":true}\n', 0o600)
            self.assertIsNotNone(reused["fd"])
            st = os.stat(reused["fd"])
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(list(self.root.glob(".sibling-target.json.*")), [])
        finally:
            if reused["fd"] is not None:
                os.close(reused["fd"])
            if reused["path"] and os.path.lexists(reused["path"]):
                os.unlink(reused["path"])

    def test_dl29_gateway_mkdtemp_enospc_cleans_unpublished_release_key(self):
        model = self._effective_overlay_model()
        eff_path = self.root / "effective-enospc.json"
        eff_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "enospc-a.key"
        cert_a = self.root / "enospc-a.crt"
        key_b = self.root / "enospc-b.key"
        cert_b = self.root / "enospc-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-enospc"
        gw_json = self.root / "gw-enospc.json"
        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                eff_path, gw_json, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            rel_a = Path(res_a["published"]["release_dir"])
            real_mkdtemp = tempfile.mkdtemp

            def fail_gateway_mkdtemp(*args, **kwargs):
                if kwargs.get("prefix") == "gateway-":
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_mkdtemp(*args, **kwargs)

            with unittest.mock.patch.object(tls_gateway.tempfile, "mkdtemp", side_effect=fail_gateway_mkdtemp):
                with self.assertRaises(OSError) as caught:
                    tls_gateway.custom_gateway_overlay(
                        eff_path, gw_json, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                    )
            self.assertEqual(caught.exception.errno, errno.ENOSPC)
            self.assertEqual(
                sorted((gw_dir / "tls-releases").glob("*/key.pem")),
                [rel_a / "key.pem"],
            )
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            gw_a_dirs = list(gw_dir.glob("gateway-*"))
            self.assertEqual(len(gw_a_dirs), 1)
            self.assertIn(str(gw_a_dirs[0]), gw_json.read_text(encoding="utf-8"))
            self.assertEqual(list(gw_dir.glob(".tls-stage-*")), [])
            self.assertEqual(list(gw_dir.glob(".tls-next-*")), [])
            self.assertEqual(list(gw_dir.glob("dl29-validated-*")), [])

    def test_dl29_interrupted_rollback_recovery_removes_quarantine_and_preserves_siblings(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-rb-quarantine.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "rbq-a.key"
        cert_a = self.root / "rbq-a.crt"
        key_b = self.root / "rbq-b.key"
        cert_b = self.root / "rbq-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            # 1. Renewal rollback interrupted after releases_dir sync and before quarantine removal.
            gw_dir = self.root / "gw-rb-quarantine"
            dur_ov = gw_dir / "deploy-local.compose.yml"
            tmp_ov = self.root / "tmp-rb-quarantine.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, dur_ov, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            overlay_a_bytes = dur_ov.read_bytes()

            unrelated_failed = gw_dir / ".tls-failed-unrelated"
            unrelated_failed.mkdir(mode=0o700)
            (unrelated_failed / "key.pem").write_bytes(b"KEEP-UNRELATED-KEY")
            os.chmod(unrelated_failed / "key.pem", 0o600)
            unrelated_other = gw_dir / "unrelated-sibling"
            unrelated_other.mkdir(mode=0o700)
            (unrelated_other / "note.txt").write_bytes(b"KEEP-OTHER")

            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_ov, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_ov,
            )
            pending_path = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            pending_doc = json.loads(pending_path.read_text(encoding="utf-8"))
            quarantine_dir = Path(pending_doc["failed_dir"])
            self.assertEqual(quarantine_dir.parent.resolve(), gw_dir.resolve())
            self.assertTrue(quarantine_dir.name.startswith(".tls-failed-"))
            self.assertFalse(quarantine_dir.exists())

            crash_code = f"""
import os, shutil, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
gw_dir = Path({str(gw_dir)!r})
quarantine_dir = Path({str(quarantine_dir)!r})
releases_dir = gw_dir / "tls-releases"
saw_releases_sync = [False]
real_fsync = tls_gateway._fsync_path
real_rmtree = shutil.rmtree
def spy_fsync(path):
    res = real_fsync(path)
    if Path(path).resolve() == releases_dir.resolve():
        saw_releases_sync[0] = True
    return res
def crash_rmtree(target, *args, **kwargs):
    if Path(target).resolve() == quarantine_dir.resolve():
        assert saw_releases_sync[0], "expected releases_dir sync before quarantine removal"
        os._exit(96)
    return real_rmtree(target, *args, **kwargs)
tls_gateway._fsync_path = spy_fsync
shutil.rmtree = crash_rmtree
tls_gateway.recover_pending_tls_activation(gw_dir)
"""
            child_env = dict(os.environ, SSL_CERT_FILE=str(self.ca_cert), TMPDIR=str(self.root))
            crashed = subprocess.run(
                [sys.executable, "-I", "-B", "-c", crash_code],
                env=child_env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(crashed.returncode, 96, crashed.stderr)

            # After the second interruption: generation A is already restored in tls/,
            # the pending journal remains in rolling_back, and B's quarantine key still exists.
            self.assertTrue(pending_path.is_file())
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["phase"], "rolling_back")
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertTrue((quarantine_dir / "key.pem").is_file())
            self.assertEqual((quarantine_dir / "key.pem").read_bytes(), key_b.read_bytes())

            # On retry (fast path where A is already in tls/), recovery must remove quarantine_dir
            # and fsync gw_dir BEFORE unlinking the pending record and reporting rolled_back.
            events = []
            real_fsync = tls_gateway._fsync_path
            real_unlink = Path.unlink

            def trace_fsync(path):
                res = real_fsync(path)
                if Path(path).resolve() == gw_dir.resolve():
                    events.append(("fsync_root", quarantine_dir.exists(), pending_path.exists()))
                return res

            def trace_unlink(path_self, *args, **kwargs):
                if path_self == pending_path:
                    events.append(("unlink_pending", quarantine_dir.exists()))
                return real_unlink(path_self, *args, **kwargs)

            with unittest.mock.patch.object(tls_gateway, "_fsync_path", side_effect=trace_fsync):
                with unittest.mock.patch.object(Path, "unlink", autospec=True, side_effect=trace_unlink):
                    rec = tls_gateway.recover_pending_tls_activation(gw_dir)

            self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
            self.assertFalse(quarantine_dir.exists())
            self.assertFalse((quarantine_dir / "key.pem").exists())
            self.assertFalse(pending_path.exists())
            self.assertEqual(dur_ov.read_bytes(), overlay_a_bytes)
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertIn(("unlink_pending", False), events)
            unlink_idx = events.index(("unlink_pending", False))
            self.assertTrue(
                any(ev == ("fsync_root", False, True) for ev in events[:unlink_idx]),
                f"expected parent dir fsync after quarantine removal before pending unlink, got {events}",
            )

            # Unrelated sibling directories (even matching .tls-failed-*) are preserved untouched.
            self.assertEqual((unrelated_failed / "key.pem").read_bytes(), b"KEEP-UNRELATED-KEY")
            self.assertEqual((unrelated_other / "note.txt").read_bytes(), b"KEEP-OTHER")

            # Subsequent release prune succeeds and leaves zero B key material in tls-releases or quarantine.
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=dur_ov)
            self.assertEqual([p.name for p in gw_dir.glob(".tls-failed-*")], [".tls-failed-unrelated"])
            rel_keys = [p.read_bytes() for p in (gw_dir / "tls-releases").glob("*/key.pem")]
            self.assertEqual(len(rel_keys), 1)
            self.assertEqual(rel_keys[0], key_a.read_bytes())

            # 2. First-install (pre_exists=False) rollback interrupted before quarantine removal.
            gw_first = self.root / "gw-rb-first-q"
            dur_first = gw_first / "deploy-local.compose.yml"
            tmp_first = self.root / "tmp-rb-first-q.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_first, gw_first,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_first,
            )
            first_pending = gw_first / tls_gateway._PENDING_ACTIVATION_NAME
            first_q = Path(json.loads(first_pending.read_text(encoding="utf-8"))["failed_dir"])
            first_unrelated = gw_first / ".tls-failed-unrelated"
            first_unrelated.mkdir(mode=0o700)
            (first_unrelated / "keep.txt").write_bytes(b"KEEP-FIRST")

            real_rmtree = shutil.rmtree

            def crash_first_rmtree(target, *args, **kwargs):
                if Path(target).resolve() == first_q.resolve():
                    raise SystemExit(95)
                return real_rmtree(target, *args, **kwargs)

            with unittest.mock.patch("shutil.rmtree", side_effect=crash_first_rmtree):
                with self.assertRaises(SystemExit):
                    tls_gateway.recover_pending_tls_activation(gw_first)

            self.assertTrue(first_pending.is_file())
            self.assertFalse((gw_first / "tls").exists())
            self.assertTrue((first_q / "key.pem").is_file())

            rec_first = tls_gateway.recover_pending_tls_activation(gw_first)
            self.assertEqual(rec_first, {"recovered": True, "action": "rolled_back"})
            self.assertFalse(first_pending.exists())
            self.assertFalse(first_q.exists())
            self.assertEqual((first_unrelated / "keep.txt").read_bytes(), b"KEEP-FIRST")

            # 3. Missing or tampered failed_dir in activation pending journal refuses TLS_RECOVERY_JOURNAL_INVALID.
            for bad_mode in ("missing", "null", "tls_dir", "traversal"):
                with self.subTest(bad_mode=bad_mode):
                    gw_bad = self.root / f"gw-rb-badq-{bad_mode}"
                    dur_bad = gw_bad / "deploy-local.compose.yml"
                    tmp_bad = self.root / f"tmp-rb-badq-{bad_mode}.json"
                    res_bad = tls_gateway.custom_gateway_overlay(
                        effective_path, tmp_bad, gw_bad,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_b, key_file=key_b,
                        defer_finalize=True, durable_dest=dur_bad,
                    )
                    bad_pending = gw_bad / tls_gateway._PENDING_ACTIVATION_NAME
                    bad_doc = json.loads(bad_pending.read_text(encoding="utf-8"))
                    if bad_mode == "missing":
                        bad_doc.pop("failed_dir", None)
                    elif bad_mode == "null":
                        bad_doc["failed_dir"] = None
                    elif bad_mode == "tls_dir":
                        bad_doc["failed_dir"] = str(gw_bad / "tls")
                    else:
                        bad_doc["failed_dir"] = f"{gw_bad}/../.tls-failed-bad"
                    bad_bytes = (json.dumps(bad_doc, sort_keys=True) + "\n").encode("utf-8")
                    bad_pending.write_bytes(bad_bytes)

                    with self.assertRaises(tls_gateway.sm.Refusal) as bad_rec_err:
                        tls_gateway.recover_pending_tls_activation(gw_bad)
                    self.assertEqual(bad_rec_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                    with self.assertRaises(tls_gateway.sm.Refusal) as bad_fin_err:
                        tls_gateway.finalize_tls_activation(gw_bad, dur_bad, tx_id=res_bad["tx_id"])
                    self.assertEqual(bad_fin_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")
                    self.assertEqual(bad_pending.read_bytes(), bad_bytes)
                    self.assertEqual((gw_bad / "tls" / "key.pem").read_bytes(), key_b.read_bytes())

    def test_dl29_deferred_aliased_durable_dest_rejected_pre_publication_and_in_journal(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-alias-durable.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "alias-a.key"
        cert_a = self.root / "alias-a.crt"
        key_b = self.root / "alias-b.key"
        cert_b = self.root / "alias-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            # 1. Pre-publication rejection when durable_dest aliases dest (exact, symlinked parent, or normalized).
            real_stage = self.root / "alias-pre-real"
            real_stage.mkdir(mode=0o700)
            sym_stage = self.root / "alias-pre-sym"
            sym_stage.symlink_to(real_stage)
            dest_pre = real_stage / "gateway.json"
            for idx, bad_durable in enumerate((dest_pre, sym_stage / "gateway.json", real_stage / "." / "gateway.json")):
                gw_pre = self.root / f"gw-alias-pre-{idx}"
                with self.subTest(pre_alias_idx=idx):
                    with self.assertRaises(sm.Refusal) as pre_err:
                        tls_gateway.custom_gateway_overlay(
                            effective_path,
                            dest_pre,
                            gw_pre,
                            "192.0.2.10",
                            "gateway.example.test",
                            "8443",
                            "9443",
                            "10443",
                            cert_file=cert_a,
                            key_file=key_a,
                            defer_finalize=True,
                            durable_dest=bad_durable,
                        )
                    self.assertEqual(pre_err.exception.code, "TLS_ARGUMENT_INVALID")
                    self.assertFalse(gw_pre.exists())
                    self.assertFalse(dest_pre.exists())

            # 2. Pending journal rejection when durable_dest_path aliases dest_path on upgrade fixture.
            for alias_mode in ("exact", "realpath_variant"):
                with self.subTest(alias_mode=alias_mode):
                    gw_dir = self.root / f"gw-alias-jrn-{alias_mode}"
                    dur_dir = self.root / f"dur-alias-jrn-{alias_mode}"
                    dur_dir.mkdir(mode=0o700)
                    durable_file = dur_dir / "deploy-local.compose.yml"
                    tls_gateway.custom_gateway_overlay(
                        effective_path,
                        durable_file,
                        gw_dir,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=cert_a,
                        key_file=key_a,
                    )
                    prior_durable_bytes = durable_file.read_bytes()

                    tmp_dir = self.root / f"tmp-alias-jrn-{alias_mode}"
                    tmp_dir.mkdir(mode=0o700)
                    tmp_overlay = tmp_dir / "gateway.json"
                    tls_gateway.custom_gateway_overlay(
                        effective_path,
                        tmp_overlay,
                        gw_dir,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=cert_b,
                        key_file=key_b,
                        defer_finalize=True,
                        durable_dest=durable_file,
                    )
                    tmp_overlay_bytes = tmp_overlay.read_bytes()

                    pending_path = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                    rec = json.loads(pending_path.read_text(encoding="utf-8"))
                    if alias_mode == "exact":
                        rec["durable_dest_path"] = rec["dest_path"]
                    else:
                        rec["durable_dest_path"] = str(Path(rec["dest_path"]).resolve())
                    pending_bytes = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
                    pending_path.write_bytes(pending_bytes)

                    tls_snap_before = tls_gateway._tls_snapshot(gw_dir / "tls")
                    rels_before = sorted(p.name for p in (gw_dir / "tls-releases").iterdir())

                    with self.assertRaises(sm.Refusal) as rec_err:
                        tls_gateway.recover_pending_tls_activation(gw_dir)
                    self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")

                    with self.assertRaises(sm.Refusal) as fin_err:
                        tls_gateway.finalize_tls_activation(gw_dir, tmp_overlay)
                    self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_JOURNAL_INVALID")

                    self.assertEqual(pending_path.read_bytes(), pending_bytes)
                    self.assertEqual(tmp_overlay.read_bytes(), tmp_overlay_bytes)
                    self.assertEqual(durable_file.read_bytes(), prior_durable_bytes)
                    self.assertEqual(tls_gateway._tls_snapshot(gw_dir / "tls"), tls_snap_before)
                    self.assertEqual(sorted(p.name for p in (gw_dir / "tls-releases").iterdir()), rels_before)

            # 3. Output path aliasing supplied cert, key, CA, or config inputs must be refused
            #    before creating any state (API & CLI, exact/symlink/hardlink) and under lock before replacement.
            alias_dir = self.root / "alias-inputs-dir"
            alias_dir.mkdir(mode=0o700)
            in_key = alias_dir / "gw.key"
            in_cert = alias_dir / "gw.crt"
            self._issue_leaf(
                in_key, in_cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
            )
            in_ca = alias_dir / "ca.crt"
            in_ca.write_bytes(Path(self.ca_cert).read_bytes())
            in_cfg = alias_dir / "effective.json"
            in_cfg.write_bytes(effective_path.read_bytes())

            sym_alias_key = alias_dir / "sym-gw.key"
            sym_alias_key.symlink_to(in_key)
            hard_alias_key = alias_dir / "hard-gw.key"
            os.link(in_key, hard_alias_key)

            originals = {
                in_key: in_key.read_bytes(),
                in_cert: in_cert.read_bytes(),
                in_ca: in_ca.read_bytes(),
                in_cfg: in_cfg.read_bytes(),
            }

            alias_cases = [
                ("dest_eq_key", in_key, False, None),
                ("dest_eq_cert", in_cert, False, None),
                ("dest_eq_ca", in_ca, False, None),
                ("dest_eq_cfg", in_cfg, False, None),
                ("dest_sym_key", sym_alias_key, False, None),
                ("dest_hard_key", hard_alias_key, False, None),
                ("durable_eq_key", alias_dir / "tmp-ok.json", True, in_key),
                ("durable_eq_cert", alias_dir / "tmp-ok2.json", True, in_cert),
                ("durable_hard_cfg", alias_dir / "tmp-ok3.json", True, in_cfg),
            ]
            for tag, out_dest, defer_flag, dur_dest in alias_cases:
                with self.subTest(alias_case=tag):
                    gw_in_alias = self.root / f"gw-in-alias-{tag}"
                    with self.assertRaises(sm.Refusal) as err:
                        tls_gateway.custom_gateway_overlay(
                            in_cfg,
                            out_dest,
                            gw_in_alias,
                            "192.0.2.10",
                            "gateway.example.test",
                            "8443",
                            "9443",
                            "10443",
                            cert_file=in_cert,
                            key_file=in_key,
                            ca_file=in_ca,
                            defer_finalize=defer_flag,
                            durable_dest=dur_dest,
                        )
                    self.assertEqual(err.exception.code, "TLS_ARGUMENT_INVALID")
                    self.assertFalse(gw_in_alias.exists())
                    for p_orig, b_orig in originals.items():
                        self.assertEqual(p_orig.read_bytes(), b_orig)

            # CLI direct custom-gateway passing gw_key as --dest must also refuse and preserve gw_key.
            gw_cli_alias = self.root / "gw-cli-in-alias"
            cli_alias = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"),
                    "custom-gateway",
                    "--config", str(in_cfg),
                    "--dest", str(in_key),
                    "--gateway-dir", str(gw_cli_alias),
                    "--bind", "192.0.2.10",
                    "--domain", "gateway.example.test",
                    "--webport", "8443",
                    "--gitport", "9443",
                    "--objport", "10443",
                    "--cert", str(in_cert),
                    "--key", str(in_key),
                    "--ca", str(in_ca),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(cli_alias.returncode, 2)
            self.assertEqual(json.loads(cli_alias.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
            self.assertFalse(gw_cli_alias.exists())
            self.assertEqual(in_key.read_bytes(), originals[in_key])

            # Under-lock recheck before os.replace rejects a concurrent hardlink swap onto gw_key.
            gw_race = self.root / "gw-alias-race"
            race_dest = alias_dir / "race-dest.json"
            real_activate = tls_gateway.activate_tls_release

            def swap_to_key_before_replace(*args, **kwargs):
                res = real_activate(*args, **kwargs)
                os.link(in_key, race_dest)
                return res

            with unittest.mock.patch.object(
                tls_gateway, "activate_tls_release", side_effect=swap_to_key_before_replace
            ):
                with self.assertRaises(sm.Refusal) as race_err:
                    tls_gateway.custom_gateway_overlay(
                        in_cfg,
                        race_dest,
                        gw_race,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=in_cert,
                        key_file=in_key,
                        ca_file=in_ca,
                    )
            self.assertEqual(race_err.exception.code, "TLS_ARGUMENT_INVALID")
            self.assertEqual(in_key.read_bytes(), originals[in_key])

    def test_dl29_extra_writable_tls_bind_refused_across_finalize_recover_and_prune(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-writable-extra.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "wextra-a.key"
        cert_a = self.root / "wextra-a.crt"
        key_b = self.root / "wextra-b.key"
        cert_b = self.root / "wextra-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        with _system_trust(self.ca_cert):
            for variant in ("dict_key_rw", "dict_dir_rw", "dict_tls_omit_ro", "short_key_no_ro", "short_gw_rw"):
                for mode in ("finalize", "recover"):
                    with self.subTest(variant=variant, mode=mode):
                        gw_dir = self.root / f"gw-wextra-{variant}-{mode}"
                        override_file = gw_dir / "deploy-local.compose.yml"
                        tmp_overlay = self.root / f"tmp-wextra-{variant}-{mode}.json"
                        tls_gateway.custom_gateway_overlay(
                            effective_path, override_file, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_a, key_file=key_a,
                        )
                        overlay_a = override_file.read_bytes()
                        tls_gateway.custom_gateway_overlay(
                            effective_path, tmp_overlay, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_b, key_file=key_b,
                            defer_finalize=True, durable_dest=override_file,
                        )
                        doc_b = json.loads(tmp_overlay.read_text(encoding="utf-8"))
                        key_source = next(
                            v["source"] for v in doc_b["services"]["nginx"]["volumes"]
                            if isinstance(v, dict) and v.get("target") == "/etc/mega-tls/key.pem"
                        )
                        if variant == "dict_key_rw":
                            extra_vol = {
                                "type": "bind",
                                "source": key_source,
                                "target": "/etc/mega-tls/extra.pem",
                                "read_only": False,
                            }
                        elif variant == "dict_dir_rw":
                            extra_vol = {
                                "type": "bind",
                                "source": str(Path(key_source).parent),
                                "target": "/etc/mega-tls/extra-dir",
                                "read_only": False,
                            }
                        elif variant == "dict_tls_omit_ro":
                            extra_vol = {
                                "type": "bind",
                                "source": str(gw_dir / "tls"),
                                "target": "/etc/mega-tls/live-dir",
                            }
                        elif variant == "short_key_no_ro":
                            extra_vol = f"{key_source}:/etc/mega-tls/extra.pem"
                        else:
                            extra_vol = f"{gw_dir}:/etc/mega-tls/gw-root:rw"

                        doc_b["services"]["nginx"]["volumes"].append(extra_vol)
                        override_file.write_text(json.dumps(doc_b, indent=2) + "\n", encoding="utf-8")
                        os.chmod(override_file, 0o600)

                        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                        self.assertTrue(pending.is_file())
                        if mode == "finalize":
                            with self.assertRaises(tls_gateway.sm.Refusal) as fin_err:
                                tls_gateway.finalize_tls_activation(gw_dir, override_file)
                            self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_FAILED")
                            self.assertTrue(pending.is_file())
                        else:
                            self._assert_foreign_overlay_preserved(gw_dir, override_file)
                            # Restore the journaled prior bytes before retrying rollback.
                            override_file.write_bytes(overlay_a)
                            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                            self.assertEqual(rec, {"action": "rolled_back", "recovered": True})
                            self.assertFalse(pending.exists())
                            self.assertEqual(override_file.read_bytes(), overlay_a)
                            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())

                            # Prune validator must also reject an overlay with an extra writable TLS bind.
                            doc_a = json.loads(overlay_a.decode("utf-8"))
                            doc_a["services"]["mega2"] = {"volumes": [f"{gw_dir / 'tls' / 'key.pem'}:/tmp/extra.pem:rw"]}
                            bad_prune_ov = self.root / f"bad-prune-{variant}.json"
                            bad_prune_ov.write_text(json.dumps(doc_a, indent=2) + "\n", encoding="utf-8")
                            with self.assertRaises(tls_gateway.sm.Refusal) as prune_err:
                                tls_gateway.prune_tls_releases(gw_dir, overlay_path=bad_prune_ov)
                            self.assertEqual(prune_err.exception.code, "TLS_RECOVERY_FAILED")
                            self.assertEqual(override_file.read_bytes(), overlay_a)
                            self.assertFalse(pending.exists())
                            self.assertEqual(json.loads(bad_prune_ov.read_bytes()), doc_a)

    def test_dl29_prune_releases_refuses_when_obsolete_release_removal_fails(self):
        gw_dir = self.root / "prune-fail-gw"
        gw_dir.mkdir(mode=0o700)
        state_dir = self.root / "prune-fail-state"
        effective_path = self.root / "prune-fail-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        certs = []
        for tag in ("a", "b", "c"):
            k = self.root / f"pf-{tag}.key"
            c = self.root / f"pf-{tag}.crt"
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            certs.append((k, c))

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        rel_a_dir = None
        with _system_trust(self.ca_cert):
            try:
                releases = []
                for idx, (k, c) in enumerate(certs[:2]):
                    tmp_d = self.root / f"pf-tmp-{idx}"
                    tmp_d.mkdir(mode=0o700)
                    proc = self._run_apply_stack_custom_script(
                        gw_dir=gw_dir,
                        tmp_dir=tmp_d,
                        state_dir=state_dir,
                        effective_path=effective_path,
                        cert_file=c,
                        key_file=k,
                        ca_file=self.ca_cert,
                        hashed_dir=hashed_dir,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    overlay_rels = tls_gateway._overlay_release_dirs(gw_dir, gw_dir / "deploy-local.compose.yml")
                    self.assertEqual(len(overlay_rels), 1)
                    releases.append(Path(overlay_rels[0]).name)

                rel_a_dir = gw_dir / "tls-releases" / releases[0]
                rel_b_dir = gw_dir / "tls-releases" / releases[1]
                os.chmod(rel_a_dir, 0o500)

                tmp_c = self.root / "pf-tmp-2"
                tmp_c.mkdir(mode=0o700)
                proc_c = self._run_apply_stack_custom_script(
                    gw_dir=gw_dir,
                    tmp_dir=tmp_c,
                    state_dir=state_dir,
                    effective_path=effective_path,
                    cert_file=certs[2][1],
                    key_file=certs[2][0],
                    ca_file=self.ca_cert,
                    hashed_dir=hashed_dir,
                )
                self.assertNotEqual(proc_c.returncode, 0)
                self.assertIn("Could not prune old TLS releases", proc_c.stderr)
                self.assertIn("TLS_RECOVERY_FAILED", (tmp_c / "tui.log").read_text(encoding="utf-8"))

                overlay_rels_c = tls_gateway._overlay_release_dirs(gw_dir, gw_dir / "deploy-local.compose.yml")
                self.assertEqual(len(overlay_rels_c), 1)
                rel_c_name = Path(overlay_rels_c[0]).name
                rel_c_dir = gw_dir / "tls-releases" / rel_c_name

                with self.assertRaises(sm.Refusal) as prune_err:
                    tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_dir / "deploy-local.compose.yml")
                self.assertEqual(prune_err.exception.code, "TLS_RECOVERY_FAILED")

                self.assertTrue(rel_a_dir.is_dir())
                self.assertTrue((rel_b_dir / "server.crt").is_file())
                self.assertTrue((rel_b_dir / "key.pem").is_file())
                self.assertTrue((rel_c_dir / "server.crt").is_file())
                self.assertTrue((rel_c_dir / "key.pem").is_file())
                self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), certs[2][1].read_bytes())

                committed = json.loads((gw_dir / tls_gateway._COMMITTED_STATE_NAME).read_text(encoding="utf-8"))
                self.assertEqual(Path(committed["current"]).name, rel_c_name)
                self.assertEqual(Path(committed["previous"]).name, releases[1])

                os.chmod(rel_a_dir, 0o700)
                rel_a_dir = None
                res = tls_gateway.prune_tls_releases(gw_dir, overlay_path=gw_dir / "deploy-local.compose.yml")
                self.assertEqual(sorted(Path(p).name for p in res["kept"]), sorted([releases[1], rel_c_name]))
                self.assertEqual(self._release_dirs(gw_dir), sorted([releases[1], rel_c_name]))
            finally:
                if rel_a_dir is not None and rel_a_dir.exists():
                    os.chmod(rel_a_dir, 0o700)

    def test_dl29_symlinked_deploy_root_allowed_while_inner_symlinks_refused(self):
        real_dep = self.root / "real-deploy-root"
        real_dep.mkdir(mode=0o700)
        sym_dep = self.root / "sym-deploy-root"
        sym_dep.symlink_to(real_dep)
        sym_gw = sym_dep / "secrets" / "alpha"
        real_gw = real_dep / "secrets" / "alpha"

        # 1. init-install-lock succeeds under symlinked deploy root and resolves canonical physical path.
        init_res = tls_gateway.init_install_lock(sym_gw, install_lock=sym_gw / "install.lock")
        self.assertEqual(Path(init_res["gateway_dir"]).resolve(), real_gw.resolve())
        self.assertTrue((real_gw / "install.lock").is_file())
        self.assertFalse((real_gw / "install.lock").is_symlink())

        # 2. apply_stack (auto-ca) succeeds under symlinked deploy root.
        effective_path = self.root / "sym-autoca-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        tmp_auto = self.root / "sym-autoca-tmp"
        tmp_auto.mkdir(mode=0o700)
        auto_script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp_auto}"; TUI_LOG="{tmp_auto}/tui.log"; : >"$TUI_LOG"
AUTHORITY_ROOT="{sym_gw}"; GATEWAY_DIR="{sym_gw}"; STATE_DIR="{sym_dep}"; DEPLOY_DIR="{sym_dep}"
OVERRIDE_FILE="{sym_gw}/deploy-local.compose.yml"
COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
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
run_py() {{
  if [[ "${{1:-}}" == gateway ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -I -B "{ROOT / 'scripts' / 'deploy_local' / 'py' / '_bootstrap.py'}" "$@"
    return $?
  fi
  return 0
}}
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
        auto_env = {
            k: v for k, v in os.environ.items()
            if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "MEGA2_TLS_MODE")
        }
        auto_env.update({
            "TMPDIR": str(self.root),
            "HOME": str(sym_dep),
            "MEGA2_DEPLOY_DIR": str(sym_dep),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_TLS_MODE": "auto-ca",
        })
        auto_proc = subprocess.run(["bash", "-c", auto_script], env=auto_env, capture_output=True, text=True, timeout=120)
        self.assertEqual(auto_proc.returncode, 0, auto_proc.stderr + auto_proc.stdout)
        self.assertTrue((real_gw / "ca" / "ca.crt").is_file())

        # 3. restore-tls-backup TLS_ABSENT (DL-07 rollback case) succeeds under symlinked deploy root.
        sym_rb_gw = sym_dep / "secrets" / "beta"
        real_rb_gw = real_dep / "secrets" / "beta"
        rb_init_res = tls_gateway.init_install_lock(sym_rb_gw, install_lock=sym_rb_gw / "install.lock")
        self.assertEqual(Path(rb_init_res["gateway_dir"]).resolve(), real_rb_gw.resolve())
        (real_rb_gw / "tls").mkdir(mode=0o700)
        (real_rb_gw / "tls" / "server.crt").write_bytes(b"CERT")
        (real_rb_gw / "tls" / "key.pem").write_bytes(b"KEY")
        os.chmod(real_rb_gw / "tls" / "key.pem", 0o600)
        rb_res = tls_gateway.restore_tls_backup(sym_rb_gw, "TLS_ABSENT", install_lock=sym_rb_gw / "install.lock")
        self.assertEqual(rb_res, {"status": "removed"})
        self.assertFalse((real_rb_gw / "tls").exists())

        # 4. Symlinks AT secrets/, secrets/$PROJECT, install.lock, tls/, or tls-releases/ are refused.
        outside_dir = self.root / "outside-target"
        outside_dir.mkdir(mode=0o700)
        outside_file = self.root / "outside-file"
        outside_file.write_text("", encoding="utf-8")

        # 4a. Symlink AT secrets/
        dep_bad_sec = self.root / "real-bad-sec"
        dep_bad_sec.mkdir(mode=0o700)
        sym_bad_sec = self.root / "sym-bad-sec"
        sym_bad_sec.symlink_to(dep_bad_sec)
        (dep_bad_sec / "secrets").symlink_to(outside_dir)
        with self.assertRaises(sm.Refusal) as sec_err:
            tls_gateway.init_install_lock(sym_bad_sec / "secrets" / "alpha")
        self.assertEqual(sec_err.exception.code, "TLS_FILE_UNREADABLE")
        with self.assertRaises(schema.ConfigError) as cg_sec_err:
            compose_gen._validate_authority_root(str(sym_bad_sec / "secrets" / "alpha"))
        self.assertEqual(cg_sec_err.exception.code, "UNSAFE_PATH")

        # 4b. Symlink AT secrets/$PROJECT
        dep_bad_proj = self.root / "real-bad-proj"
        (dep_bad_proj / "secrets").mkdir(mode=0o700, parents=True)
        sym_bad_proj = self.root / "sym-bad-proj"
        sym_bad_proj.symlink_to(dep_bad_proj)
        (dep_bad_proj / "secrets" / "alpha").symlink_to(outside_dir)
        with self.assertRaises(sm.Refusal) as proj_err:
            tls_gateway.init_install_lock(sym_bad_proj / "secrets" / "alpha")
        self.assertEqual(proj_err.exception.code, "TLS_FILE_UNREADABLE")
        with self.assertRaises(schema.ConfigError) as cg_proj_err:
            compose_gen._validate_authority_root(str(sym_bad_proj / "secrets" / "alpha"))
        self.assertEqual(cg_proj_err.exception.code, "UNSAFE_PATH")

        # 4c. Symlink AT install.lock, tls/, tls-releases/
        (real_rb_gw / "install.lock").unlink()
        (real_rb_gw / "install.lock").symlink_to(outside_file)
        with self.assertRaises(sm.Refusal) as lock_err:
            tls_gateway.init_install_lock(sym_rb_gw, install_lock=sym_rb_gw / "install.lock")
        self.assertEqual(lock_err.exception.code, "TLS_FILE_UNREADABLE")
        (real_rb_gw / "install.lock").unlink()

        (real_rb_gw / "tls-releases").symlink_to(outside_dir)
        with self.assertRaises(sm.Refusal) as rel_err:
            tls_gateway._require_real_releases_dir(sym_rb_gw, create=False)
        self.assertEqual(rel_err.exception.code, "TLS_FILE_UNREADABLE")
        (real_rb_gw / "tls-releases").unlink()

        (real_rb_gw / "tls").symlink_to(outside_dir)
        with _system_trust(self.ca_cert):
            with self.assertRaises(sm.Refusal) as tls_err:
                tls_gateway.custom_gateway_overlay(
                    effective_path,
                    self.root / "sym-bad-tls.json",
                    sym_rb_gw,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=self.cert,
                    key_file=self.key,
                )
            self.assertEqual(tls_err.exception.code, "TLS_FILE_UNREADABLE")

    def test_dl29_prune_preserves_relative_bind_from_outside_cwd_and_refuses_unresolvable(self):
        gw_dir = self.root / "rel-prune-gw"
        gw_dir.mkdir(mode=0o700)
        outside_cwd = self.root / "rel-prune-outside-cwd"
        outside_cwd.mkdir(mode=0o700)
        state_dir = self.root / "rel-prune-state"
        effective_path = self.root / "rel-prune-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        certs = []
        for tag in ("a", "b", "x", "c"):
            k = self.root / f"rp-{tag}.key"
            c = self.root / f"rp-{tag}.crt"
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            certs.append((k, c))

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        prior_cwd = os.getcwd()
        with _system_trust(self.ca_cert):
            try:
                releases = []
                for idx, (k, c) in enumerate(certs[:2]):
                    tmp_d = self.root / f"rp-tmp-{idx}"
                    tmp_d.mkdir(mode=0o700)
                    proc = self._run_apply_stack_custom_script(
                        gw_dir=gw_dir,
                        tmp_dir=tmp_d,
                        state_dir=state_dir,
                        effective_path=effective_path,
                        cert_file=c,
                        key_file=k,
                        ca_file=self.ca_cert,
                        hashed_dir=hashed_dir,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    overlay_rels = tls_gateway._overlay_release_dirs(gw_dir, gw_dir / "deploy-local.compose.yml")
                    self.assertEqual(len(overlay_rels), 1)
                    releases.append(Path(overlay_rels[0]).name)

                # Publish and finalize an unreferenced 4th generation X, then C, pausing before pruning.
                for idx, (k, c) in enumerate(certs[2:]):
                    res = tls_gateway.custom_gateway_overlay(
                        effective_path,
                        gw_dir / "deploy-local.compose.yml",
                        gw_dir,
                        "192.0.2.10",
                        "gateway.example.test",
                        "8443",
                        "9443",
                        "10443",
                        cert_file=c,
                        key_file=k,
                        ca_file=self.ca_cert,
                    )
                    releases.append(Path(res["published"]["release_dir"]).name)

                rel_a_name, rel_b_name, rel_x_name, rel_c_name = releases
                overlay_path = gw_dir / "deploy-local.compose.yml"
                doc = json.loads(overlay_path.read_text(encoding="utf-8"))
                doc["services"]["nginx"]["volumes"].append(
                    {
                        "type": "bind",
                        "source": f"./tls-releases/{rel_a_name}/server.crt",
                        "target": "/etc/previous.crt",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    }
                )
                overlay_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
                os.chmod(overlay_path, 0o600)

                os.chdir(str(outside_cwd))

                # Unresolvable host references must refuse destructive cleanup before touching any release.
                for bad_src in ("${UNRESOLVED_TLS_DIR}/server.crt", "~nonexistent_dl29_user/server.crt"):
                    bad_ov = self.root / f"bad-ref-{len(bad_src)}.json"
                    bad_doc = json.loads(overlay_path.read_text(encoding="utf-8"))
                    bad_doc["services"]["nginx"]["volumes"].append(
                        {
                            "type": "bind",
                            "source": bad_src,
                            "target": "/etc/unresolvable.crt",
                            "read_only": True,
                        }
                    )
                    bad_ov.write_text(json.dumps(bad_doc, indent=2) + "\n", encoding="utf-8")
                    with self.assertRaises(sm.Refusal) as strict_err:
                        tls_gateway._overlay_source_paths(bad_ov, strict=True)
                    self.assertEqual(strict_err.exception.code, "TLS_RECOVERY_FAILED")
                    with self.assertRaises(sm.Refusal) as prune_err:
                        tls_gateway.prune_tls_releases(gw_dir, overlay_path=bad_ov)
                    self.assertEqual(prune_err.exception.code, "TLS_RECOVERY_FAILED")
                    self.assertEqual(
                        self._release_dirs(gw_dir),
                        sorted([rel_a_name, rel_b_name, rel_x_name, rel_c_name]),
                    )

                tls_gateway.prune_tls_releases(gw_dir, overlay_path=overlay_path)
                self.assertTrue((gw_dir / "tls-releases" / rel_a_name / "server.crt").is_file())
                self.assertTrue((gw_dir / "tls-releases" / rel_b_name / "server.crt").is_file())
                self.assertTrue((gw_dir / "tls-releases" / rel_c_name / "server.crt").is_file())
                self.assertFalse((gw_dir / "tls-releases" / rel_x_name).exists())
                self.assertEqual(
                    self._release_dirs(gw_dir),
                    sorted([rel_a_name, rel_b_name, rel_c_name]),
                )
                committed = tls_gateway._load_committed_state(gw_dir)
                self.assertEqual(Path(committed["current"]).name, rel_c_name)
                self.assertEqual(Path(committed["previous"]).name, rel_b_name)
            finally:
                os.chdir(prior_cwd)

    def test_dl29_prune_commit_false_preserves_committed_ledger_and_subsequent_commit_succeeds(self):
        gw_dir = self.root / "nocommit-prune-gw"
        gw_dir.mkdir(mode=0o700)
        state_dir = self.root / "nocommit-prune-state"
        effective_path = self.root / "nocommit-prune-effective.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")

        certs = []
        for tag in ("a", "b", "x", "c"):
            k = self.root / f"nc-{tag}.key"
            c = self.root / f"nc-{tag}.crt"
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            certs.append((k, c))

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            releases = []
            for idx, (k, c) in enumerate(certs[:2]):
                tmp_d = self.root / f"nc-tmp-{idx}"
                tmp_d.mkdir(mode=0o700)
                proc = self._run_apply_stack_custom_script(
                    gw_dir=gw_dir,
                    tmp_dir=tmp_d,
                    state_dir=state_dir,
                    effective_path=effective_path,
                    cert_file=c,
                    key_file=k,
                    ca_file=self.ca_cert,
                    hashed_dir=hashed_dir,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                overlay_rels = tls_gateway._overlay_release_dirs(gw_dir, gw_dir / "deploy-local.compose.yml")
                self.assertEqual(len(overlay_rels), 1)
                releases.append(Path(overlay_rels[0]).name)

            for k, c in certs[2:]:
                res = tls_gateway.custom_gateway_overlay(
                    effective_path,
                    gw_dir / "deploy-local.compose.yml",
                    gw_dir,
                    "192.0.2.10",
                    "gateway.example.test",
                    "8443",
                    "9443",
                    "10443",
                    cert_file=c,
                    key_file=k,
                    ca_file=self.ca_cert,
                )
                releases.append(Path(res["published"]["release_dir"]).name)

            rel_a_name, rel_b_name, rel_x_name, rel_c_name = releases
            overlay_path = gw_dir / "deploy-local.compose.yml"

            # commit=False leaves the ledger unchanged, so current (B), previous (A),
            # replaced_sources (X), and active (C) must all survive.
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=overlay_path, commit=False)
            self.assertEqual(
                self._release_dirs(gw_dir),
                sorted([rel_a_name, rel_b_name, rel_x_name, rel_c_name]),
            )

            committed_after_dry = tls_gateway._load_committed_state(gw_dir)
            self.assertEqual(Path(committed_after_dry["current"]).name, rel_b_name)
            self.assertEqual(Path(committed_after_dry["previous"]).name, rel_a_name)
            self.assertEqual(
                [Path(p).name for p in committed_after_dry["replaced_sources"]],
                [rel_x_name],
            )

            # Subsequent normal commit succeeds, advances ledger to (C, B), and prunes A and X.
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=overlay_path)
            committed_after_commit = tls_gateway._load_committed_state(gw_dir)
            self.assertEqual(Path(committed_after_commit["current"]).name, rel_c_name)
            self.assertEqual(Path(committed_after_commit["previous"]).name, rel_b_name)
            self.assertEqual(committed_after_commit["replaced_sources"], [])
            self.assertEqual(self._release_dirs(gw_dir), sorted([rel_b_name, rel_c_name]))
            self.assertFalse((gw_dir / "tls-releases" / rel_a_name).exists())
            self.assertFalse((gw_dir / "tls-releases" / rel_x_name).exists())

    def test_dl29_restore_tls_backup_abrupt_crash_before_journal_is_swept_preserving_unmarked(self):
        gw_dir = self.root / "gw-bak-crash"
        (gw_dir / "tls").mkdir(parents=True, mode=0o700)
        (gw_dir / "tls" / "server.crt").write_bytes(b"CERT-B")
        (gw_dir / "tls" / "key.pem").write_bytes(b"KEY-B")
        os.chmod(gw_dir / "tls" / "server.crt", 0o644)
        os.chmod(gw_dir / "tls" / "key.pem", 0o600)

        bak_tls = self.root / "bak-tls-crash"
        bak_tls.mkdir(mode=0o700)
        (bak_tls / "server.crt").write_bytes(b"CERT-A")
        (bak_tls / "key.pem").write_bytes(b"KEY-A")
        os.chmod(bak_tls / "server.crt", 0o644)
        os.chmod(bak_tls / "key.pem", 0o600)

        unmarked_restore = gw_dir / ".tls-restore-unmarked"
        unmarked_restore.mkdir(mode=0o700)
        (unmarked_restore / "key.pem").write_bytes(b"UNMARKED-KEY")
        os.chmod(unmarked_restore / "key.pem", 0o600)

        sibling_dir = gw_dir / "sibling-keep"
        sibling_dir.mkdir(mode=0o700)
        (sibling_dir / "key.pem").write_bytes(b"SIBLING-KEY")
        os.chmod(sibling_dir / "key.pem", 0o600)

        child_script = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
gw_dir = Path({str(gw_dir)!r})
bak_tls = Path({str(bak_tls)!r})
real_write_json = tls_gateway._write_json_atomic
def crash_before_journal(target, payload, mode=0o600):
    if (
        Path(target) == gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
        and isinstance(payload, dict)
        and payload.get("kind") == "restore_backup"
    ):
        os._exit(95)
    return real_write_json(target, payload, mode=mode)
tls_gateway._write_json_atomic = crash_before_journal
tls_gateway.restore_tls_backup(gw_dir, "TLS_PRESENT", backup_dir=bak_tls)
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child_script],
            env=dict(os.environ, TMPDIR=str(self.root)),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 95, proc.stderr + proc.stdout)
        self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), b"CERT-B")

        staged_dirs = [p for p in gw_dir.glob(".tls-restore-*") if p != unmarked_restore]
        self.assertEqual(len(staged_dirs), 1)
        self.assertTrue((staged_dirs[0] / tls_gateway._STAGING_MARKER_NAME).is_file())
        self.assertTrue((staged_dirs[0] / "key.pem").is_file())

        rec = tls_gateway.recover_pending_tls_activation(gw_dir)
        self.assertEqual(rec, {"recovered": False})
        self.assertFalse(staged_dirs[0].exists())
        self.assertFalse((staged_dirs[0] / "key.pem").exists())
        self.assertEqual((unmarked_restore / "key.pem").read_bytes(), b"UNMARKED-KEY")
        self.assertEqual((sibling_dir / "key.pem").read_bytes(), b"SIBLING-KEY")

        restored = tls_gateway.restore_tls_backup(gw_dir, "TLS_PRESENT", backup_dir=bak_tls)
        self.assertEqual(restored, {"status": "restored"})
        self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), b"CERT-A")
        self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), b"KEY-A")
        self.assertFalse((gw_dir / "tls" / tls_gateway._STAGING_MARKER_NAME).exists())

    def test_dl29_stale_autoca_dir_mount_rejected_across_finalize_recover_and_prune(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-stale-dir.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "stdir-a.key"
        cert_a = self.root / "stdir-a.crt"
        key_b = self.root / "stdir-b.key"
        cert_b = self.root / "stdir-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        old_auto_tls = self.root / "old-autoca-gw" / "gateway-prev" / "tls"
        old_auto_tls.mkdir(parents=True, mode=0o700)
        (old_auto_tls / "server.crt").write_bytes(cert_a.read_bytes())
        (old_auto_tls / "key.pem").write_bytes(key_a.read_bytes())
        os.chmod(old_auto_tls / "key.pem", 0o600)

        stale_variants = (
            ("autoca_dir_exact", tls_gateway._gateway_bind_mount(old_auto_tls, "/etc/mega-tls")),
            ("autoca_dir_trailing_slash", tls_gateway._gateway_bind_mount(old_auto_tls, "/etc/mega-tls/")),
            ("autoca_dir_dotdot_norm", tls_gateway._gateway_bind_mount(old_auto_tls, "/etc/mega-tls/../mega-tls")),
            ("autoca_dir_short_ro", f"{old_auto_tls}:/etc/mega-tls:ro"),
            ("extra_ca_ro_bind", tls_gateway._gateway_bind_mount(self.ca_cert, "/etc/mega-tls/ca.crt")),
        )

        with _system_trust(self.ca_cert):
            for variant, stale_mount in stale_variants:
                for mode in ("finalize", "recover"):
                    with self.subTest(variant=variant, mode=mode):
                        gw_dir = self.root / f"gw-stdir-{variant}-{mode}"
                        override_file = gw_dir / "deploy-local.compose.yml"
                        tmp_overlay = self.root / f"tmp-stdir-{variant}-{mode}.json"
                        res_a = tls_gateway.custom_gateway_overlay(
                            effective_path, override_file, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_a, key_file=key_a,
                        )
                        rel_a = Path(res_a["published"]["release_dir"]).resolve()
                        overlay_a = override_file.read_bytes()

                        res_b = tls_gateway.custom_gateway_overlay(
                            effective_path, tmp_overlay, gw_dir,
                            "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                            cert_file=cert_b, key_file=key_b,
                            defer_finalize=True, durable_dest=override_file,
                        )
                        rel_b = Path(res_b["published"]["release_dir"]).resolve()

                        doc_b = json.loads(tmp_overlay.read_text(encoding="utf-8"))
                        doc_b["services"]["nginx"]["volumes"].append(stale_mount)
                        override_file.write_text(json.dumps(doc_b, indent=2) + "\n", encoding="utf-8")
                        os.chmod(override_file, 0o600)

                        pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
                        self.assertTrue(pending.is_file())
                        if mode == "finalize":
                            with self.assertRaises(tls_gateway.sm.Refusal) as fin_err:
                                tls_gateway.finalize_tls_activation(gw_dir, override_file)
                            self.assertEqual(fin_err.exception.code, "TLS_RECOVERY_FAILED")
                            self.assertTrue(pending.is_file())
                        else:
                            self._assert_foreign_overlay_preserved(gw_dir, override_file)
                            override_file.write_bytes(overlay_a)
                            rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                            self.assertEqual(rec, {"recovered": True, "action": "rolled_back"})
                            self.assertFalse(pending.exists())
                            self.assertEqual(override_file.read_bytes(), overlay_a)
                            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
                            self.assertTrue(rel_a.is_dir())
                            self.assertFalse(rel_b.exists())

                            # Prune validator must also reject mixed overlay containing stale /etc/mega-tls mount.
                            doc_a = json.loads(overlay_a.decode("utf-8"))
                            doc_a["services"]["nginx"]["volumes"].append(stale_mount)
                            mixed_ov = self.root / f"mixed-prune-{variant}.json"
                            mixed_ov.write_text(json.dumps(doc_a, indent=2) + "\n", encoding="utf-8")
                            with self.assertRaises(tls_gateway.sm.Refusal) as prune_err:
                                tls_gateway.prune_tls_releases(gw_dir, overlay_path=mixed_ov)
                            self.assertEqual(prune_err.exception.code, "TLS_RECOVERY_FAILED")
                            self.assertTrue((rel_a / "server.crt").is_file())

                            # Unrelated host-reference outside /etc/mega-tls still tracks and preserves releases.
                            doc_rel = json.loads(overlay_a.decode("utf-8"))
                            doc_rel["services"]["nginx"]["volumes"].append(
                                tls_gateway._gateway_bind_mount(rel_a / "server.crt", "/etc/previous.crt")
                            )
                            override_file.write_text(json.dumps(doc_rel, indent=2) + "\n", encoding="utf-8")
                            os.chmod(override_file, 0o600)
                            kept = tls_gateway.prune_tls_releases(gw_dir, overlay_path=override_file)
                            self.assertIn(str(rel_a), kept["kept"])
                            self.assertTrue((rel_a / "server.crt").is_file())

    def test_dl29_publish_custom_material_crash_between_renames_recovers_active_pair(self):
        key_b = self.root / "pub-crash-b.key"
        cert_b = self.root / "pub-crash-b.crt"
        self._issue_leaf(key_b, cert_b, "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert)

        for crash_point in ("after_prev_rename", "after_incoming_rename"):
            with self.subTest(crash_point=crash_point):
                gw_dir = self.root / f"gw-pub-crash-{crash_point}"
                res_a = tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
                pub_a = tls_gateway.publish_custom_material(gateway_dir=gw_dir, result=res_a)
                cert_a_bytes = Path(pub_a["cert_file"]).read_bytes()
                key_a_bytes = Path(pub_a["key_file"]).read_bytes()

                res_b = tls_gateway.custom_preflight(cert_b, key_b, "127.0.0.1", ca_file=self.ca_cert)
                child_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
gw_dir = Path({str(gw_dir)!r})
crash_point = {crash_point!r}
real_replace = os.replace
def crash_replace(src, dst):
    real_replace(src, dst)
    src_p = Path(src)
    dst_p = Path(dst)
    if (
        crash_point == "after_prev_rename"
        and src_p == gw_dir / "tls"
        and dst_p.parent == gw_dir / "tls-releases"
        and dst_p.name.startswith("prev-")
    ):
        os._exit(96)
    if (
        crash_point == "after_incoming_rename"
        and src_p.parent == gw_dir
        and src_p.name.startswith(".tls-next-")
        and dst_p == gw_dir / "tls"
    ):
        os._exit(97)
os.replace = crash_replace
tls_gateway.publish_custom_material(gw_dir, {res_b!r})
"""
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", child_code],
                    env=dict(os.environ, TMPDIR=str(self.root)),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                expected_rc = 96 if crash_point == "after_prev_rename" else 97
                self.assertEqual(proc.returncode, expected_rc, proc.stderr + proc.stdout)
                self.assertTrue((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).is_file())
                if crash_point == "after_prev_rename":
                    self.assertFalse((gw_dir / "tls").exists())

                rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                expected_action = "rolled_back" if crash_point == "after_prev_rename" else "committed"
                self.assertEqual(rec, {"recovered": True, "action": expected_action})
                self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                self.assertTrue((gw_dir / "tls").is_dir())
                self.assertEqual(stat.S_IMODE((gw_dir / "tls").lstat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((gw_dir / "tls" / "key.pem").lstat().st_mode), 0o600)
                if crash_point == "after_prev_rename":
                    self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a_bytes)
                    self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a_bytes)
                else:
                    self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
                    self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_b.read_bytes())

    def test_dl29_gateway_lock_contention_returns_busy_and_releases_install_lock(self):
        import fcntl

        gw_dir = self.root / "gw-lock-busy"
        tls_gateway.init_install_lock(gw_dir)
        gw_lock_path = gw_dir / tls_gateway._GATEWAY_LOCK_NAME
        install_lock_path = gw_dir / "install.lock"
        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"

        lock_fd = os.open(gw_lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(script_path),
                    "recover-gateway", "--gateway-dir", str(gw_dir),
                ],
                env=dict(os.environ, TMPDIR=str(self.root)),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
            err_payload = json.loads(proc.stderr.strip())
            self.assertEqual(err_payload["error"]["code"], "TLS_GATEWAY_BUSY")

            probe_fd = os.open(install_lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
            finally:
                os.close(probe_fd)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def test_dl29_prune_releases_refuses_fifo_committed_ledger_without_blocking(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-fifo-committed.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key = self.root / "fifo-comm.key"
        cert = self.root / "fifo-comm.crt"
        self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        gw_dir = self.root / "gw-fifo-committed"
        ov_a = self.root / "ov-fifo-a.json"
        ov_b_durable = gw_dir / "deploy-local.compose.yml"

        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_a, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_a)

            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_b_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert, key_file=key,
            )
            rel_b = Path(res_b["published"]["release_dir"]).resolve()

            committed_path = gw_dir / tls_gateway._COMMITTED_STATE_NAME
            committed_path.unlink()
            os.mkfifo(committed_path, 0o600)

            script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(script_path),
                    "prune-releases", "--gateway-dir", str(gw_dir), "--overlay", str(ov_b_durable),
                ],
                env=dict(os.environ, TMPDIR=str(self.root)),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
            err_payload = json.loads(proc.stderr.strip())
            self.assertEqual(err_payload["error"]["code"], "TLS_FILE_UNREADABLE")
            self.assertTrue(stat.S_ISFIFO(committed_path.lstat().st_mode))
            self.assertTrue((rel_a / "server.crt").is_file())
            self.assertTrue((rel_a / "key.pem").is_file())
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_b / "key.pem").is_file())

    def test_dl29_relative_tls_binds_resolve_against_overlay_dir_from_outside_cwd(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-rel-binds.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_x = self.root / "rel-x.key"
        cert_x = self.root / "rel-x.crt"
        key_a = self.root / "rel-a.key"
        cert_a = self.root / "rel-a.crt"
        key_b = self.root / "rel-b.key"
        cert_b = self.root / "rel-b.crt"
        for k, c in ((key_x, cert_x), (key_a, cert_a), (key_b, cert_b)):
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        def _rewrite_tls_sources_relative(overlay_src, dest_overlay, rel_id):
            doc = json.loads(Path(overlay_src).read_text(encoding="utf-8"))
            for vol in doc["services"]["nginx"]["volumes"]:
                if isinstance(vol, dict) and vol.get("target") == "/etc/mega-tls/server.crt":
                    vol["source"] = f"./tls-releases/{rel_id}/server.crt"
                elif isinstance(vol, dict) and vol.get("target") == "/etc/mega-tls/key.pem":
                    vol["source"] = f"./tls-releases/{rel_id}/key.pem"
            Path(dest_overlay).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            os.chmod(dest_overlay, 0o600)

        prior_cwd = os.getcwd()
        with _system_trust(self.ca_cert):
            try:
                # Verify recover_pending_tls_activation, finalize_tls_activation, and prune_tls_releases
                # behave identically when cwd is an unrelated empty directory W vs gateway_dir G.
                for mode in ("recover", "finalize_and_prune"):
                    results_by_cwd = {}
                    for cwd_kind in ("in_gateway", "outside_empty"):
                        with self.subTest(mode=mode, cwd_kind=cwd_kind):
                            os.chdir(prior_cwd)
                            gw_dir = self.root / f"gw-rel-{mode}-{cwd_kind}"
                            empty_w = self.root / f"w-rel-{mode}-{cwd_kind}"
                            empty_w.mkdir(mode=0o700)
                            override_file = gw_dir / "deploy-local.compose.yml"
                            tmp_overlay = self.root / f"tmp-rel-{mode}-{cwd_kind}.json"

                            res_x = tls_gateway.custom_gateway_overlay(
                                effective_path, override_file, gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_x, key_file=key_x,
                            )
                            rel_x = Path(res_x["published"]["release_dir"]).resolve()
                            tls_gateway.prune_tls_releases(gw_dir, overlay_path=override_file)

                            res_a = tls_gateway.custom_gateway_overlay(
                                effective_path, override_file, gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_a, key_file=key_a,
                            )
                            rel_a = Path(res_a["published"]["release_dir"]).resolve()
                            tls_gateway.prune_tls_releases(gw_dir, overlay_path=override_file)

                            res_b = tls_gateway.custom_gateway_overlay(
                                effective_path, tmp_overlay, gw_dir,
                                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                                cert_file=cert_b, key_file=key_b,
                                defer_finalize=True, durable_dest=override_file,
                            )
                            rel_b = Path(res_b["published"]["release_dir"]).resolve()
                            _rewrite_tls_sources_relative(tmp_overlay, override_file, rel_b.name)

                            if cwd_kind == "outside_empty":
                                # Plant a decoy ./tls-releases/<rel_b> inside W to prove relative binds
                                # resolve strictly against overlay_path.parent (G), never process cwd (W).
                                decoy_rel = empty_w / "tls-releases" / rel_b.name
                                decoy_rel.mkdir(parents=True, mode=0o700)
                                (decoy_rel / "server.crt").write_bytes(b"DECOY-CERT")
                                (decoy_rel / "key.pem").write_bytes(b"DECOY-KEY")
                                os.chmod(decoy_rel / "key.pem", 0o600)
                                os.chdir(str(empty_w))
                            else:
                                os.chdir(str(gw_dir))

                            self.assertEqual(
                                tls_gateway._overlay_release_dirs(gw_dir, override_file),
                                [str(rel_b)],
                            )

                            def _role_map(ids_list):
                                lookup = {rel_x.name: "X", rel_a.name: "A", rel_b.name: "B"}
                                return sorted(lookup[Path(item).name] for item in ids_list)

                            if mode == "recover":
                                rec = tls_gateway.recover_pending_tls_activation(gw_dir)
                                self.assertEqual(rec, {"recovered": True, "action": "committed"})
                                self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                                self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_b.read_bytes())
                                self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_b.read_bytes())
                                self.assertTrue((rel_b / "server.crt").is_file())
                                results_by_cwd[cwd_kind] = {
                                    "rec": rec,
                                    "release_roles": _role_map(self._release_dirs(gw_dir)),
                                    "tls_cert": (gw_dir / "tls" / "server.crt").read_bytes(),
                                    "tls_key": (gw_dir / "tls" / "key.pem").read_bytes(),
                                }
                            else:
                                fin = tls_gateway.finalize_tls_activation(
                                    gw_dir, override_file, tx_id=res_b["tx_id"]
                                )
                                self.assertEqual(
                                    fin,
                                    {"finalized": True, "release_id": rel_b.name, "tx_id": res_b["tx_id"]},
                                )
                                self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                                prune_res = tls_gateway.prune_tls_releases(gw_dir, overlay_path=override_file)
                                committed = tls_gateway._load_committed_state(gw_dir)
                                self.assertEqual(committed["current"], str(rel_b))
                                self.assertEqual(committed["previous"], str(rel_a))
                                self.assertFalse(rel_x.exists())
                                self.assertTrue((rel_a / "server.crt").is_file())
                                self.assertTrue((rel_b / "server.crt").is_file())
                                results_by_cwd[cwd_kind] = {
                                    "finalized": fin["finalized"],
                                    "kept_roles": _role_map(prune_res["kept"]),
                                    "release_roles": _role_map(self._release_dirs(gw_dir)),
                                    "committed_roles": (
                                        "B" if committed["current"] == str(rel_b) else None,
                                        "A" if committed["previous"] == str(rel_a) else None,
                                    ),
                                }
                    self.assertEqual(
                        results_by_cwd["in_gateway"],
                        results_by_cwd["outside_empty"],
                    )

                # Cross-directory negative check: if overlay_path.parent is a non-gateway directory D
                # (even when cwd == G), relative ./tls-releases/<id>/... resolves against D (not G) and fails closed.
                os.chdir(prior_cwd)
                gw_neg = self.root / "gw-rel-neg"
                ov_a_neg = gw_neg / "deploy-local.compose.yml"
                res_neg_a = tls_gateway.custom_gateway_overlay(
                    effective_path, ov_a_neg, gw_neg,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_a, key_file=key_a,
                )
                overlay_a_bytes = ov_a_neg.read_bytes()
                other_dir = self.root / "other-overlay-parent"
                other_dir.mkdir(mode=0o700)
                outside_ov = other_dir / "outside-overlay.json"
                tmp_neg_b = self.root / "tmp-neg-b.json"
                res_neg_b = tls_gateway.custom_gateway_overlay(
                    effective_path, tmp_neg_b, gw_neg,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert_b, key_file=key_b,
                    defer_finalize=True, durable_dest=ov_a_neg,
                )
                rel_neg_b = Path(res_neg_b["published"]["release_dir"]).resolve()
                _rewrite_tls_sources_relative(tmp_neg_b, outside_ov, rel_neg_b.name)
                os.chdir(str(gw_neg))
                self.assertFalse(tls_gateway._overlay_mounts_exact_release(gw_neg, outside_ov, rel_neg_b.name))
                self.assertIsNone(tls_gateway._verified_overlay_release_dir(gw_neg, outside_ov))
                # Absolute mounts still work identically from outside empty cwd W.
                ov_a_neg.write_bytes(tmp_neg_b.read_bytes())
                os.chmod(ov_a_neg, 0o600)
                abs_w = self.root / "w-abs-cwd"
                abs_w.mkdir(mode=0o700)
                os.chdir(str(abs_w))
                self.assertEqual(
                    tls_gateway.finalize_tls_activation(gw_neg, ov_a_neg, tx_id=res_neg_b["tx_id"]),
                    {"finalized": True, "release_id": rel_neg_b.name, "tx_id": res_neg_b["tx_id"]},
                )
                self.assertEqual(
                    tls_gateway._verified_overlay_release_dir(gw_neg, ov_a_neg),
                    rel_neg_b,
                )
                self.assertEqual(
                    Path(res_neg_a["published"]["release_dir"]).name in self._release_dirs(gw_neg),
                    True,
                )
                self.assertNotEqual(ov_a_neg.read_bytes(), overlay_a_bytes)
            finally:
                os.chdir(prior_cwd)

    def test_dl29_cli_empty_release_and_tx_id_flags_refused_before_mutation(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-empty-flags.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "ef-a.key"
        cert_a = self.root / "ef-a.crt"
        key_x = self.root / "ef-x.key"
        cert_x = self.root / "ef-x.crt"
        key_b = self.root / "ef-b.key"
        cert_b = self.root / "ef-b.crt"
        for k, c in ((key_a, cert_a), (key_x, cert_x), (key_b, cert_b)):
            self._issue_leaf(k, c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        script_path = ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py"
        with _system_trust(self.ca_cert):
            # 1. prune-releases --release "" (and "   ") must fail BEFORE lock/recovery/mutation.
            gw_prune = self.root / "gw-empty-release-flag"
            ov_a = self.root / "ef-ov-a.json"
            ov_x = self.root / "ef-ov-x.json"
            ov_b_durable = gw_prune / "deploy-local.compose.yml"
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_a, gw_prune,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_prune, overlay_path=ov_a)

            res_x = tls_gateway.custom_gateway_overlay(
                effective_path, ov_x, gw_prune,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_x, key_file=key_x,
            )
            rel_x = Path(res_x["published"]["release_dir"]).resolve()

            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_b_durable, gw_prune,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
            )
            rel_b = Path(res_b["published"]["release_dir"]).resolve()

            committed_path = gw_prune / tls_gateway._COMMITTED_STATE_NAME
            committed_before = committed_path.read_bytes()
            self.assertEqual(json.loads(committed_before.decode("utf-8"))["current"], str(rel_a))
            releases_before = self._release_dirs(gw_prune)
            self.assertEqual(releases_before, sorted([rel_a.name, rel_x.name, rel_b.name]))

            for empty_rel in ("", "   "):
                proc = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(script_path),
                        "prune-releases",
                        "--gateway-dir", str(gw_prune),
                        "--overlay", str(ov_b_durable),
                        "--release", empty_rel,
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                self.assertEqual(committed_path.read_bytes(), committed_before)
                self.assertEqual(self._release_dirs(gw_prune), releases_before)
                self.assertFalse((gw_prune / tls_gateway._PENDING_ACTIVATION_NAME).exists())

            # 2. finalize-gateway --tx-id "" (and "   ", and --overlay "") must fail BEFORE lock/mutation
            #    and preserve pending journal, committed ledger, and release dirs unchanged.
            gw_fin = self.root / "gw-empty-txid-flag"
            dur_fin = gw_fin / "deploy-local.compose.yml"
            tmp_fin = self.root / "ef-tmp-fin.json"
            res_fin_a = tls_gateway.custom_gateway_overlay(
                effective_path, dur_fin, gw_fin,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            rel_fin_a = Path(res_fin_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_fin, overlay_path=dur_fin)

            res_fin_b = tls_gateway.custom_gateway_overlay(
                effective_path, tmp_fin, gw_fin,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_fin,
            )
            rel_fin_b = Path(res_fin_b["published"]["release_dir"]).resolve()
            dur_fin.write_bytes(tmp_fin.read_bytes())
            os.chmod(dur_fin, 0o600)

            pending_fin = gw_fin / tls_gateway._PENDING_ACTIVATION_NAME
            committed_fin = gw_fin / tls_gateway._COMMITTED_STATE_NAME
            pending_before = pending_fin.read_bytes()
            committed_fin_before = committed_fin.read_bytes()
            fin_releases_before = self._release_dirs(gw_fin)
            self.assertEqual(fin_releases_before, sorted([rel_fin_a.name, rel_fin_b.name]))

            for extra in (
                ["--overlay", str(dur_fin), "--tx-id", ""],
                ["--overlay", str(dur_fin), "--tx-id", "   "],
                ["--overlay", ""],
            ):
                proc = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(script_path),
                        "finalize-gateway",
                        "--gateway-dir", str(gw_fin),
                        *extra,
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
                self.assertEqual(pending_fin.read_bytes(), pending_before)
                self.assertEqual(committed_fin.read_bytes(), committed_fin_before)
                self.assertEqual(self._release_dirs(gw_fin), fin_releases_before)

            with self.assertRaises(tls_gateway.sm.Refusal) as api_err:
                tls_gateway.finalize_tls_activation(gw_fin, dur_fin, tx_id="")
            self.assertEqual(api_err.exception.code, "TLS_ARGUMENT_INVALID")
            self.assertEqual(pending_fin.read_bytes(), pending_before)

            # Omitted --tx-id (None) still succeeds normally.
            proc_ok = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(script_path),
                    "finalize-gateway",
                    "--gateway-dir", str(gw_fin),
                    "--overlay", str(dur_fin),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr + proc_ok.stdout)
            self.assertTrue(json.loads(proc_ok.stdout)["finalized"])
            self.assertFalse(pending_fin.exists())

    def test_dl29_wizard_refuses_empty_or_malformed_tx_id_and_rolls_back(self):
        effective_path = self.root / "effective-wiz-txid.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        key_a = self.root / "wiz-tx-a.key"
        cert_a = self.root / "wiz-tx-a.crt"
        key_b = self.root / "wiz-tx-b.key"
        cert_b = self.root / "wiz-tx-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            cases = [
                ("empty_tx", '{"tx_id": ""}', False),
                ("missing_tx", '{}', False),
                ("malformed_json", 'not-json', False),
                ("cleared_before_finalize", '', True),
            ]
            for label, fake_payload, clear_before_fin in cases:
                with self.subTest(case=label):
                    gw_dir = self.root / f"wiz-tx-gw-{label}"
                    gw_dir.mkdir(mode=0o700)
                    state_dir = self.root / f"wiz-tx-state-{label}"
                    tmp_dir = self.root / f"wiz-tx-tmp-{label}"
                    tmp_dir.mkdir(mode=0o700)
                    override_file = gw_dir / "deploy-local.compose.yml"

                    res_a = tls_gateway.custom_gateway_overlay(
                        effective_path, override_file, gw_dir,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert_a, key_file=key_a, ca_file=self.ca_cert,
                    )
                    rel_a_name = Path(res_a["published"]["release_dir"]).name
                    tls_gateway.prune_tls_releases(gw_dir, overlay_path=override_file)
                    overlay_a_bytes = override_file.read_bytes()

                    if clear_before_fin:
                        extra_script = 'dl29_log_tls_summary() { dl29_tx_id=""; }'
                    else:
                        extra_script = f"""
eval "orig_dl29_run_tls_gateway() $(declare -f dl29_run_tls_gateway | tail -n +2)"
dl29_run_tls_gateway() {{
  if [[ "${{1:-}}" == "custom-gateway" ]]; then
    orig_dl29_run_tls_gateway "$@" >/dev/null || return $?
    printf '%s\\n' '{fake_payload}'
    return 0
  fi
  orig_dl29_run_tls_gateway "$@"
}}
"""
                    proc = self._run_apply_stack_custom_script(
                        gw_dir=gw_dir,
                        tmp_dir=tmp_dir,
                        state_dir=state_dir,
                        effective_path=effective_path,
                        cert_file=cert_b,
                        key_file=key_b,
                        ca_file=self.ca_cert,
                        hashed_dir=hashed_dir,
                        extra_script=extra_script,
                    )
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual(override_file.read_bytes(), overlay_a_bytes)
                    self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
                    self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
                    self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
                    self.assertEqual(self._release_dirs(gw_dir), [rel_a_name])

    def test_dl29_doc_codes_documented_in_both_languages(self):
        for rel_doc in ("docs/deployment.md", "docs/deployment.zh.md"):
            text = (ROOT / rel_doc).read_text(encoding="utf-8")
            for code in ("TLS_COMMAND_UNKNOWN", "TLS_MODE_INVALID", "TLS_RECOVERY_FAILED"):
                self.assertIn(f"`{code}`", text, f"{code} missing from {rel_doc}")
            for token in ("SSL_CERT_FILE", "SSL_CERT_DIR", "`curl`", "`--cacert`"):
                self.assertIn(token, text, f"{token} missing from {rel_doc}")

    def test_dl29_recovery_preserves_edited_or_unrelated_durable_compose(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-edit-durable.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "ed-a.key"
        cert_a = self.root / "ed-a.crt"
        key_b = self.root / "ed-b.key"
        cert_b = self.root / "ed-b.crt"
        self._issue_leaf(
            key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        self._issue_leaf(
            key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )

        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            # 1. Present prior durable Compose: A->B upgrade interrupted before dlwb_prepare_override;
            #    override_file is edited with "restart": "always" before recover_pending_tls_activation.
            gw_dir = self.root / "gw-ed-present"
            gw_dir.mkdir(mode=0o700)
            override_file = gw_dir / "deploy-local.compose.yml"
            init = tls_gateway.custom_gateway_overlay(
                effective_path,
                override_file,
                gw_dir,
                "192.0.2.10",
                "gateway.example.test",
                "8443",
                "9443",
                "10443",
                cert_file=cert_a,
                key_file=key_a,
            )
            release_a_dir = Path(init["published"]["release_dir"])
            overlay_a_bytes = override_file.read_bytes()

            tmp1 = self.root / "tmp-ed-present"
            tmp1.mkdir(mode=0o700)
            stop_script = f"""
set -euo pipefail
source "{DEPLOY}"
TMP_DIR="{tmp1}"; TUI_LOG="{tmp1}/tui.log"; : >"$TUI_LOG"
GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"; STATE_DIR="{self.root / "ed-state"}"; DEPLOY_DIR="$STATE_DIR"
mkdir -p "$STATE_DIR/secrets"
OVERRIDE_FILE="{override_file}"; COMPOSE_FILE="{self._storage_compose_file()}"; COMPOSE_DIR="{self.root}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="external"
VOLUME_ACTION="keep"; BIND_IP="192.0.2.10"; DOMAIN="gateway.example.test"
GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"; ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"
IMAGE_MEGA2="genedna/mega2:latest"; SSH_ENABLED="false"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}
dl07_backup_publication() {{ :; }}; dl07_arm_rollback_traps() {{ :; }}; dl07_restore_publication() {{ :; }}
dlwb_prepare_override() {{ exit 95; }}
run_builder() {{ echo unchanged; }}
docker() {{ return 0; }}
docker_compose() {{
  if [[ "$*" == *"--format json"* ]]; then cat "{effective_path}"; return 0; fi
  return 0
}}
dl_credentials() {{ return 0; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; dl_ensure_modules; dl_post_deploy_test() {{ [[ "$1" == --state-dir ]]; }}; apply_stack
"""
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({
                "TMPDIR": str(self.root), "HOME": str(self.root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1",
                "MEGA2_TLS_MODE": "custom",
                "MEGA2_TLS_CERT_FILE": str(cert_b),
                "MEGA2_TLS_KEY_FILE": str(key_b),
                "MEGA2_TLS_CA_FILE": str(self.ca_cert),
                "SSL_CERT_FILE": str(self.ca_cert),
                "SSL_CERT_DIR": hashed_dir,
            })
            crashed = subprocess.run(["bash", "-c", stop_script], env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(crashed.returncode, 95, crashed.stderr)
            shutil.rmtree(tmp1)

            pending = gw_dir / tls_gateway._PENDING_ACTIVATION_NAME
            self.assertTrue(pending.is_file())
            pending_doc = json.loads(pending.read_text(encoding="utf-8"))
            self.assertEqual(pending_doc["expected_durable_release_id"], pending_doc["release_id"])
            self.assertEqual(pending_doc["expected_durable_gateway_dir"], pending_doc["gateway_release_dir"])
            self.assertEqual(
                pending_doc["prior_durable_sha256"],
                tls_gateway.hashlib.sha256(overlay_a_bytes).hexdigest(),
            )
            pending_bytes = pending.read_bytes()

            doc = json.loads(overlay_a_bytes)
            doc["services"]["nginx"]["restart"] = "always"
            override_file.write_text(json.dumps(doc), encoding="utf-8")
            os.chmod(override_file, 0o600)
            edited_bytes = override_file.read_bytes()

            with self.assertRaises(sm.Refusal) as rec_err:
                tls_gateway.recover_pending_tls_activation(gw_dir)
            self.assertEqual(rec_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(override_file.read_bytes(), edited_bytes)
            self.assertEqual(pending.read_bytes(), pending_bytes)
            self.assertTrue((release_a_dir / "server.crt").is_file())
            self.assertTrue((Path(pending_doc["release_dir"]) / "server.crt").is_file())

            # 2. Present prior durable Compose deleted externally -> preserve absence & evidence, refuse TLS_RECOVERY_FAILED.
            gw_del = self.root / "gw-ed-deleted"
            dur_del = gw_del / "deploy-local.compose.yml"
            tmp_del = self.root / "tmp-ed-deleted.json"
            tls_gateway.custom_gateway_overlay(
                effective_path, dur_del, gw_del,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            tls_gateway.custom_gateway_overlay(
                effective_path, tmp_del, gw_del,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_del,
            )
            pending_del = gw_del / tls_gateway._PENDING_ACTIVATION_NAME
            pending_del_bytes = pending_del.read_bytes()
            dur_del.unlink()
            with self.assertRaises(sm.Refusal) as del_err:
                tls_gateway.recover_pending_tls_activation(gw_del)
            self.assertEqual(del_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertFalse(dur_del.exists())
            self.assertEqual(pending_del.read_bytes(), pending_del_bytes)

            # 3. Absent prior durable Compose: unrelated manual file created before recovery must NOT be unlinked.
            gw_abs = self.root / "gw-ed-absent"
            dur_abs_dir = self.root / "dur-ed-absent"
            dur_abs_dir.mkdir(mode=0o700)
            dur_abs = dur_abs_dir / "deploy-local.compose.yml"
            tmp_abs = self.root / "tmp-ed-absent.json"
            res_abs = tls_gateway.custom_gateway_overlay(
                effective_path, tmp_abs, gw_abs,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
                defer_finalize=True, durable_dest=dur_abs,
            )
            manual_bytes = (json.dumps({"services": {"nginx": {"restart": "always"}}}) + "\n").encode("utf-8")
            dur_abs.write_bytes(manual_bytes)
            os.chmod(dur_abs, 0o600)
            pending_abs = gw_abs / tls_gateway._PENDING_ACTIVATION_NAME
            pending_abs_bytes = pending_abs.read_bytes()

            with self.assertRaises(sm.Refusal) as abs_err:
                tls_gateway.recover_pending_tls_activation(gw_abs)
            self.assertEqual(abs_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertTrue(dur_abs.is_file())
            self.assertEqual(dur_abs.read_bytes(), manual_bytes)
            self.assertEqual(pending_abs.read_bytes(), pending_abs_bytes)
            self.assertTrue((Path(res_abs["published"]["release_dir"]) / "server.crt").is_file())

    def test_dl29_recovery_refuses_bind_source_that_is_not_transaction_output(self):
        """A Compose file that only bind-mounts a release path is not transaction-owned."""
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-bind-owner.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        cert_a = self.root / "bind-a.crt"
        key_a = self.root / "bind-a.key"
        cert_b = self.root / "bind-b.crt"
        key_b = self.root / "bind-b.key"
        self._issue_leaf(
            key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        self._issue_leaf(
            key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
        )
        with _system_trust(self.ca_cert):
            gw_abs = self.root / "gw-bind-absent"
            dur_abs = self.root / "dur-bind-absent" / "deploy-local.compose.yml"
            dur_abs.parent.mkdir(mode=0o700)
            res_abs = tls_gateway.custom_gateway_overlay(
                effective_path, self.root / "tmp-bind-absent.json", gw_abs,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
                defer_finalize=True, durable_dest=dur_abs,
            )
            release_crt = Path(res_abs["published"]["release_dir"]) / "server.crt"
            manual = (
                json.dumps({
                    "services": {
                        "reporting": {
                            "image": "example.invalid/reporting:1",
                            "volumes": [f"{release_crt}:/etc/reporting/server.crt:ro"],
                        }
                    }
                }) + "\n"
            ).encode("utf-8")
            dur_abs.write_bytes(manual)
            os.chmod(dur_abs, 0o600)
            pending_abs = gw_abs / tls_gateway._PENDING_ACTIVATION_NAME
            pending_abs_bytes = pending_abs.read_bytes()
            with self.assertRaises(sm.Refusal) as abs_err:
                tls_gateway.recover_pending_tls_activation(gw_abs)
            self.assertEqual(abs_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(dur_abs.read_bytes(), manual)
            self.assertEqual(pending_abs.read_bytes(), pending_abs_bytes)

            gw_pre = self.root / "gw-bind-present"
            dur_pre = gw_pre / "deploy-local.compose.yml"
            tls_gateway.custom_gateway_overlay(
                effective_path, dur_pre, gw_pre,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            prior_bytes = dur_pre.read_bytes()
            res_pre = tls_gateway.custom_gateway_overlay(
                effective_path, self.root / "tmp-bind-present.json", gw_pre,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_pre,
            )
            release_crt_b = Path(res_pre["published"]["release_dir"]) / "server.crt"
            replaced = (
                json.dumps({
                    "services": {
                        "reporting": {
                            "image": "example.invalid/reporting:1",
                            "volumes": [f"{release_crt_b}:/etc/reporting/server.crt:ro"],
                        }
                    }
                }) + "\n"
            ).encode("utf-8")
            self.assertNotEqual(replaced, prior_bytes)
            dur_pre.write_bytes(replaced)
            os.chmod(dur_pre, 0o600)
            pending_pre = gw_pre / tls_gateway._PENDING_ACTIVATION_NAME
            pending_pre_bytes = pending_pre.read_bytes()
            with self.assertRaises(sm.Refusal) as pre_err:
                tls_gateway.recover_pending_tls_activation(gw_pre)
            self.assertEqual(pre_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(dur_pre.read_bytes(), replaced)
            self.assertEqual(pending_pre.read_bytes(), pending_pre_bytes)

    def test_dl29_prune_releases_preserves_unknown_entries_and_supplied_originals(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-prune-preserve.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")

        gw_dir = self.root / "gw-prune-preserve"
        releases_dir = gw_dir / "tls-releases"
        manual_backup = releases_dir / "manual-backup"
        manual_backup.mkdir(parents=True, mode=0o700)
        unknown_prev = releases_dir / "prev-0123456789abcdef"
        unknown_prev.mkdir(mode=0o700)
        (unknown_prev / "key.pem").write_bytes(b"operator-kept-key\n")
        (unknown_prev / "key.pem").chmod(0o600)
        keep_file = manual_backup / "keep.txt"
        keep_file.write_bytes(b"MANUAL-BACKUP-KEEP\n")
        notes_file = releases_dir / "notes.txt"
        notes_file.write_bytes(b"TOP-LEVEL-NOTES\n")

        # Also store user-supplied originals (including server.crt / key.pem names) inside tls-releases/manual-backup/.
        orig_pairs = []
        for idx in range(3):
            k_in = manual_backup / f"orig-{idx}.key"
            c_in = manual_backup / f"orig-{idx}.crt"
            self._issue_leaf(
                k_in, c_in, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert
            )
            orig_pairs.append((k_in, c_in, k_in.read_bytes(), c_in.read_bytes()))
        # Decoy manual-backup/server.crt + key.pem (0600) must also be preserved.
        (manual_backup / "server.crt").write_bytes(orig_pairs[0][3])
        (manual_backup / "key.pem").write_bytes(orig_pairs[0][2])
        os.chmod(manual_backup / "key.pem", 0o600)

        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=orig_pairs[0][1], key_file=orig_pairs[0][0],
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)

            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=orig_pairs[1][1], key_file=orig_pairs[1][0],
            )
            rel_b = Path(res_b["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)

            res_c = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=orig_pairs[2][1], key_file=orig_pairs[2][0],
            )
            rel_c = Path(res_c["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)

            self.assertFalse(rel_a.exists())
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_c / "server.crt").is_file())

            self.assertEqual(keep_file.read_bytes(), b"MANUAL-BACKUP-KEEP\n")
            self.assertEqual(notes_file.read_bytes(), b"TOP-LEVEL-NOTES\n")
            self.assertEqual((manual_backup / "server.crt").read_bytes(), orig_pairs[0][3])
            self.assertEqual((manual_backup / "key.pem").read_bytes(), orig_pairs[0][2])
            for k_in, c_in, k_bytes, c_bytes in orig_pairs:
                self.assertEqual(k_in.read_bytes(), k_bytes)
                self.assertEqual(c_in.read_bytes(), c_bytes)

            # Supplied input files stored under tls-releases remain readable for a subsequent renewal.
            res_renew = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=orig_pairs[2][1], key_file=orig_pairs[2][0],
            )
            self.assertEqual(Path(res_renew["published"]["cert_file"]).read_bytes(), orig_pairs[2][3])
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            prev_keys = []
            for child in releases_dir.iterdir():
                key_path = child / "key.pem"
                if child.is_dir() and child.name.startswith("prev-") and key_path.is_file() and not key_path.is_symlink():
                    prev_keys.append(key_path.read_bytes())
            self.assertNotIn(orig_pairs[0][2], prev_keys)
            self.assertEqual(
                [item for item in prev_keys if item != b"operator-kept-key\n"],
                [],
            )
            self.assertEqual((unknown_prev / "key.pem").read_bytes(), b"operator-kept-key\n")


    def test_dl29_prune_preserves_unowned_hex_dir_with_originals(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-unowned.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gw_dir = self.root / "gw-unowned"
        releases_dir = gw_dir / "tls-releases"
        unowned = releases_dir / ("a" * 32)
        unowned.mkdir(parents=True, mode=0o700)
        k_in = self.root / "unowned.key"
        c_in = self.root / "unowned.crt"
        self._issue_leaf(k_in, c_in, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        # Exactly two files, server.crt + 0600 key.pem, and no ownership record.
        (unowned / "server.crt").write_bytes(c_in.read_bytes())
        (unowned / "key.pem").write_bytes(k_in.read_bytes())
        os.chmod(unowned / "key.pem", 0o600)
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=unowned / "server.crt", key_file=unowned / "key.pem",
            )
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertTrue(unowned.is_dir())
            self.assertEqual((unowned / "server.crt").read_bytes(), c_in.read_bytes())
            self.assertEqual((unowned / "key.pem").read_bytes(), k_in.read_bytes())
            self.assertEqual(sorted(p.name for p in unowned.iterdir()), ["key.pem", "server.crt"])

    def test_dl29_inputs_inside_active_tls_dir_are_refused(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-active-inputs.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gw_dir = self.root / "gw-active-inputs"
        pairs = []
        for idx in range(2):
            k_in = self.root / f"active-{idx}.key"
            c_in = self.root / f"active-{idx}.crt"
            self._issue_leaf(k_in, c_in, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            pairs.append((k_in, c_in))
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[0][1], key_file=pairs[0][0],
            )
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            tls_dir = gw_dir / "tls"
            renewal_crt = tls_dir / "renewal.crt"
            renewal_key = tls_dir / "renewal.key"
            renewal_crt.write_bytes(pairs[1][1].read_bytes())
            renewal_key.write_bytes(pairs[1][0].read_bytes())
            os.chmod(renewal_key, 0o600)
            with self.assertRaises(sm.Refusal) as err_ctx:
                tls_gateway.custom_gateway_overlay(
                    effective_path, ov_durable, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=renewal_crt, key_file=renewal_key,
                )
            self.assertEqual(err_ctx.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual(renewal_crt.read_bytes(), pairs[1][1].read_bytes())
            self.assertEqual(renewal_key.read_bytes(), pairs[1][0].read_bytes())
            notes = tls_dir / "operator-notes.txt"
            notes.write_bytes(b"do not delete\n")
            with self.assertRaises(sm.Refusal) as err_ctx2:
                tls_gateway.custom_gateway_overlay(
                    effective_path, ov_durable, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=pairs[1][1], key_file=pairs[1][0],
                )
            self.assertEqual(err_ctx2.exception.code, "TLS_FILE_UNREADABLE")
            self.assertEqual(notes.read_bytes(), b"do not delete\n")

    def test_dl29_prev_removal_failure_is_reported_and_retry_succeeds(self):
        if os.geteuid() == 0:
            self.fail("prev-* permission regression must run as a non-root user")
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-prev-retry.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        gw_dir = self.root / "gw-prev-retry"
        pairs = []
        for idx in range(2):
            k_in = self.root / f"prev-{idx}.key"
            c_in = self.root / f"prev-{idx}.crt"
            self._issue_leaf(k_in, c_in, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            pairs.append((k_in, c_in))
        ov_durable = gw_dir / "deploy-local.compose.yml"
        releases_dir = gw_dir / "tls-releases"
        with _system_trust(self.ca_cert):
            try:
                tls_gateway.custom_gateway_overlay(
                    effective_path, ov_durable, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=pairs[0][1], key_file=pairs[0][0],
                )
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
                # B displaces A's active tls/ into prev-*, which is still unpruned.
                tls_gateway.custom_gateway_overlay(
                    effective_path, ov_durable, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=pairs[1][1], key_file=pairs[1][0],
                )
                prevs = [p for p in releases_dir.iterdir() if p.is_dir() and p.name.startswith("prev-")]
                self.assertTrue(prevs)
                victim = prevs[0]
                os.chmod(victim, 0o500)
                with self.assertRaises(sm.Refusal) as err_ctx:
                    tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
                self.assertEqual(err_ctx.exception.code, "TLS_RECOVERY_FAILED")
                self.assertTrue(victim.is_dir())
                self.assertIn(victim.name, (releases_dir / ".prev-ownership.json").read_text(encoding="utf-8"))
                os.chmod(victim, 0o700)
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
                self.assertFalse(victim.exists())
            finally:
                for child in releases_dir.iterdir() if releases_dir.exists() else []:
                    if child.is_dir() and child.name.startswith("prev-"):
                        os.chmod(child, 0o700)

    def test_dl29_restart_rollback_preserves_unexpected_live_tls_files(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-unexpected-live.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "ux-a.key"
        cert_a = self.root / "ux-a.crt"
        key_b = self.root / "ux-b.key"
        cert_b = self.root / "ux-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        with _system_trust(self.ca_cert):
            gw_fresh = self.root / "gw-unexpected-fresh"
            durable_dir = self.root / "durable-unexpected-absent"
            durable_dir.mkdir(mode=0o700)
            durable_file = durable_dir / "deploy-local.compose.yml"
            fresh_tmp_dir = self.root / "fresh-unexpected-tmp"
            fresh_tmp_dir.mkdir(mode=0o700)
            tls_gateway.custom_gateway_overlay(
                effective_path, fresh_tmp_dir / "gateway.json", gw_fresh,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
                defer_finalize=True, durable_dest=durable_file,
            )
            self.assertFalse(durable_file.exists())
            shutil.rmtree(fresh_tmp_dir)
            note = gw_fresh / "tls" / "operator-note"
            note.write_bytes(b"keep")
            pending = gw_fresh / tls_gateway._PENDING_ACTIVATION_NAME
            pending_bytes = pending.read_bytes()
            with self.assertRaises(sm.Refusal) as fresh_err:
                tls_gateway.recover_pending_tls_activation(gw_fresh)
            self.assertEqual(fresh_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(note.read_bytes(), b"keep")
            self.assertEqual(pending.read_bytes(), pending_bytes)
            self.assertFalse(durable_file.exists())

            gw_up = self.root / "gw-unexpected-upgrade"
            dur_up = gw_up / "deploy-local.compose.yml"
            tls_gateway.custom_gateway_overlay(
                effective_path, dur_up, gw_up,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_a, key_file=key_a,
            )
            up_tmp = self.root / "upgrade-unexpected-tmp"
            up_tmp.mkdir(mode=0o700)
            tls_gateway.custom_gateway_overlay(
                effective_path, up_tmp / "gateway.json", gw_up,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
                defer_finalize=True, durable_dest=dur_up,
            )
            shutil.rmtree(up_tmp)
            upgrade_note = gw_up / "tls" / "operator-note"
            upgrade_note.write_bytes(b"keep-upgrade")
            pending_up = gw_up / tls_gateway._PENDING_ACTIVATION_NAME
            pending_up_bytes = pending_up.read_bytes()
            durable_bytes = dur_up.read_bytes()
            with self.assertRaises(sm.Refusal) as up_err:
                tls_gateway.recover_pending_tls_activation(gw_up)
            self.assertEqual(up_err.exception.code, "TLS_RECOVERY_FAILED")
            self.assertEqual(upgrade_note.read_bytes(), b"keep-upgrade")
            self.assertEqual(pending_up.read_bytes(), pending_up_bytes)
            self.assertEqual(dur_up.read_bytes(), durable_bytes)

    def test_dl29_stale_ownership_does_not_prune_replacement_or_extra_prev_files(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-stale-own.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        pairs = []
        for idx in range(3):
            key = self.root / f"own-{idx}.key"
            cert = self.root / f"own-{idx}.crt"
            self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            pairs.append((key, cert))
        gw_dir = self.root / "gw-stale-own"
        releases_dir = gw_dir / "tls-releases"
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[0][1], key_file=pairs[0][0],
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            res_b = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[1][1], key_file=pairs[1][0],
            )
            prevs = [p for p in releases_dir.iterdir() if p.is_dir() and p.name.startswith("prev-")]
            self.assertTrue(prevs)
            victim = prevs[0]
            (victim / "operator-note").write_bytes(b"keep-prev")
            with redirect_stderr(io.StringIO()) as diagnostics:
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertIn("TLS_CLEANUP_WARNING: preserved tampered or unverified backup directory",
                          diagnostics.getvalue())
            self.assertIn(victim.name, diagnostics.getvalue())
            self.assertTrue(victim.is_dir())
            self.assertEqual((victim / "operator-note").read_bytes(), b"keep-prev")
            prev_ledger = json.loads((releases_dir / ".prev-ownership.json").read_text(encoding="utf-8"))
            self.assertNotIn(victim.name, [item.get("name") for item in prev_ledger.get("entries") or []])

            rel_b = Path(res_b["published"]["release_dir"]).resolve()
            res_c = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[2][1], key_file=pairs[2][0],
            )
            rel_c = Path(res_c["published"]["release_dir"]).resolve()
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertFalse(rel_a.exists())
            rel_a.mkdir(mode=0o700)
            shutil.copyfile(pairs[1][1], rel_a / "server.crt")
            shutil.copyfile(pairs[1][0], rel_a / "key.pem")
            os.chmod(rel_a / "key.pem", 0o600)
            os.chmod(rel_a / "server.crt", 0o644)
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertTrue((rel_a / "server.crt").is_file())
            self.assertEqual((rel_a / "key.pem").read_bytes(), pairs[1][0].read_bytes())
            release_ledger = json.loads((releases_dir / ".release-ownership.json").read_text(encoding="utf-8"))
            owned_names = [item.get("name") for item in release_ledger.get("entries") or []]
            self.assertNotIn(rel_a.name, owned_names)
            self.assertTrue((rel_b / "server.crt").is_file())
            self.assertTrue((rel_c / "server.crt").is_file())

    def test_dl29_relative_destination_leaves_fresh_gateway_absent(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-rel-dest.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key = self.root / "rel-dest.key"
        cert = self.root / "rel-dest.crt"
        self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        gw_fresh = self.root / "gw-rel-dest"
        durable = self.root / "durable-rel-dest" / "deploy-local.compose.yml"
        durable.parent.mkdir(mode=0o700)
        cwd = os.getcwd()
        with _system_trust(self.ca_cert):
            try:
                os.chdir(self.root)
                with self.assertRaises(sm.Refusal) as err_ctx:
                    tls_gateway.custom_gateway_overlay(
                        effective_path, Path("gateway.json"), gw_fresh,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert, key_file=key,
                        defer_finalize=True, durable_dest=durable,
                    )
                self.assertEqual(err_ctx.exception.code, "TLS_ARGUMENT_INVALID")
                self.assertFalse(gw_fresh.exists())
                self.assertFalse((self.root / "gateway.json").exists())
                self.assertFalse(durable.exists())
            finally:
                os.chdir(cwd)

    def test_dl29_publish_material_recovery_preserves_unexpected_live_tls_files(self):
        key_b = self.root / "mat-ux-b.key"
        cert_b = self.root / "mat-ux-b.crt"
        self._issue_leaf(key_b, cert_b, "IP:127.0.0.1", ca_key=self.ca_key, ca_cert=self.ca_cert)

        def crash_after_incoming(gw_dir, result, expected_rc):
            child_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
from deploy_local.py import tls_gateway
gw_dir = Path({str(gw_dir)!r})
real_replace = os.replace
def crash_replace(src, dst):
    real_replace(src, dst)
    src_p = Path(src)
    dst_p = Path(dst)
    if (
        src_p.parent == gw_dir
        and src_p.name.startswith(".tls-next-")
        and dst_p == gw_dir / "tls"
    ):
        os._exit({expected_rc})
os.replace = crash_replace
tls_gateway.publish_custom_material(gw_dir, {result!r})
"""
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", child_code],
                env=dict(os.environ, TMPDIR=str(self.root)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, expected_rc, proc.stderr + proc.stdout)

        gw_up = self.root / "gw-mat-unexpected-upgrade"
        res_a = tls_gateway.custom_preflight(self.cert, self.key, "127.0.0.1", ca_file=self.ca_cert)
        pub_a = tls_gateway.publish_custom_material(gateway_dir=gw_up, result=res_a)
        cert_a_bytes = Path(pub_a["cert_file"]).read_bytes()
        key_a_bytes = Path(pub_a["key_file"]).read_bytes()
        res_b = tls_gateway.custom_preflight(cert_b, key_b, "127.0.0.1", ca_file=self.ca_cert)
        crash_after_incoming(gw_up, res_b, 97)
        pending_up = gw_up / tls_gateway._PENDING_ACTIVATION_NAME
        pending_up_bytes = pending_up.read_bytes()
        note_up = gw_up / "tls" / "operator-note"
        note_up.write_bytes(b"keep")
        live_b = (gw_up / "tls" / "server.crt").read_bytes()
        prevs = [p for p in (gw_up / "tls-releases").iterdir() if p.is_dir() and p.name.startswith("prev-")]
        self.assertTrue(prevs)
        prev_bytes = (prevs[0] / "server.crt").read_bytes()
        with self.assertRaises(sm.Refusal) as up_err:
            tls_gateway.recover_pending_tls_activation(gw_up)
        self.assertEqual(up_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(note_up.read_bytes(), b"keep")
        self.assertEqual((gw_up / "tls" / "server.crt").read_bytes(), live_b)
        self.assertEqual(pending_up.read_bytes(), pending_up_bytes)
        self.assertEqual((prevs[0] / "server.crt").read_bytes(), prev_bytes)
        self.assertEqual(prev_bytes, cert_a_bytes)
        self.assertEqual((prevs[0] / "key.pem").read_bytes(), key_a_bytes)

        gw_fresh = self.root / "gw-mat-unexpected-fresh"
        crash_after_incoming(gw_fresh, res_a, 97)
        pending_fresh = gw_fresh / tls_gateway._PENDING_ACTIVATION_NAME
        pending_fresh_bytes = pending_fresh.read_bytes()
        note_fresh = gw_fresh / "tls" / "operator-note"
        note_fresh.write_bytes(b"keep-fresh")
        live_fresh = (gw_fresh / "tls" / "server.crt").read_bytes()
        with self.assertRaises(sm.Refusal) as fresh_err:
            tls_gateway.recover_pending_tls_activation(gw_fresh)
        self.assertEqual(fresh_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(note_fresh.read_bytes(), b"keep-fresh")
        self.assertEqual((gw_fresh / "tls" / "server.crt").read_bytes(), live_fresh)
        self.assertEqual(pending_fresh.read_bytes(), pending_fresh_bytes)

        gw_q = self.root / "gw-mat-unexpected-quarantine"
        tls_gateway.publish_custom_material(gateway_dir=gw_q, result=res_a)
        crash_after_incoming(gw_q, res_b, 97)
        pending_q = gw_q / tls_gateway._PENDING_ACTIVATION_NAME
        record_q = json.loads(pending_q.read_text(encoding="utf-8"))
        quarantine = Path(record_q["failed_dir"])
        os.replace(gw_q / "tls", quarantine)
        record_q["phase"] = "rolling_back"
        pending_q.write_text(json.dumps(record_q) + "\n", encoding="utf-8")
        note_q = quarantine / "operator-note"
        note_q.write_bytes(b"keep-quarantine")
        pending_q_bytes = pending_q.read_bytes()
        prev_q = Path(record_q["previous_dir"])
        prev_q_bytes = (prev_q / "server.crt").read_bytes()
        with self.assertRaises(sm.Refusal) as q_err:
            tls_gateway.recover_pending_tls_activation(gw_q)
        self.assertEqual(q_err.exception.code, "TLS_RECOVERY_FAILED")
        self.assertEqual(note_q.read_bytes(), b"keep-quarantine")
        self.assertEqual(pending_q.read_bytes(), pending_q_bytes)
        self.assertEqual((prev_q / "server.crt").read_bytes(), prev_q_bytes)
        self.assertFalse((gw_q / "tls").exists())

    def test_dl29_rollback_refuses_changed_release_and_gateway_trees(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-changed-release.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key = self.root / "chg-rel.key"
        cert = self.root / "chg-rel.crt"
        self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        with _system_trust(self.ca_cert):
            for label, field in (("release", "release_dir"), ("gateway", "gateway_release_dir")):
                with self.subTest(tree=label):
                    gw_fresh = self.root / f"gw-changed-{label}"
                    durable_dir = self.root / f"durable-changed-{label}"
                    durable_dir.mkdir(mode=0o700)
                    durable_file = durable_dir / "deploy-local.compose.yml"
                    fresh_tmp_dir = self.root / f"fresh-changed-{label}"
                    fresh_tmp_dir.mkdir(mode=0o700)
                    tls_gateway.custom_gateway_overlay(
                        effective_path, fresh_tmp_dir / "gateway.json", gw_fresh,
                        "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                        cert_file=cert, key_file=key,
                        defer_finalize=True, durable_dest=durable_file,
                    )
                    self.assertFalse(durable_file.exists())
                    shutil.rmtree(fresh_tmp_dir)
                    pending = gw_fresh / tls_gateway._PENDING_ACTIVATION_NAME
                    record = json.loads(pending.read_text(encoding="utf-8"))
                    note = Path(record[field]) / "operator-note"
                    note.write_bytes(b"keep")
                    pending_bytes = pending.read_bytes()
                    live_bytes = (gw_fresh / "tls" / "server.crt").read_bytes()
                    with self.assertRaises(sm.Refusal) as err:
                        tls_gateway.recover_pending_tls_activation(gw_fresh)
                    self.assertEqual(err.exception.code, "TLS_RECOVERY_FAILED")
                    self.assertEqual(note.read_bytes(), b"keep")
                    self.assertEqual(pending.read_bytes(), pending_bytes)
                    self.assertEqual((gw_fresh / "tls" / "server.crt").read_bytes(), live_bytes)
                    self.assertFalse(durable_file.exists())

    def test_dl29_prune_retires_removed_release_ownership_names(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-retire-own.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        pairs = []
        for idx in range(3):
            key = self.root / f"retire-{idx}.key"
            cert = self.root / f"retire-{idx}.crt"
            self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            pairs.append((key, cert))
        gw_dir = self.root / "gw-retire-own"
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            published = []
            for key, cert in pairs:
                res = tls_gateway.custom_gateway_overlay(
                    effective_path, ov_durable, gw_dir,
                    "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                    cert_file=cert, key_file=key,
                )
                published.append(Path(res["published"]["release_dir"]).resolve())
                tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            surviving = {
                path.name
                for path in (gw_dir / "tls-releases").iterdir()
                if path.is_dir() and not path.name.startswith("prev-") and not path.name.startswith(".")
            }
            ledger = json.loads((gw_dir / "tls-releases" / ".release-ownership.json").read_text(encoding="utf-8"))
            owned = {entry["name"] for entry in ledger.get("entries") or []}
            self.assertEqual(owned, surviving)
            self.assertNotIn(published[0].name, owned)
            self.assertFalse(published[0].exists())
            self.assertIn(published[2].name, owned)
            self.assertTrue(published[2].is_dir())

    def test_dl29_wizard_restore_tls_backup_runs_after_finalize_clears_journal(self):
        effective_path = self.root / "effective-wiz-restore.json"
        effective_path.write_text(json.dumps(self._effective_storage_model()), encoding="utf-8")
        key_a = self.root / "wiz-rst-a.key"
        cert_a = self.root / "wiz-rst-a.crt"
        key_b = self.root / "wiz-rst-b.key"
        cert_b = self.root / "wiz-rst-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        hashed_dir = str(Path(self.ca_cert).parent / "hashed-certs")
        with _system_trust(self.ca_cert):
            gw_dir = self.root / "wiz-rst-gw"
            gw_dir.mkdir(mode=0o700)
            state_dir = self.root / "wiz-rst-state"
            tmp_a = self.root / "wiz-rst-tmp-a"
            tmp_a.mkdir(mode=0o700)
            ok_a = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_a,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_a,
                key_file=key_a,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
            )
            self.assertEqual(ok_a.returncode, 0, ok_a.stderr + ok_a.stdout)
            overlay_a_bytes = (gw_dir / "deploy-local.compose.yml").read_bytes()
            extra_script = """
eval "orig_dl29_run_tls_gateway() $(declare -f dl29_run_tls_gateway | tail -n +2)"
dl29_run_tls_gateway() {
  if [[ "${1:-}" == "finalize-gateway" ]]; then
    orig_dl29_run_tls_gateway "$@" >/dev/null || return $?
    if [[ -e "${GATEWAY_DIR}/.tls-activation.pending.json" || -L "${GATEWAY_DIR}/.tls-activation.pending.json" ]]; then
      echo "finalize left the pending journal in place" >&2
      return 1
    fi
    printf '%s\\n' 'not-json'
    return 0
  fi
  orig_dl29_run_tls_gateway "$@"
}
"""
            tmp_b = self.root / "wiz-rst-tmp-b"
            tmp_b.mkdir(mode=0o700)
            fail_b = self._run_apply_stack_custom_script(
                gw_dir=gw_dir,
                tmp_dir=tmp_b,
                state_dir=state_dir,
                effective_path=effective_path,
                cert_file=cert_b,
                key_file=key_b,
                ca_file=self.ca_cert,
                hashed_dir=hashed_dir,
                extra_script=extra_script,
            )
            self.assertNotEqual(fail_b.returncode, 0, fail_b.stdout + fail_b.stderr)
            self.assertFalse((gw_dir / tls_gateway._PENDING_ACTIVATION_NAME).exists())
            self.assertEqual((gw_dir / "tls" / "server.crt").read_bytes(), cert_a.read_bytes())
            self.assertEqual((gw_dir / "tls" / "key.pem").read_bytes(), key_a.read_bytes())
            self.assertEqual((gw_dir / "deploy-local.compose.yml").read_bytes(), overlay_a_bytes)

    def test_dl29_marked_release_replacement_is_preserved_on_prune(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-marked-replace.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        pairs = []
        for idx in range(3):
            key = self.root / f"marked-{idx}.key"
            cert = self.root / f"marked-{idx}.crt"
            self._issue_leaf(key, cert, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
            pairs.append((key, cert))
        gw_dir = self.root / "gw-marked-replace"
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            res_a = tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[0][1], key_file=pairs[0][0],
            )
            rel_a = Path(res_a["published"]["release_dir"]).resolve()
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[1][1], key_file=pairs[1][0],
            )
            (rel_a / "key.pem").write_bytes(pairs[1][0].read_bytes())
            os.chmod(rel_a / "key.pem", 0o600)
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=pairs[2][1], key_file=pairs[2][0],
            )
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertTrue(rel_a.is_dir())
            self.assertEqual((rel_a / "key.pem").read_bytes(), pairs[1][0].read_bytes())
            self.assertTrue((rel_a / ".tls-release.json").is_file())

    def test_dl29_legacy_ledger_release_is_pruned_after_upgrade(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-legacy-ledger.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "legacy-ledger-a.key"
        cert_a = self.root / "legacy-ledger-a.crt"
        key_b = self.root / "legacy-ledger-b.key"
        cert_b = self.root / "legacy-ledger-b.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        gw_dir = self.root / "gw-legacy-ledger"
        releases_dir = gw_dir / "tls-releases"
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_b, key_file=key_b,
            )
            legacy = releases_dir / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            legacy.mkdir(mode=0o700)
            (legacy / "server.crt").write_bytes(cert_a.read_bytes())
            (legacy / "key.pem").write_bytes(key_a.read_bytes())
            os.chmod(legacy / "key.pem", 0o600)
            os.chmod(legacy / "server.crt", 0o644)
            files = tls_gateway._dir_digests(legacy)
            ledger_path = releases_dir / ".release-ownership.json"
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            ledger.setdefault("entries", []).append({
                "name": legacy.name,
                "key_sha256": files["key.pem"],
                "files": files,
            })
            ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertFalse(legacy.exists())
            owned = {
                entry["name"]
                for entry in json.loads(ledger_path.read_text(encoding="utf-8")).get("entries") or []
            }
            self.assertNotIn(legacy.name, owned)

    def test_dl29_committed_legacy_replacement_survives_prune(self):
        model = self._effective_overlay_model()
        effective_path = self.root / "effective-legacy-replace.json"
        effective_path.write_text(json.dumps(model), encoding="utf-8")
        key_a = self.root / "legacy-replace-a.key"
        cert_a = self.root / "legacy-replace-a.crt"
        key_b = self.root / "legacy-replace-b.key"
        cert_b = self.root / "legacy-replace-b.crt"
        key_c = self.root / "legacy-replace-c.key"
        cert_c = self.root / "legacy-replace-c.crt"
        self._issue_leaf(key_a, cert_a, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_b, cert_b, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        self._issue_leaf(key_c, cert_c, "IP:192.0.2.10,DNS:gateway.example.test", ca_key=self.ca_key, ca_cert=self.ca_cert)
        gw_dir = self.root / "gw-legacy-replace"
        releases_dir = gw_dir / "tls-releases"
        legacy = releases_dir / "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        legacy.mkdir(parents=True, mode=0o700)
        (legacy / "server.crt").write_bytes(cert_a.read_bytes())
        (legacy / "key.pem").write_bytes(key_a.read_bytes())
        os.chmod(legacy / "key.pem", 0o600)
        os.chmod(legacy / "server.crt", 0o644)
        tls_dir = gw_dir / "tls"
        tls_dir.mkdir(mode=0o700)
        (tls_dir / "server.crt").write_bytes(cert_a.read_bytes())
        (tls_dir / "key.pem").write_bytes(key_a.read_bytes())
        os.chmod(tls_dir / "key.pem", 0o600)
        (gw_dir / tls_gateway._COMMITTED_STATE_NAME).write_text(
            json.dumps({"current": str(legacy.resolve()), "previous": None, "replaced_sources": []}),
            encoding="utf-8",
        )
        files = tls_gateway._dir_digests(legacy)
        (releases_dir / ".release-ownership.json").write_text(
            json.dumps({"entries": [{"name": legacy.name, "key_sha256": files["key.pem"], "files": files}]}),
            encoding="utf-8",
        )
        (legacy / "server.crt").write_bytes(cert_b.read_bytes())
        (legacy / "key.pem").write_bytes(key_b.read_bytes())
        os.chmod(legacy / "key.pem", 0o600)
        ov_durable = gw_dir / "deploy-local.compose.yml"
        with _system_trust(self.ca_cert):
            tls_gateway.custom_gateway_overlay(
                effective_path, ov_durable, gw_dir,
                "192.0.2.10", "gateway.example.test", "8443", "9443", "10443",
                cert_file=cert_c, key_file=key_c,
            )
            tls_gateway.prune_tls_releases(gw_dir, overlay_path=ov_durable)
            self.assertTrue(legacy.is_dir())
            self.assertEqual((legacy / "server.crt").read_bytes(), cert_b.read_bytes())
            self.assertEqual((legacy / "key.pem").read_bytes(), key_b.read_bytes())
            self.assertFalse((legacy / ".tls-release.json").exists())


if __name__ == "__main__":
    unittest.main()
