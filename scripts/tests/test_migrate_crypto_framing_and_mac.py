"""Wave 5D Part 2: DL-110 Ed25519, PBKDF2 framing and payload MAC."""
import hashlib
import hmac
import io
import os
import resource
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import migrator as mg

ed25519 = None
if (_SCRIPTS / "deploy_local" / "py" / "ed25519_stdlib.py").is_file():
    from deploy_local.py import ed25519_stdlib as ed25519

RFC8032_VECTORS = (
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)

FIXED_K_ENC = bytes.fromhex("0a00ff" + "01" * 29)
ALT_K_ENC = bytes.fromhex("0a02ff" + "01" * 29)
LAST_CHAR_K_ENC = FIXED_K_ENC[:-1] + bytes([FIXED_K_ENC[-1] ^ 0x01])
KNOWN_ENC_SALT = bytes.fromhex("0001020304050607")
KNOWN_PLAINTEXT = b"fixed"
KNOWN_CIPHERTEXT = bytes.fromhex("7e4a317b11efb836b7cb499c8d45a2af")
KNOWN_LAST_CHAR_CIPHERTEXT = bytes.fromhex("587c5ed239f1dc75df9777f3d9449ca7")
GUIDE_TOKENS = (
    "ed25519_stdlib.py",
    "Ed25519",
    "600,000",
    "PBKDF2",
    "pass fd:",
    "K_enc",
    "K_enc.hex().encode(\"ascii\")",
    "u32be",
    "final_snapshot_sha256",
    "mega2-payload-v1",
    "HMAC-SHA256",
    "source_grant_key_sha256",
    "MIGRATE_EXPORT_NOT_YET_ENABLED",
)


def bare_ciphertext(ciphertext, salt):
    data = bytes(ciphertext)
    if data.startswith(b"Salted__"):
        if data[8:16] != bytes(salt):
            raise AssertionError("Salted__ header salt does not match -S")
        return data[16:]
    return data


def independent_payload_mac(k_mac, plaintext):
    return hmac.new(
        bytes(k_mac), b"mega2-payload-v1\x00" + bytes(plaintext), hashlib.sha256,
    ).hexdigest()


def independent_outer_mac(k_mac, canonical, master_salt, enc_salt, raw_ciphertext, snapshot):
    body = (
        len(canonical).to_bytes(4, "big")
        + bytes(canonical)
        + bytes(master_salt)
        + bytes(enc_salt)
        + bytes(raw_ciphertext)
        + bytes.fromhex(str(snapshot))
    )
    return hmac.new(bytes(k_mac), body, hashlib.sha256).hexdigest()


def openssl_with_salted_header(argv, data, line):
    """Drive real openssl, presenting one Salted__ layout on any host.

    LibreSSL and OpenSSL 1.1.1 already emit a `Salted__` header for `-S`, while
    OpenSSL 3/4 emit bare ciphertext. The fixture normalizes both so the helper
    never stacks a second header on a header-emitting host.
    """
    salt = bytes.fromhex(argv[argv.index("-S") + 1])
    decrypt = "-d" in argv
    payload = bytes(data)
    if decrypt:
        if len(payload) < 16 or payload[:8] != b"Salted__" or payload[8:16] != salt:
            raise AssertionError("decrypt input is missing the restored Salted__ header")
        payload = payload[16:]
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, bytes(line))
        os.close(write_fd)
        write_fd = None
        real_argv = list(argv)
        real_argv[real_argv.index("-pass") + 1] = "fd:%d" % read_fd
        proc = subprocess.run(
            real_argv, input=payload, capture_output=True, pass_fds=(read_fd,),
        )
    finally:
        if write_fd is not None:
            os.close(write_fd)
        os.close(read_fd)
    if proc.returncode != 0:
        raise mg.MigrateError(
            "OPENSSL_CIPHER_FAILED",
            (proc.stderr or b"").decode("utf-8", "replace").strip(),
        )
    if decrypt:
        return proc.stdout
    emitted = proc.stdout
    if len(emitted) >= 16 and emitted[:8] == b"Salted__" and emitted[8:16] == salt:
        # The host already wrote the header; drop it before re-adding exactly one.
        emitted = emitted[16:]
    return b"Salted__" + salt + emitted


def secret_scalar(seed):
    digest = hashlib.sha512(bytes(seed)).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar


class D110Ed25519Tests(unittest.TestCase):
    def test_dl110_ed25519_stdlib_passes_rfc8032_seven_one_vectors(self):
        for seed_hex, public_hex, message_hex, signature_hex in RFC8032_VECTORS:
            seed = bytes.fromhex(seed_hex)
            message = bytes.fromhex(message_hex)
            public_key = ed25519.public_key_from_seed(seed)
            self.assertEqual(public_key.hex(), public_hex)
            signature = ed25519.sign(seed, message)
            self.assertEqual(signature.hex(), signature_hex)
            self.assertTrue(ed25519.verify(public_key, message, signature))
            self.assertFalse(ed25519.verify(public_key, message + b"\x00", signature))
            flipped = signature[:-1] + bytes([signature[-1] ^ 0x01])
            self.assertFalse(ed25519.verify(public_key, message, flipped))
            self.assertEqual(ed25519.SIGNATURE_BYTES, 64)

    def test_dl110_ed25519_rejects_s_plus_l_small_order_and_noncanonical_y(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        message = b"dl110-strict"
        public_key = ed25519.public_key_from_seed(seed)
        signature = ed25519.sign(seed, message)
        self.assertTrue(ed25519.verify(public_key, message, signature))
        s_value = int.from_bytes(signature[32:], "little")
        malleable = signature[:32] + (s_value + ed25519.GROUP_L).to_bytes(32, "little")
        self.assertGreaterEqual(s_value + ed25519.GROUP_L, ed25519.GROUP_L)
        self.assertFalse(ed25519.verify(public_key, message, malleable))

        identity = b"\x01" + b"\x00" * 31
        challenge = int.from_bytes(
            hashlib.sha512(identity + public_key + message).digest(), "little",
        ) % ed25519.GROUP_L
        forged_s = (challenge * secret_scalar(seed)) % ed25519.GROUP_L
        forged = identity + forged_s.to_bytes(32, "little")
        self.assertTrue(ed25519.is_small_order(ed25519.decode_point(identity)))
        self.assertFalse(ed25519.verify(public_key, message, forged))

        noncanonical = ed25519.FIELD_P.to_bytes(32, "little")
        with self.assertRaises(ValueError):
            ed25519.decode_point(noncanonical)
        self.assertFalse(ed25519.verify(noncanonical, message, signature))
        self.assertFalse(
            ed25519.verify(public_key, message, noncanonical + signature[32:]),
        )

        # A small-order public key with R = r*B and S = r would verify for any
        # message if `is_small_order(point_a)` were dropped.
        identity_key = b"\x01" + b"\x00" * 31
        forged_scalar = 12345
        r_point = ed25519.encode_point(ed25519.scalar_mult(ed25519.BASE_POINT, forged_scalar))
        identity_sig = r_point + forged_scalar.to_bytes(32, "little")
        self.assertTrue(ed25519.is_small_order(ed25519.decode_point(identity_key)))
        self.assertFalse(ed25519.verify(identity_key, b"any message", identity_sig))
        self.assertFalse(ed25519.verify(identity_key, message, identity_sig))

    def test_dl110_grant_key_manager_writes_0600_and_fingerprint(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            key_path = mg.grant_key_path(root)
            result = mg.write_grant_key_file(key_path, seed)
            self.assertEqual(result["mode"], 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
            loaded = mg.load_grant_key(root)
            self.assertEqual(loaded["seed"], seed)
            self.assertEqual(loaded["source_grant_key_sha256"], result["source_grant_key_sha256"])
            self.assertEqual(
                loaded["source_grant_key_sha256"],
                hashlib.sha256(bytes.fromhex(RFC8032_VECTORS[0][1])).hexdigest(),
            )
            view = mg.grant_public_view(root)
            self.assertEqual(view["source_grant_key_sha256"], result["source_grant_key_sha256"])
            self.assertIn("BEGIN PUBLIC KEY", view["source_grant_pubkey_pem"])

    def test_dl110_grant_key_write_refuses_replace_short_write_and_cleans_temp(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            key_path = mg.grant_key_path(root)
            synced = []

            def tracking_fsync(fd):
                synced.append(fd)
                return os.fsync(fd)

            def one_byte_write(fd, data):
                return os.write(fd, bytes(data)[:1])

            mg.write_grant_key_file(
                key_path, seed, write_fn=one_byte_write, fsync_fn=tracking_fsync,
            )
            self.assertTrue(synced)
            original = key_path.read_bytes()
            self.assertEqual(original, seed.hex().encode("ascii") + b"\n")
            with self.assertRaises(FileExistsError):
                mg.write_grant_key_file(key_path, bytes(32))
            self.assertEqual(key_path.read_bytes(), original)
            self.assertEqual(list(root.glob(".cutover-grant-signing.key.*")), [])

            other = Path(tmp) / "other"
            other_key = mg.grant_key_path(other)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.write_grant_key_file(other_key, seed, write_fn=lambda fd, data: 0)
            self.assertEqual(caught.exception.code, "GRANT_KEY_WRITE_SHORT")
            self.assertFalse(other_key.exists())
            self.assertEqual(list(other.glob(".cutover-grant-signing.key.*")), [])

            failed = Path(tmp) / "failed"
            failed_key = mg.grant_key_path(failed)
            with mock.patch.object(mg.os, "link", side_effect=OSError(28, "No space left on device")):
                with self.assertRaises(OSError):
                    mg.write_grant_key_file(failed_key, seed)
            self.assertFalse(failed_key.exists())
            self.assertEqual(list(failed.glob(".cutover-grant-signing.key.*")), [])

            interrupted = Path(tmp) / "interrupted"
            interrupted_key = mg.grant_key_path(interrupted)

            def boom(fd):
                raise KeyboardInterrupt()

            with self.assertRaises(KeyboardInterrupt):
                mg.write_grant_key_file(interrupted_key, seed, fsync_fn=boom)
            self.assertFalse(interrupted_key.exists())
            self.assertEqual(list(interrupted.glob(".cutover-grant-signing.key.*")), [])

    def test_dl110_grant_key_load_rejects_symlink_mode_and_loose_directory(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            other = Path(tmp) / "other"
            mg.write_grant_key_file(mg.grant_key_path(other), seed)
            root.mkdir(mode=0o700)
            os.chmod(root, 0o700)
            mg.grant_key_path(root).symlink_to(mg.grant_key_path(other).absolute())
            with self.assertRaises(mg.MigrateError) as caught:
                mg.load_grant_key(root)
            self.assertEqual(caught.exception.code, "GRANT_KEY_MODE")

            loose = Path(tmp) / "loose"
            loose_key = mg.grant_key_path(loose)
            mg.write_grant_key_file(loose_key, seed)
            os.chmod(loose_key, 0o644)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.load_grant_key(loose)
            self.assertEqual(caught.exception.code, "GRANT_KEY_MODE")

            wide = Path(tmp) / "wide"
            wide_key = mg.grant_key_path(wide)
            mg.write_grant_key_file(wide_key, seed)
            os.chmod(wide, 0o755)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.load_grant_key(wide)
            self.assertEqual(caught.exception.code, "AUTHORITY_DIR_MODE")


class D110KeyAndCipherTests(unittest.TestCase):
    def test_dl110_master_kdf_is_pinned_at_600000_iterations(self):
        salt = bytes(range(16))
        k_enc, k_mac = mg.derive_master_keys(b"passphrase", salt)
        self.assertEqual(len(k_enc), 32)
        self.assertEqual(len(k_mac), 32)
        self.assertNotEqual(k_enc, k_mac)
        self.assertEqual(mg.KDF_ITERS, 600000)
        expected = hashlib.pbkdf2_hmac("sha256", b"passphrase", salt, 600000, 64)
        self.assertEqual(k_enc + k_mac, expected)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.derive_master_keys(b"passphrase", salt, iters=1000)
        self.assertEqual(caught.exception.code, "KDF_ITERS_PINNED")
        other_enc, other_mac = mg.derive_master_keys(b"different", salt)
        self.assertNotEqual(other_enc, k_enc)
        self.assertNotEqual(other_mac, k_mac)

    def test_dl110_passphrase_line_is_64_hex_characters_plus_newline(self):
        line = mg.passphrase_line(FIXED_K_ENC)
        self.assertEqual(len(line), 65)
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line[:64], FIXED_K_ENC.hex().encode("ascii"))
        self.assertEqual(mg.passphrase_line(ALT_K_ENC)[:64], ALT_K_ENC.hex().encode("ascii"))
        self.assertNotEqual(mg.passphrase_line(FIXED_K_ENC), mg.passphrase_line(ALT_K_ENC))
        self.assertNotEqual(mg.passphrase_line(FIXED_K_ENC), mg.passphrase_line(LAST_CHAR_K_ENC))
        self.assertEqual(mg.passphrase_line(LAST_CHAR_K_ENC)[63:64], b"0")
        self.assertNotIn(FIXED_K_ENC.hex().encode("ascii"), line[64:])

    def test_dl110_openssl_fd_pipe_carries_only_k_enc_hex(self):
        captured = {}

        def fake_run(argv, data, line):
            captured["argv"] = list(argv)
            captured["data"] = bytes(data)
            captured["line"] = bytes(line)
            return b"\x00" * 16

        k_enc, k_mac = mg.derive_master_keys(b"pass", bytes(range(16)))
        enc_salt = bytes(range(8))
        result = mg.openssl_cipher_stream(
            "encrypt", b"plaintext", k_enc, enc_salt, run=fake_run,
        )
        self.assertEqual(result, b"\x00" * 16)
        self.assertEqual(captured["data"], b"plaintext")
        line = captured["line"]
        self.assertEqual(line, k_enc.hex().encode("ascii") + b"\n")
        self.assertEqual(len(line.splitlines()[0]), 64)
        self.assertEqual(line.decode("ascii").strip(), line.decode("ascii").strip().lower())
        self.assertNotIn(k_mac.hex(), line.decode("ascii"))
        self.assertEqual(
            captured["argv"],
            [
                "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "1", "-md", "sha256",
                "-S", enc_salt.hex(), "-pass", "fd:3",
            ],
        )
        joined = " ".join(captured["argv"])
        self.assertNotIn(k_enc.hex(), joined)
        self.assertNotIn("passphrase", joined)

    def test_dl110_real_pipe_path_writes_only_the_k_enc_line(self):
        captured = {}

        def fake_run(argv, input=None, capture_output=None, pass_fds=()):
            captured["argv"] = list(argv)
            captured["fd"] = os.read(pass_fds[0], 128)

            class Proc:
                returncode = 0
                stdout = b"\x11" * 16
                stderr = b""

            return Proc()

        k_enc, k_mac = mg.derive_master_keys(b"pass", bytes(range(16)))
        with mock.patch.object(mg.subprocess, "run", fake_run):
            result = mg.openssl_cipher_stream("encrypt", b"plaintext", k_enc, bytes(range(8)))
        self.assertEqual(result, b"\x11" * 16)
        self.assertEqual(captured["fd"], k_enc.hex().encode("ascii") + b"\n")
        self.assertNotIn(k_mac.hex().encode("ascii"), captured["fd"])
        self.assertNotIn(k_enc.hex(), " ".join(captured["argv"]))
        self.assertEqual(captured["argv"][captured["argv"].index("-iter") + 1], "1")
        self.assertEqual(captured["argv"][captured["argv"].index("-md") + 1], "sha256")
        self.assertIn("-aes-256-cbc", captured["argv"])
        self.assertTrue(captured["argv"][captured["argv"].index("-pass") + 1].startswith("fd:"))

    def test_dl110_fixed_k_enc_vector_round_trips_and_last_character_changes_ciphertext(self):
        first = mg.openssl_cipher_stream("encrypt", KNOWN_PLAINTEXT, FIXED_K_ENC, KNOWN_ENC_SALT)
        second = mg.openssl_cipher_stream("encrypt", KNOWN_PLAINTEXT, FIXED_K_ENC, KNOWN_ENC_SALT)
        self.assertEqual(first, second)
        self.assertEqual(bare_ciphertext(first, KNOWN_ENC_SALT), KNOWN_CIPHERTEXT)
        decrypted = mg.openssl_cipher_stream("decrypt", first, FIXED_K_ENC, KNOWN_ENC_SALT)
        self.assertEqual(decrypted, KNOWN_PLAINTEXT)
        alternate = mg.openssl_cipher_stream("encrypt", KNOWN_PLAINTEXT, ALT_K_ENC, KNOWN_ENC_SALT)
        self.assertNotEqual(bare_ciphertext(alternate, KNOWN_ENC_SALT), KNOWN_CIPHERTEXT)
        last = mg.openssl_cipher_stream(
            "encrypt", KNOWN_PLAINTEXT, LAST_CHAR_K_ENC, KNOWN_ENC_SALT,
        )
        self.assertEqual(bare_ciphertext(last, KNOWN_ENC_SALT), KNOWN_LAST_CHAR_CIPHERTEXT)
        self.assertNotEqual(bare_ciphertext(last, KNOWN_ENC_SALT), KNOWN_CIPHERTEXT)
        with self.assertRaises(mg.MigrateError):
            mg.openssl_cipher_stream("decrypt", first, LAST_CHAR_K_ENC, KNOWN_ENC_SALT)
        with self.assertRaises(mg.MigrateError):
            mg.openssl_cipher_stream("decrypt", first, ALT_K_ENC, KNOWN_ENC_SALT)


class D110FramingAndMacTests(unittest.TestCase):
    def setUp(self):
        self.master_salt = bytes(range(1, 17))
        # Deliberately different from `mg.SALTED_PROBE_SALT`, so a probe that
        # ignored the bundle enc_salt could not go unnoticed.
        self.enc_salt = bytes(range(11, 19))
        self.assertNotEqual(self.enc_salt, mg.SALTED_PROBE_SALT)
        self.passphrase = b"correct-horse-battery-staple"

    def test_dl110_final_snapshot_sha256_uses_u32be_length_framing(self):
        header = {
            "version": 1,
            "bundle_kind": "cutover",
            "source_generation": 7,
            "final_snapshot_sha256": "stale",
            "mac_hex": "stale",
        }
        canonical = mg.canonical_header_bytes(header)
        self.assertNotIn(b"final_snapshot_sha256", canonical)
        self.assertNotIn(b"mac_hex", canonical)
        raw_ciphertext = b"\xaa" * 48
        digest = mg.final_snapshot_sha256(canonical, self.master_salt, self.enc_salt, raw_ciphertext)
        expected = hashlib.sha256(
            len(canonical).to_bytes(4, "big")
            + canonical
            + self.master_salt
            + self.enc_salt
            + raw_ciphertext
        ).hexdigest()
        self.assertEqual(digest, expected)
        self.assertEqual(mg.u32be(258), b"\x00\x00\x01\x02")
        other_canonical = mg.canonical_header_bytes({"version": 1, "bundle_kind": "cutover"})
        self.assertNotEqual(
            digest, mg.final_snapshot_sha256(other_canonical, self.master_salt, self.enc_salt, raw_ciphertext),
        )

    def test_dl110_seal_open_round_trip_pins_independent_macs(self):
        plaintext = b"tar-stream-bytes"
        sealed = mg.seal_bundle(
            plaintext=plaintext,
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 3, "freeze_seq": 2},
        )
        header = sealed["header"]
        self.assertEqual(header["kdf_iters"], 600000)
        self.assertEqual(header["master_salt_hex"], self.master_salt.hex())
        self.assertEqual(header["enc_salt_hex"], self.enc_salt.hex())
        self.assertEqual(sealed["salted_probe"]["salt"], self.enc_salt.hex())
        k_enc, k_mac = mg.derive_master_keys(self.passphrase, self.master_salt)
        self.assertEqual(len(k_enc), 32)
        self.assertEqual(header["payload_mac"], independent_payload_mac(k_mac, plaintext))
        self.assertNotEqual(
            header["payload_mac"],
            hmac.new(k_mac, plaintext, hashlib.sha256).hexdigest(),
        )
        canonical = mg.canonical_header_bytes(header)
        snapshot = hashlib.sha256(
            len(canonical).to_bytes(4, "big")
            + canonical
            + self.master_salt
            + self.enc_salt
            + sealed["raw_ciphertext"]
        ).hexdigest()
        self.assertEqual(header["final_snapshot_sha256"], snapshot)
        self.assertEqual(
            header["mac_hex"],
            independent_outer_mac(
                k_mac, canonical, self.master_salt, self.enc_salt,
                sealed["raw_ciphertext"], snapshot,
            ),
        )
        self.assertNotIn("payload_sha256", header)
        envelope = {"header": header, "raw_ciphertext": sealed["raw_ciphertext"]}
        opened = mg.open_bundle(envelope=envelope, passphrase=self.passphrase)
        self.assertEqual(opened, plaintext)

    def test_dl110_seal_open_accepts_a_salted_header_probe(self):
        plaintext = b"salted-header-body"
        probe = {
            "has_salted_header": True,
            "header": (b"Salted__" + self.enc_salt).hex(),
            "salt": self.enc_salt.hex(),
        }
        sealed = mg.seal_bundle(
            plaintext=plaintext,
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 4},
            probe=probe,
            run=openssl_with_salted_header,
        )
        self.assertFalse(sealed["raw_ciphertext"].startswith(b"Salted__"))
        envelope = {"header": sealed["header"], "raw_ciphertext": sealed["raw_ciphertext"]}
        opened = mg.open_bundle(
            envelope=envelope,
            passphrase=self.passphrase,
            probe=probe,
            run=openssl_with_salted_header,
        )
        self.assertEqual(opened, plaintext)
        restored = mg.restore_salted_header(probe, sealed["raw_ciphertext"], self.enc_salt)
        self.assertTrue(restored.startswith(b"Salted__" + self.enc_salt))
        self.assertEqual(
            mg.strip_salted_header(probe, restored, salt=self.enc_salt),
            sealed["raw_ciphertext"],
        )

    def test_dl110_single_byte_tamper_is_refused_by_outer_hmac(self):
        sealed = mg.seal_bundle(
            plaintext=b"plaintext",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 1},
        )
        tampered = bytearray(sealed["raw_ciphertext"])
        tampered[0] ^= 0x01
        header = dict(sealed["header"])
        canonical = mg.canonical_header_bytes(header)
        header["final_snapshot_sha256"] = hashlib.sha256(
            len(canonical).to_bytes(4, "big")
            + canonical
            + self.master_salt
            + self.enc_salt
            + bytes(tampered)
        ).hexdigest()
        envelope = {"header": header, "raw_ciphertext": bytes(tampered)}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(envelope=envelope, passphrase=self.passphrase)
        self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")

    def test_dl110_wrong_passphrase_is_refused_before_decrypt(self):
        sealed = mg.seal_bundle(
            plaintext=b"plaintext",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 1},
        )
        calls = []

        def decrypt_runner(argv, data, line):
            calls.append(argv)
            raise AssertionError("decryption must not run for a wrong passphrase")

        envelope = {"header": dict(sealed["header"]), "raw_ciphertext": sealed["raw_ciphertext"]}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(
                envelope=envelope, passphrase=b"wrong-passphrase",
                run=decrypt_runner,
            )
        self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")
        self.assertEqual(calls, [])

    def test_dl110_payload_mac_mismatch_is_refused_after_decrypt(self):
        sealed = mg.seal_bundle(
            plaintext=b"plaintext",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 1},
        )
        header = dict(sealed["header"])
        header["payload_mac"] = "ab" * 32
        canonical = mg.canonical_header_bytes(header)
        _k_enc, k_mac = mg.derive_master_keys(self.passphrase, self.master_salt)
        snapshot = hashlib.sha256(
            len(canonical).to_bytes(4, "big")
            + canonical
            + self.master_salt
            + self.enc_salt
            + sealed["raw_ciphertext"]
        ).hexdigest()
        header["final_snapshot_sha256"] = snapshot
        header["mac_hex"] = independent_outer_mac(
            k_mac, canonical, self.master_salt, self.enc_salt, sealed["raw_ciphertext"], snapshot,
        )
        envelope = {"header": header, "raw_ciphertext": sealed["raw_ciphertext"]}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(envelope=envelope, passphrase=self.passphrase)
        self.assertEqual(caught.exception.code, "BUNDLE_PAYLOAD_MAC_MISMATCH")

    def test_dl110_truncated_outer_mac_is_refused(self):
        sealed = mg.seal_bundle(
            plaintext=b"plaintext",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 1},
        )
        header = dict(sealed["header"])
        header["mac_hex"] = header["mac_hex"][:16]
        envelope = {"header": header, "raw_ciphertext": sealed["raw_ciphertext"]}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(envelope=envelope, passphrase=self.passphrase)
        self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")

    def test_dl110_open_bundle_refuses_snapshot_kdf_and_header_errors(self):
        sealed = mg.seal_bundle(
            plaintext=b"plaintext",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover", "source_generation": 1},
        )
        snapshot_header = dict(sealed["header"])
        snapshot_header["final_snapshot_sha256"] = "00" * 32
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(
                envelope={"header": snapshot_header, "raw_ciphertext": sealed["raw_ciphertext"]},
                passphrase=self.passphrase,
            )
        self.assertEqual(caught.exception.code, "BUNDLE_SNAPSHOT_MISMATCH")

        nonhex_header = dict(sealed["header"])
        nonhex_header["final_snapshot_sha256"] = "gg" + sealed["header"]["final_snapshot_sha256"][2:]
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(
                envelope={"header": nonhex_header, "raw_ciphertext": sealed["raw_ciphertext"]},
                passphrase=self.passphrase,
            )
        self.assertEqual(caught.exception.code, "BUNDLE_SNAPSHOT_MISMATCH")

        kdf_header = dict(sealed["header"])
        kdf_header["kdf_iters"] = 1000
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(
                envelope={"header": kdf_header, "raw_ciphertext": sealed["raw_ciphertext"]},
                passphrase=self.passphrase,
            )
        self.assertEqual(caught.exception.code, "KDF_ITERS_PINNED")

        version_header = dict(sealed["header"])
        version_header["version"] = "abc"
        with self.assertRaises(mg.MigrateError) as caught:
            mg.open_bundle(
                envelope={"header": version_header, "raw_ciphertext": sealed["raw_ciphertext"]},
                passphrase=self.passphrase,
            )
        self.assertEqual(caught.exception.code, "BUNDLE_HEADER_INVALID")

    def test_dl110_grant_key_temp_cleanup_failure_is_reported(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            key_path = mg.grant_key_path(root)
            real_unlink = os.unlink

            def failing_unlink(target, *args, **kwargs):
                if ".cutover-grant-signing.key." in str(target):
                    raise OSError(5, "I/O error")
                return real_unlink(target, *args, **kwargs)

            mg.os.unlink = failing_unlink
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.write_grant_key_file(key_path, seed)
            finally:
                mg.os.unlink = real_unlink
            self.assertEqual(caught.exception.code, "GRANT_KEY_CLEANUP_FAILED")
            self.assertIn("published=True", str(caught.exception))
            self.assertTrue(key_path.exists())
            self.assertEqual(len(list(root.glob(".cutover-grant-signing.key.*"))), 1)

    def test_dl110_grant_key_never_deletes_a_preexisting_temp_name(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            root.mkdir(mode=0o700)
            os.chmod(root, 0o700)
            key_path = mg.grant_key_path(root)
            squatter = root / ".cutover-grant-signing.key.0000000000000000"
            squatter.write_bytes(b"owned by someone else")
            real_urandom = os.urandom

            def zero_urandom(count):
                if count == 8:
                    return b"\x00" * 8
                return real_urandom(count)

            mg.os.urandom = zero_urandom
            try:
                with self.assertRaises(FileExistsError):
                    mg.write_grant_key_file(key_path, seed)
            finally:
                mg.os.urandom = real_urandom
            self.assertTrue(squatter.exists())
            self.assertEqual(squatter.read_bytes(), b"owned by someone else")
            self.assertFalse(key_path.exists())

    def test_dl110_grant_key_fsyncs_the_directory_after_cleanup(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            key_path = mg.grant_key_path(root)
            events = []
            real_unlink = os.unlink
            real_open = os.open
            real_fsync = os.fsync
            dir_fds = set()

            def recording_unlink(target, *args, **kwargs):
                if ".cutover-grant-signing.key." in str(target):
                    events.append("unlink")
                return real_unlink(target, *args, **kwargs)

            def recording_open(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                if str(path) == str(root):
                    dir_fds.add(fd)
                return fd

            def recording_fsync(fd):
                if fd in dir_fds:
                    events.append("dir-fsync")
                return real_fsync(fd)

            mg.os.unlink = recording_unlink
            mg.os.open = recording_open
            mg.os.fsync = recording_fsync
            try:
                mg.write_grant_key_file(key_path, seed)
            finally:
                mg.os.unlink = real_unlink
                mg.os.open = real_open
                mg.os.fsync = real_fsync
            self.assertEqual(events, ["unlink", "dir-fsync"])
            self.assertFalse(list(root.glob(".cutover-grant-signing.key.*")))

    def test_dl110_load_grant_key_refuses_a_fifo_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            root.mkdir(mode=0o700)
            os.chmod(root, 0o700)
            fifo = mg.grant_key_path(root)
            os.mkfifo(str(fifo), 0o600)
            os.chmod(fifo, 0o600)
            script = (
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "from deploy_local.py import migrator as mg\n"
                "try:\n"
                "    mg.load_grant_key(%r)\n"
                "except mg.MigrateError as exc:\n"
                "    print(exc.code)\n"
                "else:\n"
                "    print('NO_ERROR')\n"
            ) % (str(_SCRIPTS), str(root))
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "GRANT_KEY_MODE")

    def test_dl110_decode_grant_private_key_rejects_bad_bodies(self):
        seed = bytes.fromhex(RFC8032_VECTORS[0][0])
        with self.assertRaises(mg.MigrateError) as caught_hex:
            mg.decode_grant_private_key(b"z" * 64)
        self.assertEqual(caught_hex.exception.code, "GRANT_KEY_FORMAT")
        with self.assertRaises(mg.MigrateError) as caught_ascii:
            mg.decode_grant_private_key(b"\xff" * 64)
        self.assertEqual(caught_ascii.exception.code, "GRANT_KEY_FORMAT")
        with self.assertRaises(mg.MigrateError) as caught_upper:
            mg.decode_grant_private_key(seed.hex().upper().encode("ascii"))
        self.assertEqual(caught_upper.exception.code, "GRANT_KEY_FORMAT")
        self.assertEqual(
            mg.decode_grant_private_key(mg.encode_grant_private_key(seed)), seed,
        )

    def test_dl110_default_probe_uses_the_bundle_enc_salt(self):
        sealed = mg.seal_bundle(
            plaintext=b"salt-contract",
            passphrase=self.passphrase,
            master_salt=self.master_salt,
            enc_salt=self.enc_salt,
            header_fields={"bundle_kind": "cutover"},
        )
        self.assertEqual(sealed["salted_probe"]["salt"], self.enc_salt.hex())
        self.assertNotEqual(self.enc_salt.hex(), mg.SALTED_PROBE_SALT.hex())

    def test_dl110_file_bundle_round_trip_matches_the_byte_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plaintext_path = base / "payload.bin"
            ciphertext_path = base / "ciphertext.bin"
            opened_path = base / "opened.bin"
            payload = b"streaming-bundle-body" * 64
            plaintext_path.write_bytes(payload)
            sealed = mg.seal_bundle_to_file(
                plaintext_path=plaintext_path,
                ciphertext_path=ciphertext_path,
                passphrase=self.passphrase,
                master_salt=self.master_salt,
                enc_salt=self.enc_salt,
                header_fields={"bundle_kind": "stream"},
            )
            self.assertEqual(sealed["salted_probe"]["salt"], self.enc_salt.hex())
            self.assertEqual(stat.S_IMODE(os.stat(ciphertext_path).st_mode), 0o600)
            mg.open_bundle_to_file(
                envelope={"header": sealed["header"], "ciphertext_path": str(ciphertext_path)},
                plaintext_path=opened_path,
                passphrase=self.passphrase,
            )
            self.assertEqual(opened_path.read_bytes(), payload)
            self.assertEqual(stat.S_IMODE(os.stat(opened_path).st_mode), 0o600)
            by_bytes = mg.seal_bundle(
                plaintext=payload,
                passphrase=self.passphrase,
                master_salt=self.master_salt,
                enc_salt=self.enc_salt,
                header_fields={"bundle_kind": "stream"},
                probe=sealed["salted_probe"],
            )
            self.assertEqual(by_bytes["mac_hex"], sealed["mac_hex"])
            self.assertEqual(by_bytes["raw_ciphertext"], ciphertext_path.read_bytes())

    def _stream_peak_kib(self, payload_mb):
        script = (
            "import hashlib, resource, sys, tempfile\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, %r)\n"
            "from deploy_local.py import migrator as mg\n"
            "base = Path(tempfile.mkdtemp())\n"
            "plain = base / 'p.bin'\n"
            "cipher = base / 'c.bin'\n"
            "out = base / 'o.bin'\n"
            "def digest(path):\n"
            "    h = hashlib.sha256()\n"
            "    with open(path, 'rb') as handle:\n"
            "        for block in iter(lambda: handle.read(1 << 20), b''):\n"
            "            h.update(block)\n"
            "    return h.hexdigest()\n"
            "chunk = b'\\xa5' * (1024 * 1024)\n"
            "with open(plain, 'wb') as handle:\n"
            "    for _ in range(%d):\n"
            "        handle.write(chunk)\n"
            "sealed = mg.seal_bundle_to_file(\n"
            "    plaintext_path=plain, ciphertext_path=cipher, passphrase=b'pw',\n"
            "    master_salt=b'0' * 16, enc_salt=b'1' * 8,\n"
            "    header_fields={'bundle_kind': 'stream'})\n"
            "mg.open_bundle_to_file(\n"
            "    envelope={'header': sealed['header'], 'ciphertext_path': str(cipher)},\n"
            "    plaintext_path=out, passphrase=b'pw')\n"
            "assert digest(plain) == digest(out)\n"
            "assert cipher.stat().st_size >= plain.stat().st_size\n"
            "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)\n"
        ) % (str(_SCRIPTS), payload_mb)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script],
            capture_output=True, text=True, timeout=900,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        raw = int(proc.stdout.strip())
        # ru_maxrss is bytes on macOS and KiB elsewhere.
        return raw // 1024 if sys.platform == "darwin" else raw

    def test_dl110_streaming_seal_open_is_bounded_memory(self):
        small = self._stream_peak_kib(2)
        large = self._stream_peak_kib(24)
        # A 22 MiB payload delta must not add anything close to a whole-payload
        # copy (the pre-streaming pipeline peaked at 5-6x the payload).
        self.assertLess(large - small, 16 * 1024, (small, large))

    def test_dl110_export_cli_is_open_post_127(self):
        self.assertIsNone(mg.migrate_gate_refusal_code("migrate export drill"))
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            closed_err = io.StringIO()
            closed = mg.migrate_cli(["export", "--intent=drill"], out=io.StringIO(), err=closed_err)
        self.assertEqual(closed, 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", closed_err.getvalue())
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            scratch = Path(tmp) / "tmp"
            home.mkdir()
            scratch.mkdir()
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "TMPDIR": str(scratch),
                "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [str(script), "migrate", "export", "--intent=drill"],
                capture_output=True, text=True, check=False, env=env, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", proc.stdout + proc.stderr)
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", proc.stdout + proc.stderr)
            self.assertEqual(sorted(path.name for path in home.iterdir()), [])
            self.assertFalse((Path(tmp) / "deploy").exists())

    def test_dl110_paired_guides_state_the_bundle_contract(self):
        root = Path(__file__).resolve().parents[2]
        for name in ("docs/deployment.md", "docs/deployment.zh.md"):
            text = (root / name).read_text(encoding="utf-8")
            marker = "(DL-110)" if "(DL-110)" in text else "（DL-110）"
            self.assertIn(marker, text)
            section = text.split(marker, 1)[1]
            for token in GUIDE_TOKENS:
                self.assertIn(token, section)


if __name__ == "__main__":
    unittest.main()
