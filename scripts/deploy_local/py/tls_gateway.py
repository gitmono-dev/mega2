"""TLS gateway preflight, custom publication, and auto-CA lifecycle."""

from __future__ import annotations

import atexit
import base64
from contextlib import ExitStack, contextmanager
import contextvars
import ctypes
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
from ipaddress import ip_address
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema
from deploy_local.py import secrets_mgr as sm


class TlsGatewayError(sm.Refusal, OSError):
    """Refusal error carrying both structured error code and OSError semantics."""

    def __init__(self, code, message=None, *, errno_val=None):
        sm.Refusal.__init__(self, code, message)
        self.errno = errno_val
        self.strerror = message

    def __str__(self):
        return f"{self.code}: {self.message}" if self.message else self.code


_TARGETS = {"cert_file": "server.crt", "key_file": "key.pem", "ca_file": "ca.crt"}
_PENDING_ACTIVATION_NAME = ".tls-activation.pending.json"
_PENDING_AUTO_CA_NAME = ".tls-auto-ca.pending.json"
_PENDING_ACTIVATION_VERSION = 1
_COMMITTED_STATE_NAME = ".tls-committed.json"
_COMPLETED_BACKUPS_NAME = ".tls-completed-backups.json"
_RELEASE_MARKER_NAME = ".tls-release.json"
_STAGING_MARKER_NAME = ".tls-staging.json"
_RESERVATIONS_DIR_NAME = ".tls-reservations"
_GATEWAY_LOCK_NAME = ".tls-gateway.lock"
_AUTO_CA_RELEASE_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_MANAGED_RELEASE_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
_RESERVATION_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
_PEM_ANY_RE = re.compile(
    rb"-----BEGIN ([A-Z0-9 ]+)-----\s+.*?-----END ([A-Z0-9 ]+)-----",
    re.DOTALL,
)
_PEM_CERT_RE = re.compile(
    rb"-----BEGIN CERTIFICATE-----\s+.*?-----END CERTIFICATE-----\s*",
    re.DOTALL,
)
_SUPPORTED_PRIVATE_KEY_LABELS = (
    b"PRIVATE KEY",
    b"RSA PRIVATE KEY",
    b"EC PRIVATE KEY",
    b"DSA PRIVATE KEY",
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_RELEASE_DIR_NAME_RE = re.compile(r"^[0-9a-f]{32}$")
_STAGING_DIR_NAME_RE = re.compile(r"^\.(?:tls-next|tls-stage)-[A-Za-z0-9_-]+$")
_FAILED_DIR_NAME_RE = re.compile(r"^\.tls-failed-[A-Za-z0-9_-]+$")
_STAGED_DIRS = []
_STAGED_LOCKS = {}
_STAGED_LOCKS_GUARD = threading.Lock()
_VERIFY_HELP = None
_PKEY_HELP = None
_RSA_HELP = None
_EC_HELP = None


def _release_staged_dir(stage_dir):
    if not stage_dir:
        return
    key = str(stage_dir)
    target = Path(key)
    if target.exists() and not target.is_symlink():
        shutil.rmtree(target, ignore_errors=True)
    with _STAGED_LOCKS_GUARD:
        fd = _STAGED_LOCKS.pop(key, None)
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _cleanup_staged_dirs():
    while _STAGED_DIRS:
        _release_staged_dir(_STAGED_DIRS.pop())


atexit.register(_cleanup_staged_dirs)


def _openssl_verify_help():
    global _VERIFY_HELP
    if _VERIFY_HELP is None:
        result = subprocess.run(
            ["openssl", "verify", "-help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        text = (result.stdout or b"") + (result.stderr or b"")
        if not text.strip():
            result = subprocess.run(
                ["openssl", "verify"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
            text = (result.stdout or b"") + (result.stderr or b"")
        _VERIFY_HELP = text.decode("utf-8", errors="replace")
    return _VERIFY_HELP


def _exclusive_cafile_flags():
    help_text = _openssl_verify_help()
    flags = []
    if "-no-CApath" in help_text:
        flags.append("-no-CApath")
    if "-no-CAstore" in help_text:
        flags.append("-no-CAstore")
    return flags


def _openssl_pkey_help():
    global _PKEY_HELP
    if _PKEY_HELP is None:
        result = subprocess.run(
            ["openssl", "pkey", "-help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        text = (result.stdout or b"") + (result.stderr or b"")
        _PKEY_HELP = text.decode("utf-8", errors="replace")
    return _PKEY_HELP


def _openssl_rsa_help():
    global _RSA_HELP
    if _RSA_HELP is None:
        result = subprocess.run(
            ["openssl", "rsa", "-help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        text = (result.stdout or b"") + (result.stderr or b"")
        _RSA_HELP = text.decode("utf-8", errors="replace")
    return _RSA_HELP


def _openssl_ec_help():
    global _EC_HELP
    if _EC_HELP is None:
        result = subprocess.run(
            ["openssl", "ec", "-help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        text = (result.stdout or b"") + (result.stderr or b"")
        _EC_HELP = text.decode("utf-8", errors="replace")
    return _EC_HELP


def _verify_cert_key_pair(cert_path, key_path):
    _extract_validated_pem_key(
        _read_regular_file_checked(key_path, unreadable_code="TLS_KEY_INVALID"),
        error_code="TLS_KEY_INVALID",
    )
    if "-check" in _openssl_pkey_help():
        _openssl(
            "TLS_KEY_INVALID",
            "pkey", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-check", "-noout",
        )
        public = _openssl("TLS_CERT_INVALID", "x509", "-inform", "PEM", "-in", str(cert_path), "-noout", "-pubkey")
        derived = _openssl(
            "TLS_KEY_INVALID",
            "pkey", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-pubout",
        )
        if not public or public != derived:
            raise sm.Refusal("TLS_CERT_KEY_MISMATCH")
        return

    # Fallback for LibreSSL / older OpenSSL lacking `pkey -check`:
    # Parse unencrypted private key and run per-algorithm consistency checks.
    key_text = _openssl(
        "TLS_KEY_INVALID",
        "pkey", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-text", "-noout",
    ).decode("utf-8", errors="replace")
    is_rsa = "RSA Private-Key:" in key_text or "modulus:" in key_text
    is_ec = False
    if is_rsa:
        if "-check" not in _openssl_rsa_help():
            raise sm.Refusal("TLS_KEY_INVALID")
        rsa_proc = subprocess.run(
            ["openssl", "rsa", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-check", "-noout"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        rsa_out = ((rsa_proc.stdout or b"") + (rsa_proc.stderr or b"")).decode("utf-8", errors="replace")
        if rsa_proc.returncode != 0 or "RSA key ok" not in [ln.strip() for ln in rsa_out.splitlines()]:
            raise sm.Refusal("TLS_KEY_INVALID")
    else:
        is_ec = "ASN1 OID:" in key_text or "NIST CURVE:" in key_text or (
            subprocess.run(
                ["openssl", "ec", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-noout"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
            ).returncode
            == 0
        )
        if is_ec:
            if "-check" in _openssl_ec_help():
                ec_proc = subprocess.run(
                    ["openssl", "ec", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-check", "-noout"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                )
                ec_out = ((ec_proc.stdout or b"") + (ec_proc.stderr or b"")).decode("utf-8", errors="replace")
                if ec_proc.returncode != 0 or "EC Key valid." not in [ln.strip() for ln in ec_out.splitlines()]:
                    raise sm.Refusal("TLS_KEY_INVALID")
            else:
                _openssl("TLS_KEY_INVALID", "ec", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-noout")

    public = _openssl("TLS_CERT_INVALID", "x509", "-inform", "PEM", "-in", str(cert_path), "-noout", "-pubkey")
    derived = _openssl(
        "TLS_KEY_INVALID",
        "pkey", "-inform", "PEM", "-in", str(key_path), "-passin", "pass:", "-pubout",
    )
    if not public or public != derived:
        raise sm.Refusal("TLS_CERT_KEY_MISMATCH")

    if is_ec and "-check" not in _openssl_ec_help():
        parent = Path(key_path).parent
        tmp_kwargs = {"prefix": ".tls-ecchk-"}
        if parent.is_dir() and not parent.is_symlink() and os.access(parent, os.W_OK):
            tmp_kwargs["dir"] = str(parent)
        with tempfile.TemporaryDirectory(**tmp_kwargs) as tmp:
            tmp_dir = Path(tmp)
            _fchmod_real_dir(tmp_dir, 0o700)
            pub_file = tmp_dir / "pub.pem"
            msg_file = tmp_dir / "msg.bin"
            sig_file = tmp_dir / "msg.sig"
            pub_file.write_bytes(public)
            msg_file.write_bytes(b"dl29-ec-key-check")
            _openssl(
                "TLS_KEY_INVALID",
                "dgst", "-sha256", "-sign", str(key_path), "-keyform", "PEM", "-passin", "pass:",
                "-out", str(sig_file), str(msg_file),
            )
            _openssl(
                "TLS_KEY_INVALID",
                "dgst", "-sha256", "-verify", str(pub_file),
                "-signature", str(sig_file), str(msg_file),
            )


def _openssl(error_code, *args):
    result = subprocess.run(["openssl", *args], stdin=subprocess.DEVNULL, capture_output=True)
    if result.returncode:
        raise sm.Refusal(error_code)
    return result.stdout


def _require_regular_file(path, code):
    if not path:
        raise sm.Refusal(code)
    try:
        target = schema._assert_no_symlink_path(path)
    except schema.ConfigError:
        raise sm.Refusal(code) from None
    if not target.is_file() or not os.access(target, os.R_OK):
        raise sm.Refusal(code)
    return target


def _extract_validated_pem_certs(raw_bytes, *, error_code="TLS_CERT_INVALID"):
    """Accept only certificate PEM blocks; reject keys or non-certificate PEM blocks."""
    all_blocks = _PEM_ANY_RE.findall(raw_bytes)
    if not all_blocks:
        raise sm.Refusal(error_code)
    for begin_label, end_label in all_blocks:
        if begin_label != b"CERTIFICATE" or end_label != b"CERTIFICATE":
            raise sm.Refusal(error_code)
    leftover = _PEM_ANY_RE.sub(b"", raw_bytes)
    if b"-----BEGIN" in leftover or b"-----END" in leftover:
        raise sm.Refusal(error_code)
    blocks = [m.group(0).strip() + b"\n" for m in _PEM_CERT_RE.finditer(raw_bytes)]
    if len(blocks) != len(all_blocks):
        raise sm.Refusal(error_code)
    return blocks[0], b"".join(blocks[1:]), b"".join(blocks)


def _split_pem_certs(raw_bytes):
    leaf, inter, _all = _extract_validated_pem_certs(raw_bytes, error_code="TLS_CERT_INVALID")
    return leaf, inter


def _extract_validated_pem_key(raw_bytes, *, error_code="TLS_KEY_INVALID"):
    """Accept one unencrypted private-key PEM block; reject DER, encrypted, or multi-block keys."""
    matches = list(_PEM_ANY_RE.finditer(raw_bytes))
    if len(matches) != 1:
        raise sm.Refusal(error_code)
    leftover = _PEM_ANY_RE.sub(b"", raw_bytes)
    if leftover.strip():
        raise sm.Refusal(error_code)
    match = matches[0]
    begin_label, end_label = match.group(1), match.group(2)
    if begin_label != end_label or begin_label not in _SUPPORTED_PRIVATE_KEY_LABELS:
        raise sm.Refusal(error_code)
    block = match.group(0)
    lines = block.splitlines()
    if len(lines) < 3:
        raise sm.Refusal(error_code)
    if lines[0].rstrip() != b"-----BEGIN " + begin_label + b"-----":
        raise sm.Refusal(error_code)
    if lines[-1].strip() != b"-----END " + end_label + b"-----":
        raise sm.Refusal(error_code)
    body_lines = lines[1:-1]
    for line in body_lines:
        upper = line.upper()
        if b":" in line or b"PROC-TYPE" in upper or b"DEK-INFO" in upper or b"ENCRYPTED" in upper:
            raise sm.Refusal(error_code)
    b64_payload = b"".join(line.strip() for line in body_lines)
    if not b64_payload:
        raise sm.Refusal(error_code)
    try:
        der_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception:
        raise sm.Refusal(error_code) from None
    if not der_bytes:
        raise sm.Refusal(error_code)
    return block.replace(b"\r\n", b"\n").strip() + b"\n"


_OID_SUBJECT_ALT_NAME = b"\x55\x1d\x11"


def _der_read_tlv(data, offset, end):
    """Read one DER TLV element starting at `offset` within `data[:end]`."""
    if offset >= end:
        raise sm.Refusal("TLS_CERT_INVALID")
    first = data[offset]
    pos = offset + 1
    if (first & 0x1F) == 0x1F:
        if pos >= end or (data[pos] & 0x7F) == 0:
            raise sm.Refusal("TLS_CERT_INVALID")
        tag_val = 0
        while True:
            if pos >= end:
                raise sm.Refusal("TLS_CERT_INVALID")
            octet = data[pos]
            pos += 1
            tag_val = (tag_val << 7) | (octet & 0x7F)
            if not (octet & 0x80):
                break
        tag = (first, tag_val)
    else:
        tag = first
    if pos >= end:
        raise sm.Refusal("TLS_CERT_INVALID")
    length_byte = data[pos]
    pos += 1
    if length_byte < 0x80:
        length = length_byte
    elif length_byte == 0x80:
        raise sm.Refusal("TLS_CERT_INVALID")
    else:
        num_octets = length_byte & 0x7F
        if pos + num_octets > end:
            raise sm.Refusal("TLS_CERT_INVALID")
        if data[pos] == 0 or (num_octets == 1 and data[pos] < 0x80):
            raise sm.Refusal("TLS_CERT_INVALID")
        length = int.from_bytes(data[pos : pos + num_octets], "big")
        pos += num_octets
    val_end = pos + length
    if val_end > end:
        raise sm.Refusal("TLS_CERT_INVALID")
    return tag, pos, val_end, val_end


def _der_iter_children(data, start, end):
    pos = start
    items = []
    while pos < end:
        tag, v_start, v_end, pos = _der_read_tlv(data, pos, end)
        items.append((tag, v_start, v_end))
    if pos != end:
        raise sm.Refusal("TLS_CERT_INVALID")
    return items


def _pem_first_cert_der(cert_path):
    raw = _read_regular_file_checked(cert_path, unreadable_code="TLS_CERT_INVALID")
    match = _PEM_CERT_RE.search(raw)
    if not match:
        raise sm.Refusal("TLS_CERT_INVALID")
    lines = [
        line.strip()
        for line in match.group(0).splitlines()
        if line.strip() and not line.strip().startswith(b"-----")
    ]
    if not lines:
        raise sm.Refusal("TLS_CERT_INVALID")
    try:
        return base64.b64decode(b"".join(lines), validate=True)
    except Exception:
        raise sm.Refusal("TLS_CERT_INVALID") from None


def _parse_sans(cert_path):
    """Parse SAN DNS (`[2]`) and IP (`[7]`) entries directly from X.509 DER."""
    der = _pem_first_cert_der(cert_path)
    cert_tag, cert_s, cert_e, cert_next = _der_read_tlv(der, 0, len(der))
    if cert_tag != 0x30 or cert_next != len(der):
        raise sm.Refusal("TLS_CERT_INVALID")
    cert_children = _der_iter_children(der, cert_s, cert_e)
    if len(cert_children) != 3 or cert_children[0][0] != 0x30:
        raise sm.Refusal("TLS_CERT_INVALID")
    tbs_children = _der_iter_children(der, cert_children[0][1], cert_children[0][2])
    idx = 1 if tbs_children and tbs_children[0][0] == 0xA0 else 0
    if len(tbs_children) < idx + 6:
        raise sm.Refusal("TLS_CERT_INVALID")
    ext_wrappers = [item for item in tbs_children[idx + 6 :] if item[0] == 0xA3]
    if not ext_wrappers:
        return []
    if len(ext_wrappers) != 1:
        raise sm.Refusal("TLS_CERT_INVALID")
    wrap_children = _der_iter_children(der, ext_wrappers[0][1], ext_wrappers[0][2])
    if len(wrap_children) != 1 or wrap_children[0][0] != 0x30:
        raise sm.Refusal("TLS_CERT_INVALID")

    sans = []
    for ext_tag, ext_s, ext_e in _der_iter_children(der, wrap_children[0][1], wrap_children[0][2]):
        if ext_tag != 0x30:
            raise sm.Refusal("TLS_CERT_INVALID")
        fields = _der_iter_children(der, ext_s, ext_e)
        if len(fields) not in (2, 3) or fields[0][0] != 0x06:
            raise sm.Refusal("TLS_CERT_INVALID")
        if len(fields) == 3:
            if fields[1][0] != 0x01:
                raise sm.Refusal("TLS_CERT_INVALID")
            val_field = fields[2]
        else:
            val_field = fields[1]
        if val_field[0] != 0x04:
            raise sm.Refusal("TLS_CERT_INVALID")
        if der[fields[0][1] : fields[0][2]] != _OID_SUBJECT_ALT_NAME:
            continue
        san_tag, san_s, san_e, san_next = _der_read_tlv(der, val_field[1], val_field[2])
        if san_tag != 0x30 or san_next != val_field[2]:
            raise sm.Refusal("TLS_CERT_INVALID")
        for gn_tag, gn_s, gn_e in _der_iter_children(der, san_s, san_e):
            if gn_tag == 0x82:
                raw_dns = der[gn_s:gn_e]
                if b"\x00" in raw_dns:
                    raise sm.Refusal("TLS_CERT_INVALID")
                sans.append(("DNS", raw_dns.decode("utf-8", errors="replace")))
            elif gn_tag == 0x87:
                raw_ip = der[gn_s:gn_e]
                if len(raw_ip) in (4, 16):
                    sans.append(("IP Address", str(ip_address(raw_ip))))
    return sans



def _dns_matches(host, dns_sans):
    target = str(host).rstrip(".").lower()
    for raw in dns_sans:
        pattern = str(raw).rstrip(".").lower()
        if pattern == target:
            return True
        if pattern.startswith("*.") and "." in target:
            suffix = pattern[2:]
            _, rest = target.split(".", 1)
            if rest == suffix:
                return True
    return False


def _cert_summary(cert_path):
    """Return SHA-256 fingerprint and validity timestamps for a PEM certificate."""
    fp_raw = _openssl(
        "TLS_CERT_INVALID", "x509", "-in", str(cert_path), "-noout", "-sha256", "-fingerprint"
    ).decode("utf-8", errors="replace")
    fingerprint = ""
    for line in fp_raw.splitlines():
        if "=" in line:
            fingerprint = line.split("=", 1)[1].strip()
            break
    dates_raw = _openssl(
        "TLS_CERT_INVALID", "x509", "-in", str(cert_path), "-noout", "-dates"
    ).decode("utf-8", errors="replace")
    not_before = ""
    not_after = ""
    for line in dates_raw.splitlines():
        if line.startswith("notBefore="):
            not_before = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            not_after = line.split("=", 1)[1].strip()
    return {
        "fingerprint_sha256": fingerprint,
        "not_before": not_before,
        "not_after": not_after,
    }


def _check_not_before(cert_path):
    raw = _openssl("TLS_CERT_INVALID", "x509", "-in", str(cert_path), "-noout", "-startdate").decode(
        "utf-8", errors="replace"
    )
    for line in raw.splitlines():
        if line.startswith("notBefore="):
            stamp = line.split("=", 1)[1].strip()
            parsed = None
            for fmt in ("%b %d %H:%M:%S %Y %Z", "%b  %d %H:%M:%S %Y %Z"):
                try:
                    parsed = datetime.strptime(stamp, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if parsed is not None:
                if parsed > datetime.now(timezone.utc):
                    raise sm.Refusal("TLS_CERT_NOT_YET_VALID")
                return
    raise sm.Refusal("TLS_CERT_INVALID")


def resolve_tls(values):
    """Normalize the TLS options from a state/values mapping."""
    mode = str(values.get("tls.mode") or "auto-ca")
    if mode not in ("auto-ca", "custom"):
        raise sm.Refusal("TLS_MODE_INVALID")
    resolved = {"mode": mode}
    for field in ("cert_file", "key_file", "ca_file"):
        raw = values.get("tls." + field)
        if raw:
            resolved[field] = str(raw)
    return resolved


def _tls_config_path(environ, config_path=None):
    if config_path:
        return config_path
    return (environ.get("DL_CONFIG_FILE") or environ.get("MEGA2_CONFIG") or "").strip() or None


def _tls_cli_ops(environ, cli_ops=None):
    ops = list(cli_ops) if cli_ops is not None else []
    raw_ops_json = (environ.get("DL_SET_OPS_JSON") or "").strip()
    if not raw_ops_json:
        return ops
    try:
        extra_ops = json.loads(raw_ops_json)
    except ValueError as exc:
        raise schema.ConfigError("INVALID_CONFIG", "Invalid DL_SET_OPS_JSON payload.") from exc
    if not isinstance(extra_ops, list):
        raise schema.ConfigError("INVALID_CONFIG", "DL_SET_OPS_JSON must be a JSON list.")
    for item in extra_ops:
        if not isinstance(item, list) or len(item) != 2 or item[0] not in ("set", "unset"):
            raise schema.ConfigError("INVALID_CONFIG", "Invalid entry in DL_SET_OPS_JSON.")
        ops.append((item[0], item[1]))
    return ops


def _apply_tls_cli_ops(state, ops, environ):
    for op, item in ops:
        if op == "set":
            config_loader.apply_set(state, item, environ=environ)
        elif op == "unset":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item, item)
            schema.reset_value(state, canonical)
        elif op == "cli_flag":
            key, val = item
            canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            schema.apply_value(state, canonical, val, "cli", environ=environ)
        else:
            raise schema.ConfigError("INVALID_SET", "Unknown CLI override operation.")


def resolve_tls_from_state(environ=None, config_path=None, cli_ops=None):
    """Load and validate TLS options through the 6-layer option schema.

    Port-role conflict checks are skipped so local or storage-only installs are
    not aborted as invalid TLS when saved ports disagree with wizard selections.
    """
    env = os.environ if environ is None else environ
    ops = _tls_cli_ops(env, cli_ops)
    resolved_config = _tls_config_path(env, config_path)
    parsed_cfg = config_loader.parse_config(resolved_config, environ=env) if resolved_config is not None else None
    saved_path = config_loader.resolve_saved_state_path(
        environ=env,
        config_values=parsed_cfg,
        cli_ops=ops,
    )
    effective_saved = (
        saved_path
        if config_loader.saved_state_exists(saved_path, environ=env)
        else None
    )
    state = schema._blank_state()
    if effective_saved is not None:
        config_loader.apply_mapping(
            state,
            schema.read_saved_values(effective_saved, environ=env),
            "saved",
            environ=env,
        )
    if parsed_cfg:
        config_loader.apply_mapping(state, parsed_cfg, "config", environ=env)
    config_loader.apply_mapping(state, schema.environment_values(env), "env", environ=env)
    _apply_tls_cli_ops(state, ops, env)
    state = schema.derive_values(
        state, environ=env, validate_ports=False, require_external_secrets=False
    )
    mode = str(state["values"].get("tls.mode") or "auto-ca")
    if mode not in ("auto-ca", "custom"):
        raise schema.ConfigError("INVALID_VALUE", "tls.mode must be auto-ca or custom.", "tls.mode")
    return resolve_tls(state["values"])


def _validate_staged_material(stage_dir, cert_bytes, key_bytes, bind_ip, domain=None, ca_bytes=None):
    leaf_bytes, inter_bytes, clean_cert_bytes = _extract_validated_pem_certs(
        cert_bytes, error_code="TLS_CERT_INVALID"
    )
    clean_key_bytes = _extract_validated_pem_key(key_bytes, error_code="TLS_KEY_INVALID")
    clean_ca_bytes = None
    if ca_bytes is not None:
        _, _, clean_ca_bytes = _extract_validated_pem_certs(ca_bytes, error_code="TLS_CERT_INVALID")
    leaf_path = stage_dir / "leaf.pem"
    key_path = stage_dir / "key.pem"
    leaf_path.write_bytes(leaf_bytes)
    key_path.write_bytes(clean_key_bytes)
    os.chmod(key_path, 0o600)

    _verify_cert_key_pair(leaf_path, key_path)

    _check_not_before(leaf_path)
    _openssl("TLS_CERT_EXPIRED", "x509", "-in", str(leaf_path), "-noout", "-checkend", "0")

    sans = _parse_sans(leaf_path)
    ip_sans = set()
    for kind, value in sans:
        if kind == "IP Address":
            try:
                ip_sans.add(ip_address(value))
            except ValueError:
                continue
    try:
        bound = ip_address(str(bind_ip))
    except ValueError:
        raise sm.Refusal("TLS_BIND_ADDRESS_INVALID") from None
    if bound not in ip_sans:
        raise sm.Refusal("TLS_SAN_MISSING")
    if domain:
        dns_sans = [value for kind, value in sans if kind == "DNS"]
        if not _dns_matches(domain, dns_sans):
            raise sm.Refusal("TLS_SAN_MISSING")

    verify_args = ["verify", "-purpose", "sslserver"]
    if inter_bytes:
        inter_path = stage_dir / "intermediates.pem"
        inter_path.write_bytes(inter_bytes)
        verify_args.extend(["-untrusted", str(inter_path)])
    if clean_ca_bytes is not None:
        ca_path = stage_dir / "ca.crt"
        ca_path.write_bytes(clean_ca_bytes)
        excl_flags = _exclusive_cafile_flags()
        verify_args.extend(excl_flags)
        if "-no-CApath" not in excl_flags:
            empty_capath = stage_dir / "empty-capath"
            empty_capath.mkdir(mode=0o700, exist_ok=True)
            verify_args.extend(["-CApath", str(empty_capath)])
        verify_args.extend(["-CAfile", str(ca_path)])
        chain = "provided"
    else:
        chain = "system"
        ssl_cert_file = os.environ.get("SSL_CERT_FILE")
        ssl_cert_dir = os.environ.get("SSL_CERT_DIR")
        if ssl_cert_file or ssl_cert_dir:
            excl_flags = _exclusive_cafile_flags()
            verify_args.extend(excl_flags)
            if ssl_cert_file:
                verify_args.extend(["-CAfile", ssl_cert_file])
            if ssl_cert_dir:
                verify_args.extend(["-CApath", ssl_cert_dir])
            elif "-no-CApath" not in excl_flags:
                empty_capath = stage_dir / "empty-capath"
                empty_capath.mkdir(mode=0o700, exist_ok=True)
                verify_args.extend(["-CApath", str(empty_capath)])
    verify_args.append(str(leaf_path))
    _openssl("TLS_CHAIN_INVALID", *verify_args)
    summary = _cert_summary(leaf_path)
    if clean_ca_bytes is not None:
        summary["ca_fingerprint_sha256"] = _cert_summary(stage_dir / "ca.crt")["fingerprint_sha256"]
    return sans, chain, summary, clean_cert_bytes, clean_ca_bytes


def _safe_stage_parent(stage_parent):
    if stage_parent is None:
        return None
    parent_p = Path(stage_parent)
    try:
        cg = app._import_compose_gen()
        if cg._is_secrets_dir_name(str(parent_p.parent)):
            parent_p = _require_real_gateway_dir(parent_p, create=False)
        else:
            schema._assert_no_symlink_path(parent_p)
        if not parent_p.is_dir() or parent_p.is_symlink():
            return None
        st = parent_p.lstat()
        if st.st_uid != os.geteuid() or (st.st_mode & 0o022) != 0:
            return None
    except (schema.ConfigError, sm.Refusal, OSError):
        return None
    return parent_p


def _acquire_staging_dir_lock(stage_dir):
    """Acquire a non-blocking exclusive directory lock before publishing a disposable marker."""
    lock_fd = None
    try:
        lock_fd = os.open(
            stage_dir,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        if not stat.S_ISDIR(os.fstat(lock_fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_fd
    except sm.Refusal:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        raise
    except OSError as exc:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise sm.Refusal("TLS_GATEWAY_BUSY") from None
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None


def _normalize_expected_tls_digests(raw_digests, *, require_ca=None, code="TLS_PREFLIGHT_MISMATCH"):
    if not isinstance(raw_digests, dict):
        raise sm.Refusal(code)
    for req_name in ("server.crt", "key.pem"):
        if not _validate_sha256_hex(raw_digests.get(req_name)):
            raise sm.Refusal(code)
    for key_name, digest in raw_digests.items():
        if key_name not in ("server.crt", "key.pem", "ca.crt") or not _validate_sha256_hex(digest):
            raise sm.Refusal(code)
    has_ca = "ca.crt" in raw_digests
    if require_ca is True and not has_ca:
        raise sm.Refusal(code)
    if require_ca is False and has_ca:
        raise sm.Refusal(code)
    return {key_name: raw_digests[key_name] for key_name in sorted(raw_digests)}


def _resolve_expected_preflight_digests(
    ca_file=None,
    *,
    expected_digests=None,
    expected_cert_sha256=None,
    expected_key_sha256=None,
    expected_ca_sha256=None,
):
    has_flag = any(
        val is not None for val in (expected_cert_sha256, expected_key_sha256, expected_ca_sha256)
    )
    from_flags = None
    if has_flag:
        if not _validate_sha256_hex(expected_cert_sha256) or not _validate_sha256_hex(expected_key_sha256):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        if expected_ca_sha256 is not None and not _validate_sha256_hex(expected_ca_sha256):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        from_flags = {
            "server.crt": expected_cert_sha256,
            "key.pem": expected_key_sha256,
        }
        if expected_ca_sha256 is not None:
            from_flags["ca.crt"] = expected_ca_sha256
        if bool(ca_file) != ("ca.crt" in from_flags):
            raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
        from_flags = {key_name: from_flags[key_name] for key_name in sorted(from_flags)}

    normalized = None
    if expected_digests is not None:
        normalized = _normalize_expected_tls_digests(
            expected_digests, require_ca=bool(ca_file), code="TLS_PREFLIGHT_MISMATCH"
        )
    if from_flags is not None and normalized is not None and from_flags != normalized:
        raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
    return from_flags if from_flags is not None else normalized


def _persist_validated_bytes(cert_bytes, key_bytes, ca_bytes=None, *, stage_parent=None):
    _, _, clean_cert_bytes = _extract_validated_pem_certs(cert_bytes, error_code="TLS_CERT_INVALID")
    clean_key_bytes = _extract_validated_pem_key(key_bytes, error_code="TLS_KEY_INVALID")
    clean_ca_bytes = None
    if ca_bytes is not None:
        _, _, clean_ca_bytes = _extract_validated_pem_certs(ca_bytes, error_code="TLS_CERT_INVALID")
    staged_digests = {
        "server.crt": hashlib.sha256(clean_cert_bytes).hexdigest(),
        "key.pem": hashlib.sha256(clean_key_bytes).hexdigest(),
    }
    if clean_ca_bytes is not None:
        staged_digests["ca.crt"] = hashlib.sha256(clean_ca_bytes).hexdigest()
    staged_digests = {k: staged_digests[k] for k in sorted(staged_digests)}
    mkdtemp_kwargs = {"prefix": "dl29-validated-"}
    safe_parent = _safe_stage_parent(stage_parent)
    if safe_parent is not None:
        mkdtemp_kwargs["dir"] = str(safe_parent)
    stage_dir = Path(tempfile.mkdtemp(**mkdtemp_kwargs))
    try:
        _fchmod_real_dir(stage_dir, 0o700)
        lock_fd = _acquire_staging_dir_lock(stage_dir)
        with _STAGED_LOCKS_GUARD:
            _STAGED_LOCKS[str(stage_dir)] = lock_fd
        _STAGED_DIRS.append(str(stage_dir))
        _write_staging_marker(stage_dir, digests=staged_digests)
        cert_path = stage_dir / "server.crt"
        key_path = stage_dir / "key.pem"
        cert_path.write_bytes(clean_cert_bytes)
        key_path.write_bytes(clean_key_bytes)
        os.chmod(cert_path, 0o644)
        os.chmod(key_path, 0o600)
        ca_path = None
        if clean_ca_bytes is not None:
            ca_path = stage_dir / "ca.crt"
            ca_path.write_bytes(clean_ca_bytes)
            os.chmod(ca_path, 0o644)
    except BaseException:
        _release_staged_dir(stage_dir)
        raise
    return {
        "staged_dir": str(stage_dir),
        "staged_cert_file": str(cert_path),
        "staged_key_file": str(key_path),
        "staged_ca_file": str(ca_path) if ca_path is not None else None,
        "staged_digests": staged_digests,
    }


def _read_regular_file_checked(
    path,
    *,
    allowed_modes=None,
    perm_error_code="TLS_KEY_PERMISSIONS",
    unreadable_code="TLS_FILE_UNREADABLE",
):
    """Open regular file without following symlinks and verify file type/mode via fstat."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise sm.Refusal(unreadable_code) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise sm.Refusal(unreadable_code)
        if allowed_modes is not None and stat.S_IMODE(st.st_mode) not in allowed_modes:
            raise sm.Refusal(perm_error_code)
        with os.fdopen(fd, "rb") as handle:
            fd = None
            return handle.read()
    except sm.Refusal:
        raise
    except OSError:
        raise sm.Refusal(unreadable_code) from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_private_key_checked(key_path):
    """Open private key without following symlinks and enforce exact 0400/0600 mode via fstat."""
    return _read_regular_file_checked(
        key_path, allowed_modes=(0o400, 0o600), perm_error_code="TLS_KEY_PERMISSIONS"
    )


def custom_preflight(cert_file, key_file, bind_ip, domain=None, ca_file=None, *, stage_parent=None):
    """Validate a custom server certificate in a private staging dir before Nginx is mounted.

    Refuses unreadable or non-regular inputs, private keys whose mode is not
    0400 or 0600, a certificate/private-key mismatch, an expired or not-yet-valid
    certificate, missing SAN coverage for the bound IP/DNS name, and invalid trust
    chains (verifying against the system trust store when `ca_file` is absent).
    """
    cert = _require_regular_file(cert_file, "TLS_FILE_UNREADABLE")
    key = _require_regular_file(key_file, "TLS_FILE_UNREADABLE")
    key_bytes = _read_private_key_checked(key)
    clean_key_bytes = _extract_validated_pem_key(key_bytes, error_code="TLS_KEY_INVALID")
    ca = _require_regular_file(ca_file, "TLS_FILE_UNREADABLE") if ca_file else None
    cert_bytes = _read_regular_file_checked(cert)
    ca_bytes = _read_regular_file_checked(ca) if ca is not None else None

    safe_parent = _safe_stage_parent(stage_parent)
    stage_kwargs = {"prefix": ".tls-stage-", "dir": str(safe_parent)} if safe_parent is not None else {"prefix": "dl29-stage-"}
    with tempfile.TemporaryDirectory(**stage_kwargs) as tmp:
        stage_dir = Path(tmp)
        _fchmod_real_dir(stage_dir, 0o700)
        lock_fd = _acquire_staging_dir_lock(stage_dir)
        try:
            if safe_parent is not None:
                _write_staging_marker(stage_dir)
            sans, chain, summary, clean_cert_bytes, clean_ca_bytes = _validate_staged_material(
                stage_dir, cert_bytes, clean_key_bytes, bind_ip, domain=domain, ca_bytes=ca_bytes
            )
        finally:
            if stage_dir.exists() and not stage_dir.is_symlink():
                shutil.rmtree(stage_dir, ignore_errors=True)
            try:
                os.close(lock_fd)
            except OSError:
                pass

    staged = _persist_validated_bytes(clean_cert_bytes, clean_key_bytes, clean_ca_bytes, stage_parent=safe_parent)
    payload = {
        "mode": "custom",
        "cert_file": str(cert),
        "key_file": str(key),
        "ca_file": str(ca) if ca is not None else None,
        "chain": chain,
        "sans": sans,
        "mounts": custom_mounts(cert, key, ca),
        **summary,
        **staged,
    }
    return payload


def custom_mounts(cert, key, ca_file=None):
    """Advisory host-source mount strings for preflight JSON.

    The live Nginx overlay mounts the immutable ``tls-releases/<id>/`` copies,
    not these original host paths. Callers must not treat this list as the
    published bind sources.
    """
    mounts = [
        "%s:/etc/mega-tls/server.crt:ro" % Path(cert),
        "%s:/etc/mega-tls/key.pem:ro" % Path(key),
    ]
    if ca_file:
        mounts.append("%s:/etc/mega-tls/ca.crt:ro" % Path(ca_file))
    return mounts


def _fsync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_staged_file(source, target, mode):
    src_path = _require_regular_file(source, "TLS_FILE_UNREADABLE")
    data = _read_regular_file_checked(src_path)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        raise
    os.chmod(target, mode)
    return data


def _require_nonempty_path(value, *, code="TLS_ARGUMENT_INVALID"):
    if value is None:
        raise sm.Refusal(code)
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
        if not isinstance(raw, str) or not raw.strip():
            raise sm.Refusal(code)
        return Path(raw)
    if not isinstance(value, str) or not value.strip():
        raise sm.Refusal(code)
    return Path(value)


def _fchmod_real_dir(path, mode):
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        os.fchmod(fd, mode)
    except sm.Refusal:
        raise
    except OSError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _canonical_path_key(path):
    raw = str(path)
    try:
        raw = schema._expand_user_path(raw)
    except schema.ConfigError:
        pass
    cg = app._import_compose_gen()
    return cg._compare_path_key(cg._canonical_physical_path(raw))


def _paths_alias(path_a, path_b):
    raw_a = str(path_a)
    raw_b = str(path_b)
    try:
        exp_a = schema._expand_user_path(raw_a)
    except schema.ConfigError:
        exp_a = raw_a
    try:
        exp_b = schema._expand_user_path(raw_b)
    except schema.ConfigError:
        exp_b = raw_b
    if _canonical_path_key(exp_a) == _canonical_path_key(exp_b):
        return True
    try:
        if os.path.lexists(exp_a) and os.path.lexists(exp_b) and os.path.samefile(exp_a, exp_b):
            return True
    except OSError:
        pass
    return False


def _nonempty_path_or_none(value):
    if value is None:
        return None
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
        return Path(raw) if isinstance(raw, str) and raw.strip() else None
    if isinstance(value, str) and value.strip():
        return Path(value)
    return None


def _capture_input_inodes(paths):
    inodes = set()
    for p in paths:
        if p is None:
            continue
        try:
            raw = schema._expand_user_path(str(p))
        except schema.ConfigError:
            raw = str(p)
        try:
            if os.path.lexists(raw):
                st = os.stat(raw)
                inodes.add((st.st_dev, st.st_ino))
        except OSError:
            continue
    return inodes


def _reject_output_input_aliases(output_paths, input_paths, *, input_inodes=None):
    for out_p in output_paths:
        if out_p is None:
            continue
        for in_p in input_paths:
            if in_p is not None and _paths_alias(out_p, in_p):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
        if input_inodes:
            try:
                raw_out = schema._expand_user_path(str(out_p))
            except schema.ConfigError:
                raw_out = str(out_p)
            try:
                if os.path.lexists(raw_out):
                    st = os.stat(raw_out)
                    if (st.st_dev, st.st_ino) in input_inodes:
                        raise sm.Refusal("TLS_ARGUMENT_INVALID")
            except OSError:
                pass


def _is_within_or_equal_key(cand_key, parent_key):
    if cand_key == parent_key:
        return True
    prefix = parent_key if parent_key == "/" else parent_key + "/"
    return cand_key.startswith(prefix)


def _assert_no_symlink_below_root(path_obj, allowed_root, *, invalid_code="TLS_FILE_UNREADABLE"):
    """Verify no component strictly below `allowed_root` (inclusive of leaf) is a symlink."""
    rel = path_obj.relative_to(allowed_root)
    cur = allowed_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise sm.Refusal(invalid_code)


def _resolve_gateway_member_path(
    path_in,
    *,
    gateway_root=None,
    invalid_code="TLS_FILE_UNREADABLE",
    allow_home_symlink=False,
):
    """Validate path without symlinks at/below secrets/ or gateway_root; allow symlinked deploy roots."""
    p_in = _require_nonempty_path(path_in, code=invalid_code)
    if ".." in p_in.parts:
        raise sm.Refusal(invalid_code)
    cg = app._import_compose_gen()
    try:
        expanded = schema._expand_user_path(str(p_in))
        schema._reject_control(None, expanded)
        schema._validate_utf8_string(None, expanded)
        absp = Path(schema._safe_abspath(expanded))
    except schema.ConfigError:
        raise sm.Refusal(invalid_code) from None

    # Locate a `secrets/` ancestor if present; ancestors above `secrets/` may be symlinks
    # (e.g. symlinked $HOME or $MEGA2_DEPLOY_DIR), while `secrets/` and everything under it must not.
    sec_anc = None
    for cand in reversed((absp, *absp.parents)):
        if cg._is_secrets_dir_name(str(cand)):
            sec_anc = cand
            break
    if sec_anc is not None:
        dep_root = sec_anc.parent
        if os.path.lexists(dep_root) and not dep_root.is_dir():
            raise sm.Refusal(invalid_code)
        dep_phys = Path(cg._canonical_physical_path(str(dep_root)))
        if os.path.lexists(dep_phys) and not dep_phys.is_dir():
            raise sm.Refusal(invalid_code)
        rel = absp.relative_to(dep_root)
        cur = dep_phys
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise sm.Refusal(invalid_code)
        return Path(cg._canonical_physical_path(str(cur)))

    if allow_home_symlink:
        for env_key in ("HOME", "TMPDIR"):
            raw_base = (os.environ.get(env_key) or "").strip()
            if not raw_base:
                continue
            try:
                base_abs = Path(schema._safe_abspath(raw_base))
                absp.relative_to(base_abs)
            except (schema.ConfigError, ValueError):
                continue
            if os.path.lexists(base_abs) and not base_abs.is_dir():
                raise sm.Refusal(invalid_code)
            _assert_no_symlink_below_root(absp, base_abs, invalid_code=invalid_code)
            return absp

    try:
        schema._assert_no_symlink_path(absp)
    except schema.ConfigError:
        raise sm.Refusal(invalid_code) from None
    if absp.is_symlink():
        raise sm.Refusal(invalid_code)
    return absp


def _require_real_gateway_dir(gateway_dir, *, create=False, chmod_dir=False):
    root_in = _require_nonempty_path(gateway_dir)
    if ".." in root_in.parts or root_in.name in (".", ".."):
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    cg = app._import_compose_gen()
    try:
        expanded = schema._expand_user_path(str(root_in))
        schema._reject_control(None, expanded)
        schema._validate_utf8_string(None, expanded)
        absp = Path(schema._safe_abspath(expanded))
    except schema.ConfigError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    if str(absp) in ("/", "//") or absp.parent == absp or absp == Path(absp.anchor):
        raise sm.Refusal("TLS_FILE_UNREADABLE")

    is_secrets_child = cg._is_secrets_dir_name(str(absp.parent))
    if is_secrets_child:
        dep_root = absp.parent.parent
        if os.path.lexists(dep_root) and not dep_root.is_dir():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        dep_phys = Path(cg._canonical_physical_path(str(dep_root)))
        if os.path.lexists(dep_phys) and not dep_phys.is_dir():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        secrets_dir = dep_phys / absp.parent.name
        if secrets_dir.is_symlink() or (os.path.lexists(secrets_dir) and not secrets_dir.is_dir()):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        if create and not os.path.lexists(secrets_dir):
            try:
                dep_phys.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.mkdir(secrets_dir, 0o700)
            except FileExistsError:
                if secrets_dir.is_symlink() or not secrets_dir.is_dir():
                    raise sm.Refusal("TLS_FILE_UNREADABLE") from None
            except OSError:
                raise sm.Refusal("TLS_FILE_UNREADABLE") from None
        if os.path.lexists(secrets_dir):
            sec_fd = None
            try:
                sec_fd = os.open(
                    secrets_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                )
                if not stat.S_ISDIR(os.fstat(sec_fd).st_mode):
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
            except sm.Refusal:
                raise
            except OSError:
                raise sm.Refusal("TLS_FILE_UNREADABLE") from None
            finally:
                if sec_fd is not None:
                    try:
                        os.close(sec_fd)
                    except OSError:
                        pass
        root = secrets_dir / absp.name
    else:
        try:
            schema._assert_no_symlink_path(absp)
        except schema.ConfigError:
            raise sm.Refusal("TLS_FILE_UNREADABLE") from None
        root = absp

    if root.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    if os.path.lexists(root):
        if not root.is_dir():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
    elif create:
        try:
            if is_secrets_child:
                os.mkdir(root, 0o700)
            else:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except FileExistsError:
            if root.is_symlink() or not root.is_dir():
                raise sm.Refusal("TLS_FILE_UNREADABLE") from None
        except OSError:
            raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    else:
        if (root / "ca").is_symlink() or (root / "tls-releases").is_symlink():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        return root

    fd = None
    try:
        fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        if chmod_dir:
            os.fchmod(fd, 0o700)
    except sm.Refusal:
        raise
    except OSError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if (root / "ca").is_symlink() or (root / "tls-releases").is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    return root


def _require_real_releases_dir(
    root,
    *,
    create=False,
    require_exists=False,
    chmod_dir=False,
    missing_code="TLS_RECOVERY_FAILED",
    invalid_code="TLS_FILE_UNREADABLE",
):
    root = _require_real_gateway_dir(root, create=create, chmod_dir=False)
    releases = root / "tls-releases"
    if releases.is_symlink():
        raise sm.Refusal(invalid_code)
    if os.path.lexists(releases):
        if not releases.is_dir():
            raise sm.Refusal(invalid_code)
    elif create:
        try:
            os.mkdir(releases, 0o700)
        except FileExistsError:
            if releases.is_symlink() or not releases.is_dir():
                raise sm.Refusal(invalid_code) from None
        except OSError:
            raise sm.Refusal(invalid_code) from None
    elif require_exists:
        raise sm.Refusal(missing_code)
    else:
        return releases

    fd = None
    try:
        fd = os.open(releases, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise sm.Refusal(invalid_code)
        root_res = root.resolve()
        releases_res = releases.resolve()
        if (
            releases_res.parent != root_res
            or releases_res.name != "tls-releases"
            or not _is_within_dir(releases, root)
        ):
            raise sm.Refusal(invalid_code)
        if chmod_dir:
            os.fchmod(fd, 0o700)
    except sm.Refusal:
        raise
    except OSError:
        raise sm.Refusal(invalid_code) from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return releases


def write_tls_release(gateway_dir, result, *, expected_digests=None, keep_staging_marker=False):
    """Write an immutable versioned TLS release from preflight-staged bytes."""
    root = _require_real_gateway_dir(gateway_dir, create=True, chmod_dir=True)
    staged_cert = result.get("staged_cert_file")
    staged_key = result.get("staged_key_file")
    staged_ca = result.get("staged_ca_file")
    if not staged_cert or not staged_key:
        raise sm.Refusal("TLS_CUSTOM_FILES_REQUIRED")
    require_ca = bool(staged_ca)
    result_digests = _normalize_expected_tls_digests(
        result.get("staged_digests"), require_ca=require_ca, code="TLS_PREFLIGHT_MISMATCH"
    )
    if expected_digests is not None:
        explicit_digests = _normalize_expected_tls_digests(
            expected_digests, require_ca=require_ca, code="TLS_PREFLIGHT_MISMATCH"
        )
        if explicit_digests != result_digests:
            raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
    staged_parent = Path(staged_cert).parent
    marker_digests = _read_staging_marker_digests(staged_parent)
    if marker_digests is not None:
        if (
            _normalize_expected_tls_digests(
                marker_digests, require_ca=require_ca, code="TLS_PREFLIGHT_MISMATCH"
            )
            != result_digests
        ):
            raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")

    releases = _require_real_releases_dir(root, create=True, chmod_dir=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".tls-stage-", dir=root))
    stage_lock_fd = None
    try:
        _fchmod_real_dir(stage_dir, 0o700)
        stage_lock_fd = _acquire_staging_dir_lock(stage_dir)
        _write_staging_marker(stage_dir)
        staged_paths = {
            "cert_file": stage_dir / "server.crt",
            "key_file": stage_dir / "key.pem",
        }
        cert_raw = _copy_staged_file(staged_cert, staged_paths["cert_file"], 0o644)
        _, _, clean_cert = _extract_validated_pem_certs(cert_raw, error_code="TLS_CERT_INVALID")
        if clean_cert != cert_raw:
            staged_paths["cert_file"].write_bytes(clean_cert)
            _fsync_path(staged_paths["cert_file"])
        key_path = _require_regular_file(staged_key, "TLS_FILE_UNREADABLE")
        key_raw = _read_private_key_checked(key_path)
        clean_key = _extract_validated_pem_key(key_raw, error_code="TLS_KEY_INVALID")
        fd_k = os.open(
            staged_paths["key_file"],
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.fchmod(fd_k, 0o600)
            with os.fdopen(fd_k, "wb") as handle_k:
                fd_k = None
                handle_k.write(clean_key)
                handle_k.flush()
                os.fsync(handle_k.fileno())
        finally:
            if fd_k is not None:
                try:
                    os.close(fd_k)
                except OSError:
                    pass
        if staged_ca:
            staged_paths["ca_file"] = stage_dir / "ca.crt"
            ca_raw = _copy_staged_file(staged_ca, staged_paths["ca_file"], 0o644)
            _, _, clean_ca = _extract_validated_pem_certs(ca_raw, error_code="TLS_CERT_INVALID")
            if clean_ca != ca_raw:
                staged_paths["ca_file"].write_bytes(clean_ca)
                _fsync_path(staged_paths["ca_file"])

        actual_digests = {
            "server.crt": hashlib.sha256(_read_regular_file_checked(staged_paths["cert_file"])).hexdigest(),
            "key.pem": hashlib.sha256(_read_private_key_checked(staged_paths["key_file"])).hexdigest(),
        }
        if "ca_file" in staged_paths:
            actual_digests["ca.crt"] = hashlib.sha256(_read_regular_file_checked(staged_paths["ca_file"])).hexdigest()
        actual_digests = {k: actual_digests[k] for k in sorted(actual_digests)}
        if actual_digests != result_digests:
            raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")

        _verify_cert_key_pair(staged_paths["cert_file"], staged_paths["key_file"])
        _write_json_atomic(
            stage_dir / _RELEASE_MARKER_NAME,
            {"version": 1, "managed": "tls-gateway", "kind": "custom"},
            mode=0o600,
        )
        _fsync_path(stage_dir)

        releases = _require_real_releases_dir(root, create=False, require_exists=True, chmod_dir=True)
        release_dir = releases / secrets.token_hex(16)
        if os.path.lexists(release_dir):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        os.replace(stage_dir, release_dir)
        if not keep_staging_marker:
            _unlink_staging_marker(release_dir)
        _fchmod_real_dir(release_dir, 0o700)
        _record_release_ownership(releases, release_dir)
        _fsync_path(release_dir)
        _fsync_path(releases)
        _fsync_path(root)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        if stage_lock_fd is not None:
            try:
                os.close(stage_lock_fd)
            except OSError:
                pass

    published = {
        "cert_file": str(release_dir / "server.crt"),
        "key_file": str(release_dir / "key.pem"),
        "release_dir": str(release_dir),
        "digests": result_digests,
    }
    if staged_ca:
        published["ca_file"] = str(release_dir / "ca.crt")
    return published


def _tls_snapshot(tls_dir, *, allow_staging_marker=False):
    tls_dir = Path(tls_dir)
    if not tls_dir.is_dir() or tls_dir.is_symlink():
        return None
    snapshot = {}
    for path in sorted(tls_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            return None
        if allow_staging_marker and path.name == _STAGING_MARKER_NAME:
            continue
        if path.name not in _ALLOWED_TLS_DIR_NAMES:
            return None
        snapshot[path.name] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    if "server.crt" not in snapshot or "key.pem" not in snapshot:
        return None
    return snapshot


def _stage_tls_snapshot_dir(parent_dir, snapshot):
    """Create a locked, marked `.tls-restore-*` staging dir before copying key bytes."""
    staged = Path(tempfile.mkdtemp(prefix=".tls-restore-", dir=parent_dir))
    stage_lock_fd = None
    try:
        _fchmod_real_dir(staged, 0o700)
        stage_lock_fd = _acquire_staging_dir_lock(staged)
        _write_staging_marker(staged)
        for name, (data, mode) in snapshot.items():
            target = staged / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            try:
                os.fchmod(fd, mode)
                with os.fdopen(fd, "wb") as handle:
                    fd = None
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if target.exists() and not target.is_symlink():
                    os.chmod(target, mode)
        _fsync_path(staged)
        return staged, stage_lock_fd
    except BaseException:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
        if stage_lock_fd is not None:
            try:
                os.close(stage_lock_fd)
            except OSError:
                pass
        raise


def _restore_tls_snapshot(tls_dir, snapshot, failed_dir=None):
    """Restore `tls_dir` via staged atomic swap; never delete live `tls_dir` before replacement is synced."""
    tls_dir = Path(tls_dir)
    quarantine = Path(failed_dir) if failed_dir is not None else None
    if snapshot is None:
        if tls_dir.exists() or tls_dir.is_symlink():
            if tls_dir.is_dir() and not tls_dir.is_symlink():
                if quarantine is not None:
                    if os.path.lexists(quarantine):
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    failed = quarantine
                else:
                    failed = tls_dir.parent / (".tls-failed-" + secrets.token_hex(8))
                os.replace(tls_dir, failed)
                _fsync_path(tls_dir.parent)
                _cleanup_quarantine_dir(tls_dir.parent, failed)
            else:
                tls_dir.unlink()
                _fsync_path(tls_dir.parent)
        elif quarantine is not None:
            _cleanup_quarantine_dir(tls_dir.parent, quarantine)
        return
    staged, stage_lock_fd = _stage_tls_snapshot_dir(tls_dir.parent, snapshot)
    failed = None
    try:
        _unlink_staging_marker(staged)
        _fsync_path(staged)
        if tls_dir.exists() or tls_dir.is_symlink():
            if tls_dir.is_dir() and not tls_dir.is_symlink():
                if quarantine is not None and not os.path.lexists(quarantine):
                    failed = quarantine
                else:
                    failed = tls_dir.parent / (".tls-failed-" + secrets.token_hex(8))
                os.replace(tls_dir, failed)
            else:
                tls_dir.unlink()
        try:
            os.replace(staged, tls_dir)
        except BaseException:
            if failed is not None and failed.exists() and not tls_dir.exists():
                try:
                    os.replace(failed, tls_dir)
                except OSError:
                    pass
            raise
        os.chmod(tls_dir, 0o700)
        _fsync_path(tls_dir)
        _fsync_path(tls_dir.parent)
        _cleanup_quarantine_dir(tls_dir.parent, failed)
        if quarantine is not None and quarantine != failed:
            _cleanup_quarantine_dir(tls_dir.parent, quarantine)
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
        if stage_lock_fd is not None:
            try:
                os.close(stage_lock_fd)
            except OSError:
                pass


def _overlay_source_paths(dest_path, *, strict=False, raise_on_oserror=False, raise_on_invalid=False):
    """Collect resolved host bind paths from an overlay relative to the overlay directory."""
    dest_path = Path(dest_path)
    found = set()
    try:
        st = os.lstat(dest_path)
    except FileNotFoundError:
        return found
    except OSError:
        if raise_on_oserror:
            raise
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED") from None
        return found
    if stat.S_ISLNK(st.st_mode):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Refusing symlinked gateway overlay %s" % dest_path)
        return found
    if not stat.S_ISREG(st.st_mode):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Gateway overlay %s is not a regular file" % dest_path)
        return found
    try:
        overlay_dir = Path(schema._safe_abspath(str(dest_path))).parent
        raw = dest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        if raise_on_oserror:
            raise
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED") from None
        return found
    except schema.ConfigError:
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED") from None
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay path %s" % dest_path) from None
        return found
    try:
        document = json.loads(raw)
    except ValueError as exc:
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED") from None
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Malformed gateway overlay %s: %s" % (dest_path, exc)) from exc
        return found
    if not isinstance(document, dict):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay schema in %s" % dest_path)
        return found
    services = document.get("services")
    if not isinstance(services, dict) or (raise_on_invalid and not services):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay services schema in %s" % dest_path)
        return found
    tls_targets_seen = {}
    for svc_name, service in services.items():
        if not isinstance(service, dict):
            if strict:
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            if raise_on_invalid:
                raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay service entry in %s" % dest_path)
            continue
        volumes = service.get("volumes")
        if volumes is None:
            if raise_on_invalid and svc_name == "nginx":
                raise sm.Refusal("TLS_FILE_UNREADABLE", "Missing nginx volumes in gateway overlay %s" % dest_path)
            continue
        if not isinstance(volumes, list):
            if strict:
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            if raise_on_invalid:
                raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay volumes schema in %s" % dest_path)
            continue
        if raise_on_invalid and svc_name == "nginx" and not volumes:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Empty nginx volumes in gateway overlay %s" % dest_path)
        for volume in volumes:
            source = None
            target = None
            is_valid_ro_bind = False
            if isinstance(volume, dict):
                source = volume.get("source")
                if source is not None and not isinstance(source, str):
                    if strict:
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    if raise_on_invalid:
                        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay volume source in %s" % dest_path)
                    source = None
                target = volume.get("target")
                is_valid_ro_bind = (
                    volume.get("type") == "bind"
                    and volume.get("read_only") is True
                    and isinstance(source, str)
                    and bool(source.strip())
                )
            elif isinstance(volume, str) and volume:
                parts = volume.split(":")
                source = parts[0]
                if len(parts) >= 2:
                    target = parts[1]
                    opts = [opt.strip() for opt in parts[2].split(",")] if len(parts) >= 3 else []
                    is_valid_ro_bind = bool(source.strip()) and "ro" in opts
            else:
                if strict:
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
                if raise_on_invalid:
                    raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay volume entry in %s" % dest_path)
                continue
            if raise_on_invalid and svc_name == "nginx" and target in (
                "/etc/mega-tls",
                "/etc/mega-tls/server.crt",
                "/etc/mega-tls/key.pem",
            ):
                if not is_valid_ro_bind or target in tls_targets_seen:
                    raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS bind mount in gateway overlay %s" % dest_path)
                tls_targets_seen[target] = source
            is_bind, src_path, _is_ro, invalid = _parse_overlay_bind_entry(volume, overlay_dir)
            if invalid or (is_bind and src_path is None):
                if strict:
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
                if raise_on_invalid:
                    raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway overlay volume entry in %s" % dest_path)
                continue
            if not is_bind or src_path is None:
                continue
            try:
                resolved_src = src_path.resolve()
            except OSError:
                if strict:
                    raise sm.Refusal("TLS_RECOVERY_FAILED") from None
                resolved_src = Path(os.path.abspath(str(src_path)))
            found.add(str(resolved_src))
    if raise_on_invalid:
        nginx_svc = services.get("nginx")
        if not isinstance(nginx_svc, dict) or not isinstance(nginx_svc.get("volumes"), list) or not nginx_svc.get("volumes"):
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Missing nginx TLS volumes in gateway overlay %s" % dest_path)
        has_dir_mount = "/etc/mega-tls" in tls_targets_seen
        has_file_mounts = "/etc/mega-tls/server.crt" in tls_targets_seen and "/etc/mega-tls/key.pem" in tls_targets_seen
        has_partial_files = "/etc/mega-tls/server.crt" in tls_targets_seen or "/etc/mega-tls/key.pem" in tls_targets_seen
        if (has_dir_mount and has_partial_files) or (not has_dir_mount and not has_file_mounts):
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Gateway overlay %s lacks a valid TLS bind mount" % dest_path)
    return found


def _path_is_referenced(path, referenced):
    candidate = Path(path)
    try:
        resolved = candidate.resolve()
    except OSError:
        return True
    for item in referenced:
        other = Path(item)
        try:
            other_resolved = other.resolve()
        except OSError:
            return True
        if other_resolved == resolved:
            return True
        try:
            other_resolved.relative_to(resolved)
            return True
        except ValueError:
            pass
        try:
            resolved.relative_to(other_resolved)
            return True
        except ValueError:
            pass
    return False


def _remove_unreferenced_tree(path, referenced):
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return
    if _path_is_referenced(path, referenced):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
        return
    try:
        path.unlink()
    except OSError:
        pass


_GATEWAY_LOCK_NONBLOCKING = contextvars.ContextVar("_GATEWAY_LOCK_NONBLOCKING", default=False)


@contextmanager
def _nonblocking_gateway_lock_scope():
    token = _GATEWAY_LOCK_NONBLOCKING.set(True)
    try:
        yield
    finally:
        _GATEWAY_LOCK_NONBLOCKING.reset(token)


@contextmanager
def _tls_gateway_lock(gateway_dir):
    root = _require_real_gateway_dir(gateway_dir, create=True, chmod_dir=True)
    lock_path = root / _GATEWAY_LOCK_NAME
    if lock_path.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        os.fchmod(fd, 0o600)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    blocking = not _GATEWAY_LOCK_NONBLOCKING.get()
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        flock_flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flock_flags)
        except OSError as exc:
            if not blocking and (
                isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
            ):
                raise sm.Refusal("TLS_GATEWAY_BUSY") from None
            raise
        yield


def _peek_pending_install_lock(root):
    pending_path = Path(root) / _PENDING_ACTIVATION_NAME
    if pending_path.is_symlink() or not pending_path.is_file():
        return None
    try:
        record = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    raw = record.get("install_lock")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw)


def _verify_inherited_install_lock_fd(root, install_lock_fd, explicit_lock=None):
    """Verify inherited `install_lock_fd` is a regular file matching the lock path and holding LOCK_EX."""
    if not isinstance(install_lock_fd, int) or isinstance(install_lock_fd, bool) or install_lock_fd < 3:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    try:
        fd_st = os.fstat(install_lock_fd)
    except OSError:
        raise sm.Refusal("TLS_ARGUMENT_INVALID") from None
    if not stat.S_ISREG(fd_st.st_mode):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")

    if explicit_lock is not None:
        targets = [explicit_lock]
    else:
        recorded = _peek_pending_install_lock(root)
        targets = [cand for cand in (recorded, root / "install.lock", root.parent / "install.lock") if cand is not None]

    for cand in targets:
        try:
            cand = _resolve_gateway_member_path(cand, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE")
        except sm.Refusal:
            if explicit_lock is not None:
                raise
            continue
        if cand.is_symlink():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        check_fd = None
        try:
            try:
                check_fd = os.open(cand, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError:
                if explicit_lock is not None:
                    raise sm.Refusal("TLS_ARGUMENT_INVALID") from None
                continue
            except OSError:
                raise sm.Refusal("TLS_FILE_UNREADABLE") from None
            path_st = os.fstat(check_fd)
            if not stat.S_ISREG(path_st.st_mode):
                if explicit_lock is not None:
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                continue
            if (fd_st.st_dev, fd_st.st_ino) != (path_st.st_dev, path_st.st_ino):
                continue
            try:
                fcntl.flock(check_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                try:
                    fcntl.flock(install_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc2:
                    if exc2.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise sm.Refusal("TLS_GATEWAY_BUSY") from None
                    raise
                return os.path.realpath(cand)
            else:
                try:
                    fcntl.flock(check_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
        finally:
            if check_fd is not None:
                try:
                    os.close(check_fd)
                except OSError:
                    pass
    raise sm.Refusal("TLS_ARGUMENT_INVALID")


def _open_safe_install_lock_rw(lock_path, *, gateway_root=None):
    """Safely create or open an install.lock regular file with O_NOFOLLOW and mode 0600."""
    lock_p = _resolve_gateway_member_path(lock_path, gateway_root=gateway_root, invalid_code="TLS_FILE_UNREADABLE")
    if lock_p.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    fd = None
    try:
        fd = os.open(lock_p, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        os.fchmod(fd, 0o600)
        return fd
    except sm.Refusal:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None


def _assert_not_gateway_lock_alias(root, candidate_path, *, candidate_dev_ino=None):
    """Refuse install.lock candidates aliasing .tls-gateway.lock by path or inode."""
    gw_lock_path = Path(root) / _GATEWAY_LOCK_NAME
    gw_lock_real = os.path.realpath(gw_lock_path)
    gw_dev_ino = None
    if os.path.lexists(gw_lock_path) and not gw_lock_path.is_symlink():
        try:
            st_gw = os.stat(gw_lock_path)
            gw_dev_ino = (st_gw.st_dev, st_gw.st_ino)
        except OSError:
            gw_dev_ino = None
    if candidate_path is not None and os.path.realpath(candidate_path) == gw_lock_real:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if gw_dev_ino is not None:
        if candidate_dev_ino is not None and candidate_dev_ino == gw_dev_ino:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        if (
            candidate_path is not None
            and os.path.lexists(candidate_path)
            and not Path(candidate_path).is_symlink()
        ):
            try:
                st_cand = os.stat(candidate_path)
            except OSError:
                st_cand = None
            if st_cand is not None and (st_cand.st_dev, st_cand.st_ino) == gw_dev_ino:
                raise sm.Refusal("TLS_ARGUMENT_INVALID")


def _assert_not_managed_state_lock_path(root, candidate_path, *, candidate_dev_ino=None):
    """Refuse install.lock candidates targeting or hard-linking managed CA/TLS/release/journal paths."""
    root_res = Path(os.path.realpath(str(root)))
    managed_names = (
        CA_DIR_NAME,
        TLS_DIR_NAME,
        "tls-releases",
        _RESERVATIONS_DIR_NAME,
        _GATEWAY_LOCK_NAME,
        _PENDING_ACTIVATION_NAME,
        _PENDING_AUTO_CA_NAME,
        _COMMITTED_STATE_NAME,
        _COMPLETED_BACKUPS_NAME,
    )
    if candidate_path is not None:
        cand_res = Path(os.path.realpath(str(candidate_path)))
        if cand_res == root_res:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        try:
            rel_parts = cand_res.relative_to(root_res).parts
        except ValueError:
            rel_parts = ()
        if rel_parts:
            head = rel_parts[0]
            if head in managed_names or head.startswith((".tls-", ".ca-", "gateway-")):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
    managed_paths = [root_res / name for name in managed_names]
    if os.path.isdir(root_res):
        try:
            with os.scandir(root_res) as it:
                for entry in it:
                    if entry.name.startswith((".tls-", ".ca-", "gateway-")):
                        managed_paths.append(Path(entry.path))
        except OSError:
            pass
    managed_dev_inos = set()
    for mpath in managed_paths:
        if os.path.lexists(mpath) and not Path(mpath).is_symlink():
            try:
                st_m = os.stat(mpath)
                managed_dev_inos.add((st_m.st_dev, st_m.st_ino))
                if os.path.isdir(mpath):
                    for cur_root, dirs, files in os.walk(mpath, followlinks=False):
                        cur_p = Path(cur_root)
                        for fname in files:
                            fp = cur_p / fname
                            if not fp.is_symlink():
                                try:
                                    st_f = os.stat(fp)
                                    managed_dev_inos.add((st_f.st_dev, st_f.st_ino))
                                except OSError:
                                    pass
                        dirs[:] = [d for d in dirs if not (cur_p / d).is_symlink()]
            except OSError:
                pass
    if candidate_dev_ino is not None and candidate_dev_ino in managed_dev_inos:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if (
        candidate_path is not None
        and os.path.lexists(candidate_path)
        and not Path(candidate_path).is_symlink()
    ):
        try:
            st_c = os.stat(candidate_path)
        except OSError:
            st_c = None
        if st_c is not None and (st_c.st_dev, st_c.st_ino) in managed_dev_inos:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")


def init_install_lock(gateway_dir, install_lock=None):
    """Create the canonical project gateway directory and 0600 install.lock safely."""
    root_probe = _require_real_gateway_dir(gateway_dir, create=False)
    lock_p = (
        _resolve_gateway_member_path(
            _require_nonempty_path(install_lock), gateway_root=root_probe, invalid_code="TLS_FILE_UNREADABLE"
        )
        if install_lock is not None
        else (root_probe / "install.lock")
    )
    _assert_not_gateway_lock_alias(root_probe, lock_p)
    _assert_not_managed_state_lock_path(root_probe, lock_p)
    root = _require_real_gateway_dir(root_probe, create=True, chmod_dir=True)
    lock_p = (
        _resolve_gateway_member_path(
            _require_nonempty_path(install_lock), gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
        if install_lock is not None
        else (root / "install.lock")
    )
    _assert_not_gateway_lock_alias(root, lock_p)
    _assert_not_managed_state_lock_path(root, lock_p)
    fd = _open_safe_install_lock_rw(lock_p, gateway_root=root)
    os.close(fd)
    return {"gateway_dir": str(root), "install_lock": str(lock_p)}


@contextmanager
def _tls_operation_locks(
    gateway_dir,
    *,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
    blocking=False,
):
    """Acquire install.lock(s) in canonical resolved-path order before .tls-gateway.lock."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    explicit_lock = (
        _resolve_gateway_member_path(
            _require_nonempty_path(install_lock), gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
        if install_lock is not None
        else None
    )
    if explicit_lock is not None:
        _assert_not_gateway_lock_alias(root, explicit_lock)
        _assert_not_managed_state_lock_path(root, explicit_lock)
    verified_real = None
    verified_dev_ino = None
    if in_install_lock:
        if install_lock_fd is None:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        verified_real = _verify_inherited_install_lock_fd(root, install_lock_fd, explicit_lock=explicit_lock)
        try:
            st_v = os.fstat(install_lock_fd)
            verified_dev_ino = (st_v.st_dev, st_v.st_ino)
        except OSError:
            verified_dev_ino = None
        _assert_not_gateway_lock_alias(root, verified_real, candidate_dev_ino=verified_dev_ino)
        _assert_not_managed_state_lock_path(root, verified_real, candidate_dev_ino=verified_dev_ino)
    elif install_lock_fd is not None:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")

    root = _require_real_gateway_dir(root, create=True, chmod_dir=True)

    with ExitStack() as stack:
        held_realpaths = set()
        deadline = time.monotonic() + 2.0
        while True:
            stack.close()
            held_realpaths = {verified_real} if verified_real is not None else set()
            held_dev_inos = {verified_dev_ino} if verified_dev_ino is not None else set()
            raw_candidates = []
            if explicit_lock is not None:
                raw_candidates.append((explicit_lock, True))
            recorded = _peek_pending_install_lock(root)
            if recorded is not None:
                raw_candidates.append((recorded, False))
            raw_candidates.append((root / "install.lock", True))
            raw_candidates.append((root.parent / "install.lock", False))

            by_real = {}
            for cand, create_if_missing in raw_candidates:
                cand = _resolve_gateway_member_path(cand, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE")
                if cand.is_symlink():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                if not cand.exists():
                    if not create_if_missing:
                        continue
                elif not cand.is_file():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                _assert_not_gateway_lock_alias(root, cand)
                _assert_not_managed_state_lock_path(root, cand)
                real = os.path.realpath(cand)
                prev = by_real.get(real)
                if prev is None:
                    by_real[real] = (cand, create_if_missing)
                else:
                    by_real[real] = (prev[0], prev[1] or create_if_missing)

            retry_contended = False
            for real in sorted(by_real):
                cand, create_if_missing = by_real[real]
                if real in held_realpaths:
                    continue
                if create_if_missing:
                    fd = _open_safe_install_lock_rw(cand, gateway_root=root)
                    mode = "r+b"
                else:
                    try:
                        fd = os.open(cand, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    except FileNotFoundError:
                        continue
                    except OSError:
                        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        os.close(fd)
                        raise sm.Refusal("TLS_FILE_UNREADABLE")
                    mode = "rb"
                handle = os.fdopen(fd, mode)
                st_h = os.fstat(handle.fileno())
                dev_ino = (st_h.st_dev, st_h.st_ino)
                real_after = os.path.realpath(cand)
                try:
                    _assert_not_gateway_lock_alias(root, real_after, candidate_dev_ino=dev_ino)
                except BaseException:
                    handle.close()
                    raise
                if real_after in held_realpaths or dev_ino in held_dev_inos:
                    handle.close()
                    continue
                # When an inherited lock is already held and cannot be released, avoid blocking
                # on any lock ordered before it so opposite lock-order deadlocks cannot occur.
                need_nonblocking = (not blocking) or (verified_real is not None and real_after < verified_real)
                flock_flags = (fcntl.LOCK_EX | fcntl.LOCK_NB) if need_nonblocking else fcntl.LOCK_EX
                try:
                    fcntl.flock(handle.fileno(), flock_flags)
                except OSError as exc:
                    handle.close()
                    if need_nonblocking and (
                        isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
                    ):
                        if blocking and time.monotonic() < deadline:
                            retry_contended = True
                            break
                        raise sm.Refusal("TLS_GATEWAY_BUSY") from None
                    raise
                stack.enter_context(handle)
                held_realpaths.add(real_after)
                held_dev_inos.add(dev_ino)

            if retry_contended:
                stack.close()
                time.sleep(0.02)
                continue

            if blocking:
                stack.enter_context(_tls_gateway_lock(root))
            else:
                with _nonblocking_gateway_lock_scope():
                    stack.enter_context(_tls_gateway_lock(root))
            recorded_under_lock = _peek_pending_install_lock(root)
            if (
                recorded_under_lock is not None
                and not recorded_under_lock.is_symlink()
                and recorded_under_lock.is_file()
                and os.path.realpath(recorded_under_lock) not in held_realpaths
            ):
                continue
            yield
            return


def _write_json_atomic(target, payload, mode=0o600):
    target = Path(target)
    data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    staged = _stage_sibling_file(target, data, mode=mode)
    try:
        os.replace(staged, target)
        os.chmod(target, mode)
        _fsync_path(target)
        _fsync_path(target.parent)
    except BaseException:
        if staged.exists() or staged.is_symlink():
            try:
                staged.unlink()
            except OSError:
                pass
        raise


def _load_committed_state(root):
    path = Path(root) / _COMMITTED_STATE_NAME
    if path.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    fd = None
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        return {"current": None, "previous": None, "replaced_sources": []}
    except OSError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = None
            raw_text = handle.read()
    except sm.Refusal:
        raise
    except (OSError, UnicodeDecodeError):
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        data = json.loads(raw_text)
    except ValueError:
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID") from None
    if not isinstance(data, dict):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    expected_keys = {"current", "previous", "replaced_sources"}
    if set(data.keys()) != expected_keys:
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    current = data["current"]
    previous = data["previous"]
    replaced = data["replaced_sources"]
    releases_dir = Path(root) / "tls-releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir() or not _is_within_dir(releases_dir, root):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if current is not None and (not isinstance(current, str) or not current.strip()):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if previous is not None and (not isinstance(previous, str) or not previous.strip()):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if not isinstance(replaced, list) or not all(isinstance(item, str) and bool(item.strip()) for item in replaced):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if current is None and (previous is not None or not replaced):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")

    def _validate_release_ref(raw_ref):
        ref_path = Path(raw_ref)
        if not ref_path.is_absolute() or ref_path.is_symlink():
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        try:
            ref_res = ref_path.resolve()
        except OSError:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID") from None
        legacy = {ref_res} if _is_legacy_custom_release_dir_shape(ref_res) else None
        verified = _verified_release_dir_candidate(releases_dir, ref_path, legacy_allowed=legacy)
        if verified is None:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        return str(verified)

    return {
        "current": _validate_release_ref(current) if current is not None else None,
        "previous": _validate_release_ref(previous) if previous is not None else None,
        "replaced_sources": [_validate_release_ref(item) for item in replaced],
    }


def _load_completed_backups(root):
    """Read and validate `.tls-completed-backups.json` sidecar without mutating disk."""
    path = Path(root) / _COMPLETED_BACKUPS_NAME
    if path.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return []
    except OSError:
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = None
            raw_text = handle.read()
    except sm.Refusal:
        raise
    except (OSError, UnicodeDecodeError):
        raise sm.Refusal("TLS_FILE_UNREADABLE") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        data = json.loads(raw_text)
    except ValueError:
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID") from None
    if not isinstance(data, dict) or set(data.keys()) != {"completed_backups"}:
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    completed = data.get("completed_backups")
    if not isinstance(completed, list):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if not completed:
        return []
    releases_dir = Path(root) / "tls-releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir() or not _is_within_dir(releases_dir, root):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    releases_res = releases_dir.resolve()
    completed_list = []
    for item in completed:
        if not isinstance(item, dict) or set(item.keys()) != {"path", "name", "digests"}:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        raw_path = item["path"]
        raw_name = item["name"]
        raw_digests = item["digests"]
        if (
            not isinstance(raw_path, str)
            or not raw_path.strip()
            or ".." in raw_path.replace("\\", "/").split("/")
            or not isinstance(raw_name, str)
            or not raw_name.startswith("prev-")
            or "/" in raw_name
            or "\\" in raw_name
            or raw_name in (".", "..")
        ):
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        item_path = Path(raw_path)
        if not item_path.is_absolute() or ".." in item_path.parts or item_path.name != raw_name:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        try:
            schema._assert_no_symlink_path(item_path.parent)
            parent_res = item_path.parent.resolve()
        except (schema.ConfigError, OSError):
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID") from None
        if parent_res != releases_res:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        norm_digests = _normalize_expected_tls_digests(raw_digests, code="TLS_COMMITTED_STATE_INVALID")
        completed_list.append({
            "path": str(parent_res / raw_name),
            "name": raw_name,
            "digests": norm_digests,
        })
    return completed_list


def _save_completed_backups(root, backups):
    """Persist `.tls-completed-backups.json` atomically (mode 0600), or unlink when empty."""
    root_path = Path(root)
    path = root_path / _COMPLETED_BACKUPS_NAME
    if path.is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    if os.path.lexists(path):
        try:
            st = os.lstat(path)
        except OSError:
            raise sm.Refusal("TLS_FILE_UNREADABLE") from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
    if not backups:
        if os.path.lexists(path):
            path.unlink()
            _fsync_path(root_path)
        return
    _write_json_atomic(path, {"completed_backups": backups}, mode=0o600)


def _record_completed_backup(root, previous_dir, *, expected_digests=None):
    if previous_dir is None:
        return
    prev_path = Path(previous_dir)
    if not os.path.lexists(prev_path):
        return
    releases_dir = _require_real_releases_dir(root, create=False, require_exists=True)
    releases_res = releases_dir.resolve()
    if (
        prev_path.is_symlink()
        or not prev_path.is_dir()
        or ".." in prev_path.parts
        or not prev_path.name.startswith("prev-")
        or not _is_within_dir(prev_path, releases_res)
        or prev_path.parent.resolve() != releases_res
    ):
        raise sm.Refusal("TLS_RECOVERY_FAILED", "Completed backup path failed ownership verification.")
    try:
        actual_digests = _dir_digests(prev_path)
    except OSError as exc:
        raise sm.Refusal("TLS_RECOVERY_FAILED", "Cannot read completed backup directory: %s" % exc) from exc
    if actual_digests is None:
        raise sm.Refusal("TLS_RECOVERY_FAILED", "Completed backup directory contains non-regular entries.")
    normalized_actual = _normalize_expected_tls_digests(actual_digests, code="TLS_RECOVERY_FAILED")
    if expected_digests is not None:
        normalized_expected = _normalize_expected_tls_digests(expected_digests, code="TLS_RECOVERY_FAILED")
        if normalized_actual != normalized_expected:
            raise sm.Refusal("TLS_RECOVERY_FAILED", "Completed backup digests do not match expected prior TLS pair.")
    backups = _load_completed_backups(root)
    entry = {
        "path": str(releases_res / prev_path.name),
        "name": prev_path.name,
        "digests": normalized_actual,
    }
    if entry not in backups:
        backups.append(entry)
    _save_completed_backups(root, backups)


def _release_dirs_from_paths(releases_dir, paths, *, raise_on_oserror=False, raise_on_invalid=False):
    releases_path = Path(releases_dir)
    try:
        rel_dir_st = os.lstat(releases_path)
    except FileNotFoundError:
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Missing tls-releases directory %s" % releases_path) from None
        return []
    except OSError:
        if raise_on_oserror:
            raise
        return []
    if stat.S_ISLNK(rel_dir_st.st_mode) or not stat.S_ISDIR(rel_dir_st.st_mode):
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid tls-releases directory %s" % releases_path)
        return []
    try:
        releases_resolved = releases_path.resolve()
    except OSError:
        if raise_on_oserror:
            raise
        return []
    found = []
    for raw in paths:
        raw_path = Path(raw)
        try:
            raw_st = os.lstat(raw_path)
        except FileNotFoundError:
            continue
        except OSError:
            if raise_on_oserror:
                raise
            continue
        if stat.S_ISLNK(raw_st.st_mode):
            continue
        if not _is_within_dir(raw_path, releases_path, raise_on_oserror=raise_on_oserror):
            continue
        try:
            candidate = raw_path.resolve()
        except OSError:
            if raise_on_oserror:
                raise
            continue
        try:
            rel = candidate.relative_to(releases_resolved)
        except ValueError:
            continue
        if rel.parts:
            rel_candidate = releases_path / rel.parts[0]
            try:
                cand_st = os.lstat(rel_candidate)
            except FileNotFoundError:
                continue
            except OSError:
                if raise_on_oserror:
                    raise
                continue
            if stat.S_ISLNK(cand_st.st_mode):
                if raise_on_invalid:
                    raise sm.Refusal("TLS_FILE_UNREADABLE", "Symlinked release directory %s" % rel_candidate)
                continue
            try:
                top = str(rel_candidate.resolve())
            except OSError:
                if raise_on_oserror:
                    raise
                continue
            if top not in found:
                found.append(top)
    return found


def _overlay_release_dirs(gateway_dir, overlay_path, *, raise_on_oserror=False, raise_on_invalid=False):
    root = Path(gateway_dir)
    try:
        root_st = os.lstat(root)
    except FileNotFoundError:
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Missing gateway directory %s" % root) from None
        return []
    except OSError:
        if raise_on_oserror:
            raise
        return []
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid gateway directory %s" % root)
        return []
    releases_dir = root / "tls-releases"
    try:
        rel_st = os.lstat(releases_dir)
    except FileNotFoundError:
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Missing tls-releases directory %s" % releases_dir) from None
        return []
    except OSError:
        if raise_on_oserror:
            raise
        return []
    if (
        stat.S_ISLNK(rel_st.st_mode)
        or not stat.S_ISDIR(rel_st.st_mode)
        or not _is_within_dir(releases_dir, root, raise_on_oserror=raise_on_oserror)
    ):
        if raise_on_invalid:
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid tls-releases directory %s" % releases_dir)
        return []
    return _release_dirs_from_paths(
        releases_dir,
        _overlay_source_paths(overlay_path, raise_on_oserror=raise_on_oserror, raise_on_invalid=raise_on_invalid),
        raise_on_oserror=raise_on_oserror,
        raise_on_invalid=raise_on_invalid,
    )


def _dir_digests(directory):
    directory = Path(directory)
    if not directory.is_dir() or directory.is_symlink():
        return None
    digests = {}
    for item in sorted(directory.iterdir()):
        if item.is_symlink() or not item.is_file():
            return None
        digests[item.name] = hashlib.sha256(item.read_bytes()).hexdigest()
    return digests


def _is_within_dir(candidate, parent, *, raise_on_oserror=False):
    try:
        cand_path = Path(candidate)
        parent_path = Path(parent)
        try:
            p_st = os.lstat(parent_path)
            if stat.S_ISLNK(p_st.st_mode):
                return False
        except FileNotFoundError:
            pass
        try:
            c_st = os.lstat(cand_path)
            if stat.S_ISLNK(c_st.st_mode):
                return False
        except FileNotFoundError:
            pass
        parent_checked = _resolve_gateway_member_path(parent_path, allow_home_symlink=True)
        cand_checked = _resolve_gateway_member_path(cand_path, gateway_root=parent_checked, allow_home_symlink=True)
        cand_res = cand_checked.resolve()
        parent_res = parent_checked.resolve()
    except (sm.Refusal, schema.ConfigError):
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if cand_res == parent_res:
        return False
    try:
        cand_res.relative_to(parent_res)
        return True
    except ValueError:
        return False


def _validate_journal_tls_dir(root, root_res, tls_raw):
    """Require the exact canonical direct child `root/tls` and reject traversal before resolving."""
    if not isinstance(tls_raw, str) or not tls_raw.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if ".." in tls_raw.replace("\\", "/").split("/"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    tls_dir = Path(tls_raw)
    if (
        (root.is_absolute() and not tls_dir.is_absolute())
        or ".." in tls_dir.parts
        or tls_dir.is_symlink()
        or tls_dir.name != "tls"
        or not _is_within_dir(tls_dir, root)
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    try:
        tls_parent_res = tls_dir.parent.resolve()
        tls_res = tls_dir.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if tls_parent_res != root_res or tls_res != (root_res / "tls"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    return tls_dir, tls_res


def _validate_journal_failed_dir(root, root_res, failed_raw, forbidden_targets, *, allow_none=False):
    """Validate a `.tls-failed-*` quarantine directory path recorded in a recovery journal."""
    if failed_raw is None:
        if allow_none:
            return None
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if not isinstance(failed_raw, str) or not failed_raw.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if ".." in failed_raw.replace("\\", "/").split("/"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    failed_dir = Path(failed_raw)
    if (
        (root.is_absolute() and not failed_dir.is_absolute())
        or failed_dir.is_symlink()
        or ".." in failed_dir.parts
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    try:
        failed_dir = _resolve_gateway_member_path(
            failed_dir, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
        )
        failed_parent_res = failed_dir.parent.resolve()
        failed_res = failed_dir.resolve()
    except (sm.Refusal, OSError):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if (
        failed_parent_res != root_res
        or not _FAILED_DIR_NAME_RE.fullmatch(failed_dir.name)
        or failed_res in forbidden_targets
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if os.path.lexists(failed_dir) and (failed_dir.is_symlink() or not failed_dir.is_dir()):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    return failed_dir


def _cleanup_quarantine_dir(parent_dir, failed_dir):
    """Remove a recorded `.tls-failed-*` quarantine directory and fsync its parent."""
    if failed_dir is None or not os.path.lexists(failed_dir):
        return
    failed_path = Path(failed_dir)
    if failed_path.is_symlink() or not failed_path.is_dir():
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    shutil.rmtree(failed_path, ignore_errors=True)
    if os.path.lexists(failed_path):
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    _fsync_path(parent_dir)


def _validate_sha256_hex(val):
    return isinstance(val, str) and bool(_SHA256_HEX_RE.fullmatch(val))


def _validate_pending_record(root, record):
    """Strictly validate `.tls-activation.pending.json` before mutating anything."""
    if not isinstance(record, dict):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if record.get("kind") is not None or record.get("action") is not None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if record.get("version") != _PENDING_ACTIVATION_VERSION or isinstance(record.get("version"), bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    tx_id = record.get("tx_id")
    if not isinstance(tx_id, str) or not tx_id.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    phase = record.get("phase")
    if phase not in ("activating", "rolling_back"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    pre_exists = record.get("pre_exists")
    if not isinstance(pre_exists, bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    defer_finalize = record.get("defer_finalize")
    if not isinstance(defer_finalize, bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    tls_raw = record.get("tls_dir")
    dest_raw = record.get("dest_path")
    durable_raw = record.get("durable_dest_path")
    release_id = record.get("release_id")
    release_raw = record.get("release_dir")
    gw_release_raw = record.get("gateway_release_dir")
    expected_sha = record.get("new_overlay_sha256")
    expected_tls = record.get("expected_tls_digests")
    expected_gateway = record.get("expected_gateway_digests")
    expected_push_token_sha256 = record.get("expected_push_token_sha256")
    previous_raw = record.get("previous_dir")
    prior_tls_digests = record.get("prior_tls_digests")
    prior_dest_exists = record.get("prior_dest_exists")

    if (
        not isinstance(tls_raw, str) or not tls_raw
        or not isinstance(dest_raw, str) or not dest_raw
        or not isinstance(release_id, str) or not release_id or "/" in release_id or release_id in (".", "..")
        or not isinstance(release_raw, str) or not release_raw
        or not isinstance(gw_release_raw, str) or not gw_release_raw
        or not _validate_sha256_hex(expected_sha)
        or not isinstance(expected_tls, dict)
        or not isinstance(expected_gateway, dict)
        or not isinstance(prior_dest_exists, bool)
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    for req_name in ("server.crt", "key.pem"):
        if not _validate_sha256_hex(expected_tls.get(req_name)):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    for k, v in expected_tls.items():
        if k not in ("server.crt", "key.pem", "ca.crt") or not _validate_sha256_hex(v):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    if not _validate_sha256_hex(expected_gateway.get("default.conf")):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    for k, v in expected_gateway.items():
        if k not in ("default.conf", "nginx.conf", "config.gateway.toml") or not _validate_sha256_hex(v):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if "config.gateway.toml" in expected_gateway:
        if not _validate_sha256_hex(expected_push_token_sha256):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    elif expected_push_token_sha256 is not None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    try:
        root_res = root.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    tls_dir, tls_res = _validate_journal_tls_dir(root, root_res, tls_raw)

    dest_in = Path(dest_raw)
    if not dest_in.is_absolute():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    dest_p = _resolve_gateway_member_path(
        dest_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID", allow_home_symlink=True
    )

    if defer_finalize and durable_raw is None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if durable_raw is not None:
        if not isinstance(durable_raw, str) or not durable_raw.strip():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        durable_in = Path(durable_raw)
        if not durable_in.is_absolute():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        durable_p = _resolve_gateway_member_path(
            durable_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID", allow_home_symlink=True
        )
        if _paths_alias(durable_p, dest_p):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    else:
        durable_p = None

    releases_root = root / "tls-releases"
    if releases_root.is_symlink() or (os.path.lexists(releases_root) and not releases_root.is_dir()):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    release_dir = Path(release_raw)
    gw_release_dir = Path(gw_release_raw)
    try:
        releases_res = releases_root.resolve()
        ca_res = (root / "ca").resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if releases_res.parent != root_res or not _is_within_dir(releases_root, root):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    forbidden_staging_targets = {root_res, tls_res, releases_res, ca_res}
    if (
        release_dir.is_symlink()
        or ".." in release_dir.parts
        or not _is_within_dir(release_dir, releases_root)
        or release_dir.parent.resolve() != releases_res
        or release_dir.name != release_id
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if (
        gw_release_dir.is_symlink()
        or ".." in gw_release_dir.parts
        or not _is_within_dir(gw_release_dir, root)
        or gw_release_dir.parent.resolve() != root_res
        or not gw_release_dir.name.startswith("gateway-")
        or gw_release_dir.resolve() in forbidden_staging_targets
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    if pre_exists:
        if (
            not isinstance(previous_raw, str)
            or not previous_raw
            or not isinstance(prior_tls_digests, dict)
            or "server.crt" not in prior_tls_digests
            or "key.pem" not in prior_tls_digests
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        for k, v in prior_tls_digests.items():
            if not isinstance(k, str) or k not in _ALLOWED_TLS_DIR_NAMES or not _validate_sha256_hex(v):
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        previous_dir = Path(previous_raw)
        if (
            previous_dir.is_symlink()
            or ".." in previous_dir.parts
            or not _is_within_dir(previous_dir, releases_root)
            or previous_dir.parent.resolve() != releases_res
            or not previous_dir.name.startswith("prev-")
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        prev_ok = previous_dir.is_dir() and _dir_digests(previous_dir) == prior_tls_digests
        live_prior_ok = tls_dir.is_dir() and not tls_dir.is_symlink() and _dir_digests(tls_dir) == prior_tls_digests
        if not (prev_ok or live_prior_ok):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    else:
        if previous_raw is not None or prior_tls_digests is not None:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        previous_dir = None

    prior_dest_bytes = None
    prior_dest_sha = record.get("prior_dest_sha256")
    prior_dest_mode = record.get("prior_dest_mode")
    if prior_dest_exists:
        b64 = record.get("prior_dest_b64")
        if (
            not isinstance(b64, str)
            or not _validate_sha256_hex(prior_dest_sha)
            or not isinstance(prior_dest_mode, int)
            or isinstance(prior_dest_mode, bool)
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        try:
            prior_dest_bytes = base64.b64decode(b64.encode("ascii"), validate=True)
        except Exception:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
        if hashlib.sha256(prior_dest_bytes).hexdigest() != prior_dest_sha:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    else:
        if record.get("prior_dest_b64") is not None or prior_dest_sha is not None:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    prior_durable_exists = record.get("prior_durable_exists")
    prior_durable_bytes = None
    prior_durable_sha = record.get("prior_durable_sha256")
    prior_durable_mode = record.get("prior_durable_mode")
    if durable_p is not None and defer_finalize:
        if not isinstance(prior_durable_exists, bool):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        if prior_durable_exists:
            d_b64 = record.get("prior_durable_b64")
            if (
                not isinstance(d_b64, str)
                or not _validate_sha256_hex(prior_durable_sha)
                or not isinstance(prior_durable_mode, int)
                or isinstance(prior_durable_mode, bool)
            ):
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
            try:
                prior_durable_bytes = base64.b64decode(d_b64.encode("ascii"), validate=True)
            except Exception:
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
            if hashlib.sha256(prior_durable_bytes).hexdigest() != prior_durable_sha:
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        else:
            if record.get("prior_durable_b64") is not None or prior_durable_sha is not None:
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    elif prior_durable_exists not in (None, False) or record.get("prior_durable_b64") is not None or prior_durable_sha is not None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    exp_dur_rel = record.get("expected_durable_release_id")
    exp_dur_gw_raw = record.get("expected_durable_gateway_dir")
    exp_dur_gw = None
    if durable_p is not None and defer_finalize:
        if exp_dur_rel != release_id or not isinstance(exp_dur_gw_raw, str) or not exp_dur_gw_raw.strip():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        exp_dur_gw_in = Path(exp_dur_gw_raw)
        if not exp_dur_gw_in.is_absolute() or exp_dur_gw_in.is_symlink() or ".." in exp_dur_gw_in.parts:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        exp_dur_gw = _resolve_gateway_member_path(
            exp_dur_gw_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
        )
        try:
            if exp_dur_gw.is_symlink() or exp_dur_gw.resolve() != gw_release_dir.resolve():
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        except OSError:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    elif exp_dur_rel is not None or exp_dur_gw_raw is not None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    incoming_raw = record.get("incoming_dir")
    if not isinstance(incoming_raw, str) or not incoming_raw.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    incoming_dir = _resolve_gateway_member_path(
        incoming_raw, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
    )
    if incoming_dir.is_symlink() or ".." in incoming_dir.parts:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    try:
        incoming_parent_res = incoming_dir.parent.resolve()
        incoming_res = incoming_dir.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if (
        incoming_parent_res != root_res
        or not _STAGING_DIR_NAME_RE.fullmatch(incoming_dir.name)
        or incoming_res in forbidden_staging_targets
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    overlay_tmp_raw = record.get("overlay_tmp")
    if not isinstance(overlay_tmp_raw, str) or not overlay_tmp_raw.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    overlay_tmp_in = Path(overlay_tmp_raw)
    if not overlay_tmp_in.is_absolute() or overlay_tmp_in.is_symlink() or ".." in overlay_tmp_in.parts:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    overlay_tmp = _resolve_gateway_member_path(
        overlay_tmp_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID", allow_home_symlink=True
    )
    try:
        overlay_tmp_parent_res = overlay_tmp.parent.resolve()
        dest_parent_res = dest_p.parent.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    overlay_tmp_re = re.compile(rf"^\.{re.escape(dest_p.name)}\.[A-Za-z0-9_-]+\.tmp$")
    if (
        overlay_tmp_parent_res != dest_parent_res
        or not overlay_tmp_re.fullmatch(overlay_tmp.name)
        or _paths_alias(overlay_tmp, dest_p)
        or (durable_p is not None and (_paths_alias(overlay_tmp, durable_p) or _paths_alias(durable_p, dest_p)))
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    failed_dir = _validate_journal_failed_dir(
        root, root_res, record.get("failed_dir"), forbidden_staging_targets, allow_none=False
    )

    install_lock_raw = record.get("install_lock")
    if install_lock_raw is not None:
        if not isinstance(install_lock_raw, str) or not install_lock_raw.strip():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        install_lock_in = Path(install_lock_raw)
        if not install_lock_in.is_absolute():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        install_lock_p = _resolve_gateway_member_path(
            install_lock_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
        )
    else:
        install_lock_p = None

    return {
        "tx_id": tx_id,
        "phase": phase,
        "pre_exists": pre_exists,
        "defer_finalize": defer_finalize,
        "tls_dir": tls_dir,
        "dest_p": dest_p,
        "durable_p": durable_p,
        "release_id": release_id,
        "release_dir": release_dir,
        "gw_release_dir": gw_release_dir,
        "expected_sha": expected_sha,
        "expected_tls": expected_tls,
        "expected_gateway_digests": expected_gateway,
        "expected_push_token_sha256": expected_push_token_sha256,
        "previous_dir": previous_dir,
        "prior_tls_digests": prior_tls_digests,
        "prior_dest_exists": prior_dest_exists,
        "prior_dest_bytes": prior_dest_bytes,
        "prior_dest_sha": prior_dest_sha,
        "prior_dest_mode": prior_dest_mode,
        "prior_durable_exists": bool(prior_durable_exists),
        "prior_durable_bytes": prior_durable_bytes,
        "prior_durable_sha": prior_durable_sha,
        "prior_durable_mode": prior_durable_mode,
        "expected_durable_release_id": exp_dur_rel,
        "expected_durable_gateway_dir": exp_dur_gw,
        "incoming_dir": incoming_dir,
        "failed_dir": failed_dir,
        "overlay_tmp": overlay_tmp,
        "install_lock": install_lock_p,
    }


def _overlay_references_release(root, overlay_path, release_id):
    if overlay_path is None or not overlay_path.is_file() or overlay_path.is_symlink():
        return False
    expected_dir = str((Path(root) / "tls-releases" / release_id).resolve())
    return expected_dir in _overlay_release_dirs(root, overlay_path)


def _extract_volume_target_norm(volume):
    """Extract and POSIX-normalize a Compose volume mount's container target."""
    if isinstance(volume, dict):
        raw_target = volume.get("target")
        if not isinstance(raw_target, str):
            return None, True
    elif isinstance(volume, str):
        if ":" in volume:
            parts = volume.split(":")
            if len(parts) < 2:
                return None, True
            raw_target = parts[1]
        else:
            raw_target = volume
    else:
        return None, True

    cleaned = raw_target.strip()
    if not cleaned or "$" in cleaned:
        return None, True
    if cleaned.startswith("/"):
        cleaned = "/" + cleaned.lstrip("/")
    return posixpath.normpath(cleaned), False


def _is_target_within_prefix(norm_target, prefix):
    """Return True if `norm_target` equals `prefix` or lies inside `prefix`."""
    base = prefix.rstrip("/") or "/"
    return norm_target == base or norm_target.startswith(base + "/")


def _resolve_overlay_bind_source(source, overlay_dir):
    """Resolve a host bind `source` string relative to `overlay_dir`, or return None if invalid."""
    if not isinstance(source, str) or not source.strip() or "$" in source:
        return None
    try:
        expanded = schema._expand_user_path(source)
    except schema.ConfigError:
        return None
    if expanded.startswith("~"):
        return None
    src_path = Path(expanded)
    if not src_path.is_absolute():
        if overlay_dir is None:
            return None
        src_path = Path(overlay_dir) / src_path
    return src_path


def _match_required_ro_binds(volumes, expected_targets, parent_dir, *, exclusive_prefix=None, overlay_dir=None):
    matched = {}
    for volume in volumes:
        if exclusive_prefix is not None:
            norm_target, invalid = _extract_volume_target_norm(volume)
            if invalid:
                return False
            if _is_target_within_prefix(norm_target, exclusive_prefix):
                if norm_target not in expected_targets or not isinstance(volume, dict):
                    return False
                target = norm_target
            else:
                continue
        else:
            if not isinstance(volume, dict):
                continue
            target = volume.get("target")
            if target not in expected_targets:
                continue
        if volume.get("type") != "bind" or volume.get("read_only") is not True or target in matched:
            return False
        src_path = _resolve_overlay_bind_source(volume.get("source"), overlay_dir)
        if src_path is None:
            return False
        try:
            if src_path.is_symlink() or not _is_within_dir(src_path, parent_dir):
                return False
            resolved_src = src_path.resolve()
        except OSError:
            return False
        if (
            str(resolved_src) != str(expected_targets[target])
            or not resolved_src.is_file()
            or resolved_src.is_symlink()
        ):
            return False
        matched[target] = str(resolved_src)
    return set(matched) == set(expected_targets)


def _parse_overlay_bind_entry(volume, overlay_dir):
    """Return `(is_host_bind, source_path_or_none, is_read_only, invalid)` for one Compose volume entry."""
    if isinstance(volume, dict):
        vtype = volume.get("type")
        source = volume.get("source")
        if vtype == "bind":
            if not isinstance(source, str) or not source.strip():
                return True, None, False, True
            is_host_bind = True
        elif vtype is None and isinstance(source, str) and source.strip():
            is_host_bind = (
                source in (".", "..")
                or source.startswith(("/", "./", "../", "~"))
                or "/" in source
            )
        elif isinstance(source, str) and source.startswith(("/", "./", "../", "~")):
            is_host_bind = True
        else:
            return False, None, False, False
        if isinstance(source, str) and "$" in source:
            return True, None, False, True
        is_ro = volume.get("read_only") is True
    elif isinstance(volume, str):
        if ":" not in volume:
            return False, None, False, False
        parts = volume.split(":")
        if len(parts) < 2:
            return True, None, False, True
        source = parts[0].strip()
        target = parts[1].strip()
        if not source or not target:
            return True, None, False, True
        if "$" in source:
            return True, None, False, True
        is_host_bind = (
            source in (".", "..")
            or source.startswith(("/", "./", "../", "~"))
            or "/" in source
        )
        if not is_host_bind:
            return False, None, False, False
        if len(parts) == 2:
            is_ro = False
        elif len(parts) == 3:
            opts = {tok.strip().lower() for tok in parts[2].split(",") if tok.strip()}
            is_ro = ("ro" in opts) and ("rw" not in opts)
        else:
            is_ro = False
    else:
        return True, None, False, True

    src_path = _resolve_overlay_bind_source(source, overlay_dir)
    if src_path is None:
        return True, None, False, True
    return True, src_path, is_ro, False


def _source_references_protected_tls(root_path, src_path, *, release_id=None):
    """Return True if `src_path` overlaps protected TLS material or any containing/parent directory."""
    try:
        root_key = _canonical_path_key(root_path)
        tls_key = _canonical_path_key(root_path / "tls")
        releases_key = _canonical_path_key(root_path / "tls-releases")
        ca_key = _canonical_path_key(root_path / "ca")
        release_key = _canonical_path_key(root_path / "tls-releases" / release_id) if release_id else None
        src_key = _canonical_path_key(src_path)
    except OSError:
        return True

    if (
        _is_within_or_equal_key(src_key, tls_key)
        or _is_within_or_equal_key(src_key, releases_key)
        or _is_within_or_equal_key(src_key, ca_key)
        or (release_key is not None and _is_within_or_equal_key(src_key, release_key))
        or _is_within_or_equal_key(root_key, src_key)
    ):
        return True

    if _is_within_or_equal_key(src_key, root_key):
        rel = src_key[len(root_key):].lstrip("/")
        first_seg = rel.split("/", 1)[0] if rel else ""
        base_name = rel.rsplit("/", 1)[-1] if rel else ""
        if base_name in ("server.crt", "key.pem", "ca.crt") or first_seg.startswith(
            (".tls-stage-", ".tls-next-", ".tls-restore-", ".tls-failed-", "gateway-", "dl29-validated-")
        ):
            return True

    same_targets = [root_path, root_path / "tls", root_path / "tls-releases", root_path / "ca"]
    for sub in ("server.crt", "key.pem", "ca.crt"):
        same_targets.append(root_path / "tls" / sub)
        if release_id:
            same_targets.append(root_path / "tls-releases" / release_id / sub)
    if os.path.lexists(src_path):
        for target in same_targets:
            try:
                if os.path.lexists(target) and os.path.samefile(src_path, target):
                    return True
            except OSError:
                continue
    return False


def _overlay_tls_mounts_all_readonly(root, overlay_path, document, *, release_id=None):
    """Ensure every binding across all services referencing protected TLS material is read-only."""
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        return False
    root_path = Path(root)
    try:
        overlay_dir = Path(schema._safe_abspath(str(overlay_path))).parent
    except schema.ConfigError:
        return False
    for service in services.values():
        if not isinstance(service, dict):
            continue
        svc_volumes = service.get("volumes")
        if svc_volumes is None:
            continue
        if not isinstance(svc_volumes, list):
            return False
        for volume in svc_volumes:
            is_bind, src_path, is_ro, invalid = _parse_overlay_bind_entry(volume, overlay_dir)
            if invalid:
                return False
            if not is_bind or src_path is None:
                continue
            if _source_references_protected_tls(root_path, src_path, release_id=release_id):
                if not is_ro or src_path.is_symlink():
                    return False
                try:
                    _resolve_gateway_member_path(
                        src_path, gateway_root=root_path, invalid_code="TLS_FILE_UNREADABLE", allow_home_symlink=True
                    )
                except sm.Refusal:
                    return False
            if isinstance(volume, dict) and volume.get("type") == "bind":
                bind_opts = volume.get("bind")
                if isinstance(bind_opts, dict) and bind_opts.get("create_host_path") is False:
                    try:
                        src_p = _resolve_gateway_member_path(
                            src_path, gateway_root=root_path, invalid_code="TLS_FILE_UNREADABLE", allow_home_symlink=True
                        )
                    except sm.Refusal:
                        return False
                    if src_p.is_symlink() or not (src_p.is_file() or src_p.is_dir()):
                        return False
    return True


def _match_required_krd53_private_mounts(
    document,
    m2_vols,
    *,
    gw_path,
    gw_dir_res,
    root_path,
    expected_push_token_sha256=None,
):
    """Verify KRD-53 external private volume mounts + `x-mega2-private` paths for gateway activation/recovery."""
    private_inputs = document.get("x-mega2-private")
    top_volumes = document.get("volumes")
    if not isinstance(private_inputs, dict) or not isinstance(top_volumes, dict):
        return False
    cfg_raw = private_inputs.get("config.gateway.toml")
    if not isinstance(cfg_raw, str) or not cfg_raw.strip():
        return False
    try:
        cfg_resolved = _resolve_gateway_member_path(
            Path(cfg_raw), gateway_root=gw_path, invalid_code="TLS_FILE_UNREADABLE", allow_home_symlink=True
        )
    except sm.Refusal:
        return False
    expected_cfg = (gw_dir_res / "config.gateway.toml").resolve()
    cfg_resolved_real = cfg_resolved.resolve()
    if str(cfg_resolved_real) != str(expected_cfg) or not cfg_resolved_real.is_file() or cfg_resolved.is_symlink():
        return False
    if expected_push_token_sha256 is not None:
        pt_raw = private_inputs.get("mega2-push-token")
        if not isinstance(pt_raw, str) or not pt_raw.strip():
            return False
        try:
            pt_resolved = _resolve_gateway_member_path(
                Path(pt_raw), gateway_root=root_path, invalid_code="TLS_FILE_UNREADABLE", allow_home_symlink=True
            )
        except sm.Refusal:
            return False
        expected_pt = root_path.resolve() / "push-token"
        pt_resolved_real = pt_resolved.resolve()
        if str(pt_resolved_real) != str(expected_pt) or not pt_resolved_real.is_file() or pt_resolved.is_symlink():
            return False

    for vol_key in ("mega2-config", "mega2-secrets"):
        vspec = top_volumes.get(vol_key)
        if not isinstance(vspec, dict) or vspec.get("external") is not True:
            return False
        if not re.fullmatch(rf"{vol_key}-[0-9a-f]{{32}}", str(vspec.get("name") or "")):
            return False

    expected_targets = {
        app.CONFIG_DIR: "mega2-config",
        app.SECRET_DIR: "mega2-secrets",
    }
    matched = set()
    for volume in m2_vols:
        if not isinstance(volume, dict):
            if isinstance(volume, str) and ":" in volume:
                tgt = posixpath.normpath(volume.split(":", 2)[1].strip())
                if tgt in expected_targets or tgt.startswith(app.CONFIG_DIR + "/") or tgt.startswith(app.SECRET_DIR + "/"):
                    return False
            continue
        tgt = posixpath.normpath(str(volume.get("target") or ""))
        is_private_target = tgt in expected_targets or tgt.startswith(app.CONFIG_DIR + "/") or tgt.startswith(app.SECRET_DIR + "/")
        if not is_private_target:
            continue
        exp_src = expected_targets.get(tgt)
        if exp_src is None or tgt in matched:
            return False
        if volume.get("type") != "volume" or volume.get("source") != exp_src or volume.get("read_only") is not True:
            return False
        vol_opts = volume.get("volume")
        if not isinstance(vol_opts, dict) or vol_opts.get("nocopy") is not True:
            return False
        matched.add(tgt)
    return matched == set(expected_targets)


def _overlay_mounts_exact_release(
    root,
    overlay_path,
    release_id,
    *,
    gw_release_dir=None,
    expected_gateway_digests=None,
    expected_push_token_sha256=None,
):
    """Require Nginx/gateway bind mounts (TLS + gateway configs) to exist as regular files read-only."""
    if overlay_path is None or not overlay_path.is_file() or overlay_path.is_symlink():
        return False
    try:
        overlay_dir = Path(schema._safe_abspath(str(overlay_path))).parent
        document = json.loads(overlay_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, schema.ConfigError):
        return False
    if not _overlay_tls_mounts_all_readonly(root, overlay_path, document, release_id=release_id):
        return False
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        return False
    nginx = services.get("nginx")
    if not isinstance(nginx, dict):
        return False
    volumes = nginx.get("volumes")
    if not isinstance(volumes, list):
        return False
    releases_path = Path(root) / "tls-releases"
    if releases_path.is_symlink() or not releases_path.is_dir() or not _is_within_dir(releases_path, root):
        return False
    release_path = releases_path / release_id
    if release_path.is_symlink() or not release_path.is_dir() or not _is_within_dir(release_path, releases_path):
        return False
    release_dir = release_path.resolve()
    tls_expected = {
        "/etc/mega-tls/server.crt": (release_dir / "server.crt").resolve(),
        "/etc/mega-tls/key.pem": (release_dir / "key.pem").resolve(),
    }
    if not _match_required_ro_binds(
        volumes, tls_expected, release_path, exclusive_prefix="/etc/mega-tls", overlay_dir=overlay_dir
    ):
        return False

    if gw_release_dir is not None:
        gw_path = Path(gw_release_dir)
        if gw_path.is_symlink() or not gw_path.is_dir() or not _is_within_dir(gw_path, root):
            return False
        gw_dir_res = gw_path.resolve()
        nginx_gw_expected = {
            "/etc/nginx/conf.d/default.conf": (gw_dir_res / "default.conf").resolve(),
        }
        if expected_gateway_digests and "nginx.conf" in expected_gateway_digests:
            nginx_gw_expected["/etc/nginx/nginx.conf"] = (gw_dir_res / "nginx.conf").resolve()
        if not _match_required_ro_binds(volumes, nginx_gw_expected, gw_path, overlay_dir=overlay_dir):
            return False

        if expected_gateway_digests and "config.gateway.toml" in expected_gateway_digests:
            mega2 = services.get("mega2")
            m2_vols = mega2.get("volumes") if isinstance(mega2, dict) else None
            if not isinstance(m2_vols, list):
                return False
            if not _match_required_krd53_private_mounts(
                document,
                m2_vols,
                gw_path=gw_path,
                gw_dir_res=gw_dir_res,
                root_path=Path(root),
                expected_push_token_sha256=expected_push_token_sha256,
            ):
                if not _match_required_ro_binds(
                    m2_vols,
                    {"/etc/mega2/config.gateway.toml": (gw_dir_res / "config.gateway.toml").resolve()},
                    gw_path,
                    overlay_dir=overlay_dir,
                ):
                    return False
                if expected_push_token_sha256 is not None:
                    root_path = Path(root)
                    if not _match_required_ro_binds(
                        m2_vols,
                        {"/run/secrets/mega2-push-token": (root_path.resolve() / "push-token")},
                        root_path,
                        overlay_dir=overlay_dir,
                    ):
                        return False

    return True


def _gateway_files_verified(root, gw_release_dir, expected_gateway_digests, expected_push_token_sha256=None):
    gw_dir = Path(gw_release_dir)
    if _dir_digests(gw_dir) != expected_gateway_digests:
        return False
    if expected_push_token_sha256 is not None:
        push_token = Path(root) / "push-token"
        if push_token.is_symlink() or not push_token.is_file():
            return False
        try:
            data = _read_regular_file_checked(push_token)
        except sm.Refusal:
            return False
        if hashlib.sha256(data).hexdigest() != expected_push_token_sha256:
            return False
    return True


def _release_files_verified(directory, expected_digests, *, allow_marker=False, raise_on_oserror=False):
    directory = Path(directory)
    try:
        digests = _dir_digests(directory)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if digests is None:
        return False
    if allow_marker and _RELEASE_MARKER_NAME in digests:
        if not _is_managed_release_dir(directory, raise_on_oserror=raise_on_oserror):
            return False
        digests = {k: val for k, val in digests.items() if k != _RELEASE_MARKER_NAME}
    if digests != expected_digests:
        return False
    key_path = directory / "key.pem"
    try:
        kst = os.lstat(key_path)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if stat.S_ISLNK(kst.st_mode) or not stat.S_ISREG(kst.st_mode):
        return False
    return stat.S_IMODE(kst.st_mode) == 0o600


def _repair_and_verify_restored_tls_dir(tls_dir, expected_digests):
    """Repair restored directory/key permissions and verify 0600 on key.pem plus digests."""
    tls_dir = Path(tls_dir)
    try:
        _fchmod_real_dir(tls_dir, 0o700)
    except sm.Refusal:
        raise sm.Refusal("TLS_RECOVERY_FAILED") from None
    key_path = tls_dir / "key.pem"
    if key_path.is_symlink() or not key_path.is_file():
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    fd = None
    try:
        fd = os.open(key_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        os.fsync(fd)
    except sm.Refusal:
        raise
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_FAILED") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    _fsync_path(tls_dir)
    if (
        tls_dir.is_symlink()
        or not tls_dir.is_dir()
        or stat.S_IMODE(tls_dir.lstat().st_mode) != 0o700
        or not _release_files_verified(tls_dir, expected_digests)
    ):
        raise sm.Refusal("TLS_RECOVERY_FAILED")


def _restore_previous_dir_atomic(root, tls_dir, previous_dir, prior_tls_digests, failed_dir=None):
    """Restore `tls_dir` from `previous_dir` via staged/atomic swap, enforcing 0600 on key.pem."""
    releases_dir = Path(root) / "tls-releases"
    quarantine = Path(failed_dir) if failed_dir is not None else None
    if tls_dir.is_dir() and not tls_dir.is_symlink() and _dir_digests(tls_dir) == prior_tls_digests:
        _repair_and_verify_restored_tls_dir(tls_dir, prior_tls_digests)
        _fsync_path(root)
        if previous_dir is not None and previous_dir.exists() and not previous_dir.is_symlink():
            shutil.rmtree(previous_dir, ignore_errors=True)
        if releases_dir.is_dir() and not releases_dir.is_symlink():
            _fsync_path(releases_dir)
        _cleanup_quarantine_dir(root, quarantine)
        return
    if previous_dir is None or not previous_dir.is_dir() or previous_dir.is_symlink():
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    if _dir_digests(previous_dir) != prior_tls_digests:
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    _repair_and_verify_restored_tls_dir(previous_dir, prior_tls_digests)
    moved_to = None
    if tls_dir.exists() or tls_dir.is_symlink():
        if tls_dir.is_dir() and not tls_dir.is_symlink():
            if quarantine is not None:
                if os.path.lexists(quarantine):
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
                moved_to = quarantine
            else:
                moved_to = root / (".tls-failed-" + secrets.token_hex(8))
            os.replace(tls_dir, moved_to)
        else:
            tls_dir.unlink()
    try:
        os.replace(previous_dir, tls_dir)
    except BaseException:
        if moved_to is not None and moved_to.exists() and not tls_dir.exists():
            try:
                os.replace(moved_to, tls_dir)
            except OSError:
                pass
        raise
    _repair_and_verify_restored_tls_dir(tls_dir, prior_tls_digests)
    _fsync_path(root)
    if releases_dir.is_dir() and not releases_dir.is_symlink():
        _fsync_path(releases_dir)
    _cleanup_quarantine_dir(root, moved_to if moved_to is not None else quarantine)


def _normalized_tls_snapshot(snapshot):
    if snapshot is None:
        return None
    return {
        name: (data, 0o600 if name == "key.pem" else mode)
        for name, (data, mode) in snapshot.items()
    }


def _recover_restore_backup_record(root, pending_path, record):
    if not isinstance(record, dict) or record.get("kind") != "restore_backup":
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if record.get("version") != 1 or isinstance(record.get("version"), bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    action = record.get("action")
    if action not in ("TLS_PRESENT", "TLS_ABSENT"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if action == "TLS_ABSENT":
        required_keys = {"version", "kind", "action", "tls_dir", "failed_dir"}
        if set(record.keys()) != required_keys:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    else:
        required_keys = {"version", "kind", "action", "tls_dir", "expected_tls_digests", "backup_files"}
        allowed_keys = required_keys | {"staged_dir", "failed_dir"}
        if not required_keys.issubset(record.keys()) or not set(record.keys()).issubset(allowed_keys):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    tls_raw = record.get("tls_dir")
    try:
        root_res = root.resolve()
        tls_dir, tls_res = _validate_journal_tls_dir(root, root_res, tls_raw)
        forbidden_rb_targets = {
            root_res,
            tls_res,
            (root / "tls-releases").resolve(),
            (root / "ca").resolve(),
        }
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    staged_raw = record.get("staged_dir") if action == "TLS_PRESENT" else None
    staged_dir = None
    if staged_raw is not None:
        if not isinstance(staged_raw, str) or not staged_raw.strip():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        staged_dir = Path(staged_raw)
        if staged_dir.is_symlink() or ".." in staged_dir.parts:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        try:
            staged_dir = _resolve_gateway_member_path(
                staged_dir, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
            )
            staged_parent_res = staged_dir.parent.resolve()
            staged_res = staged_dir.resolve()
        except (sm.Refusal, OSError):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
        if (
            staged_parent_res != root_res
            or not staged_dir.name.startswith(".tls-restore-")
            or staged_res in forbidden_rb_targets
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    failed_dir = _validate_journal_failed_dir(
        root, root_res, record.get("failed_dir"), forbidden_rb_targets, allow_none=True
    )

    if action == "TLS_ABSENT":
        tls_exists = os.path.lexists(tls_dir)
        tls_is_real_dir = tls_dir.is_dir() and not tls_dir.is_symlink()
        if tls_is_real_dir:
            if failed_dir is None or os.path.lexists(failed_dir):
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
            os.replace(tls_dir, failed_dir)
            _fsync_path(root)
        elif tls_exists:
            if failed_dir is not None:
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
            tls_dir.unlink()
            _fsync_path(root)
        if os.path.lexists(tls_dir):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        _cleanup_quarantine_dir(root, failed_dir)
        pending_path.unlink()
        _fsync_path(root)
        _sweep_stale_staging_dirs_unlocked(root)
        return {"recovered": True, "action": "restored_absent"}

    backup_files_raw = record.get("backup_files")
    expected_digests = record.get("expected_tls_digests")
    if (
        not isinstance(backup_files_raw, dict)
        or not isinstance(expected_digests, dict)
        or "server.crt" not in expected_digests
        or "key.pem" not in expected_digests
        or set(backup_files_raw) != set(expected_digests)
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    snapshot = {}
    for name, entry in backup_files_raw.items():
        if (
            not isinstance(name, str)
            or "/" in name
            or name in (".", "..")
            or not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], int)
            or isinstance(entry[1], bool)
            or entry[1] < 0
            or entry[1] > 0o777
            or not _validate_sha256_hex(expected_digests.get(name))
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        try:
            data = base64.b64decode(entry[0].encode("ascii"), validate=True)
        except Exception:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
        if hashlib.sha256(data).hexdigest() != expected_digests[name]:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        snapshot[name] = (data, 0o600 if name == "key.pem" else entry[1])

    live_matches = (
        _tls_snapshot(tls_dir) == snapshot
        and tls_dir.is_dir()
        and not tls_dir.is_symlink()
        and stat.S_IMODE(tls_dir.lstat().st_mode) == 0o700
    )
    if not live_matches:
        if (
            staged_dir is not None
            and staged_dir.is_dir()
            and not staged_dir.is_symlink()
            and _tls_snapshot(staged_dir, allow_staging_marker=True) == snapshot
        ):
            _unlink_staging_marker(staged_dir)
            _fsync_path(staged_dir)
            trash = None
            if tls_dir.exists() or tls_dir.is_symlink():
                if tls_dir.is_dir() and not tls_dir.is_symlink():
                    if failed_dir is not None and not os.path.lexists(failed_dir):
                        trash = failed_dir
                    else:
                        trash = root / (".tls-failed-" + secrets.token_hex(8))
                    os.replace(tls_dir, trash)
                else:
                    tls_dir.unlink()
            os.replace(staged_dir, tls_dir)
            os.chmod(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root)
            _cleanup_quarantine_dir(root, trash)
        else:
            _restore_tls_snapshot(tls_dir, snapshot, failed_dir=failed_dir)
    key_dst = tls_dir / "key.pem"
    if (
        _tls_snapshot(tls_dir) != snapshot
        or not tls_dir.is_dir()
        or tls_dir.is_symlink()
        or stat.S_IMODE(tls_dir.lstat().st_mode) != 0o700
        or key_dst.is_symlink()
        or not key_dst.is_file()
        or stat.S_IMODE(key_dst.lstat().st_mode) != 0o600
    ):
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    if staged_dir is not None and staged_dir.exists() and not staged_dir.is_symlink():
        shutil.rmtree(staged_dir, ignore_errors=True)
    _cleanup_quarantine_dir(root, failed_dir)
    pending_path.unlink()
    _fsync_path(root)
    _sweep_stale_staging_dirs_unlocked(root)
    return {"recovered": True, "action": "restored_backup"}


def restore_tls_backup(gateway_dir, action, backup_dir=None, *, install_lock=None, in_install_lock=False, install_lock_fd=None):
    """Restore wizard backup TLS directory under lock without deleting good live TLS first."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if action not in ("TLS_PRESENT", "TLS_ABSENT"):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if action == "TLS_PRESENT":
        backup_dir = _require_nonempty_path(backup_dir, code="TLS_RECOVERY_FAILED")
    with _tls_operation_locks(
        root, install_lock=install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
    ):
        _recover_pending_tls_activation_unlocked(root)
        tls_dir = root / "tls"
        pending_path = root / _PENDING_ACTIVATION_NAME
        if action == "TLS_ABSENT":
            if not tls_dir.exists() and not tls_dir.is_symlink():
                return {"status": "skipped"}
            failed = root / (".tls-failed-" + secrets.token_hex(8)) if (tls_dir.is_dir() and not tls_dir.is_symlink()) else None
            record = {
                "version": 1,
                "kind": "restore_backup",
                "action": "TLS_ABSENT",
                "tls_dir": str(tls_dir),
                "failed_dir": str(failed) if failed is not None else None,
            }
            _write_json_atomic(pending_path, record)
            if failed is not None:
                os.replace(tls_dir, failed)
                _fsync_path(root)
                _cleanup_quarantine_dir(root, failed)
            else:
                tls_dir.unlink()
                _fsync_path(root)
            if tls_dir.exists() or tls_dir.is_symlink():
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            pending_path.unlink()
            _fsync_path(root)
            return {"status": "removed"}

        if not backup_dir:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        bak_snapshot = _normalized_tls_snapshot(_tls_snapshot(backup_dir))
        if bak_snapshot is None:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        live_snapshot = _tls_snapshot(tls_dir)
        live_mode = stat.S_IMODE(tls_dir.lstat().st_mode) if (live_snapshot is not None and tls_dir.is_dir() and not tls_dir.is_symlink()) else None
        if live_snapshot == bak_snapshot and live_mode == 0o700:
            _fsync_path(tls_dir)
            _fsync_path(root)
            return {"status": "skipped"}

        staged, stage_lock_fd = _stage_tls_snapshot_dir(root, bak_snapshot)
        failed = root / (".tls-failed-" + secrets.token_hex(8)) if (tls_dir.is_dir() and not tls_dir.is_symlink()) else None
        try:
            if _tls_snapshot(staged, allow_staging_marker=True) != bak_snapshot:
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            record = {
                "version": 1,
                "kind": "restore_backup",
                "action": "TLS_PRESENT",
                "tls_dir": str(tls_dir),
                "staged_dir": str(staged),
                "failed_dir": str(failed) if failed is not None else None,
                "expected_tls_digests": {
                    name: hashlib.sha256(data).hexdigest()
                    for name, (data, _m) in bak_snapshot.items()
                },
                "backup_files": {
                    name: [base64.b64encode(data).decode("ascii"), mode]
                    for name, (data, mode) in bak_snapshot.items()
                },
            }
            _write_json_atomic(pending_path, record)
            _unlink_staging_marker(staged)
            _fsync_path(staged)
            if tls_dir.exists() or tls_dir.is_symlink():
                if failed is not None:
                    os.replace(tls_dir, failed)
                else:
                    tls_dir.unlink()
            os.replace(staged, tls_dir)
            os.chmod(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root)
            key_dst = tls_dir / "key.pem"
            if (
                _tls_snapshot(tls_dir) != bak_snapshot
                or stat.S_IMODE(tls_dir.lstat().st_mode) != 0o700
                or key_dst.is_symlink()
                or not key_dst.is_file()
                or stat.S_IMODE(key_dst.lstat().st_mode) != 0o600
            ):
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            _cleanup_quarantine_dir(root, failed)
            pending_path.unlink()
            _fsync_path(root)
            return {"status": "restored"}
        except BaseException:
            if staged.exists() and not pending_path.exists():
                shutil.rmtree(staged, ignore_errors=True)
            raise
        finally:
            if stage_lock_fd is not None:
                try:
                    os.close(stage_lock_fd)
                except OSError:
                    pass


def _write_staging_marker(stage_dir, *, digests=None):
    marker = Path(stage_dir) / _STAGING_MARKER_NAME
    doc = {
        "version": 1,
        "managed": "tls-gateway",
        "kind": "disposable-staging",
    }
    if digests is not None:
        doc["digests"] = digests
    payload = (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    _fsync_path(marker)


def _unlink_staging_marker(stage_dir):
    marker = Path(stage_dir) / _STAGING_MARKER_NAME
    if marker.exists() or marker.is_symlink():
        marker.unlink()


def _read_staging_marker_doc(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        return None
    marker = path / _STAGING_MARKER_NAME
    if marker.is_symlink() or not marker.is_file():
        return None
    fd = None
    try:
        fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = None
            doc = json.loads(handle.read())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return doc if isinstance(doc, dict) else None


def _read_staging_marker_digests(path):
    doc = _read_staging_marker_doc(path)
    if not isinstance(doc, dict):
        return None
    digests = doc.get("digests")
    return digests if isinstance(digests, dict) else None


def _is_disposable_staging_dir(path):
    doc = _read_staging_marker_doc(path)
    if not isinstance(doc, dict):
        return False
    return (
        not isinstance(doc.get("version"), bool)
        and doc.get("version") == 1
        and doc.get("managed") == "tls-gateway"
        and doc.get("kind") == "disposable-staging"
    )


def _sweep_disposable_candidate_under_lock(candidate, *, skip_referenced=None):
    if not _is_disposable_staging_dir(candidate):
        return
    if skip_referenced is not None and _path_is_referenced(candidate, skip_referenced):
        return
    fd = None
    try:
        fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not _is_disposable_staging_dir(candidate):
            return
        if skip_referenced is not None and _path_is_referenced(candidate, skip_referenced):
            return
        shutil.rmtree(candidate, ignore_errors=True)
    except OSError:
        return
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _sweep_stale_staging_dirs_unlocked(gateway_dir):
    """Remove orphaned staging/next directories under `gateway_dir` once no pending journal remains."""
    root = Path(gateway_dir)
    if not root.is_dir() or root.is_symlink():
        return
    pending_path = root / _PENDING_ACTIVATION_NAME
    if pending_path.exists() or pending_path.is_symlink():
        return
    auto_pending_path = root / _PENDING_AUTO_CA_NAME
    if auto_pending_path.exists() or auto_pending_path.is_symlink():
        return
    try:
        protected = {
            root.resolve(),
            (root / "tls").resolve(),
            (root / "tls-releases").resolve(),
            (root / "ca").resolve(),
        }
    except OSError:
        return
    for child in list(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if not child.name.startswith(("dl29-validated-", ".tls-stage-", ".tls-next-", ".tls-restore-")):
            continue
        try:
            if child.resolve() in protected:
                continue
        except OSError:
            continue
        _sweep_disposable_candidate_under_lock(child)

    releases_dir = root / "tls-releases"
    if releases_dir.is_dir() and not releases_dir.is_symlink():
        rel_candidates = []
        for rel_child in list(releases_dir.iterdir()):
            # pathlib is_symlink/is_dir swallow lstat errors. A transient EIO on a
            # live release must fail closed before prune treats the tree as idle.
            try:
                rel_st = os.lstat(rel_child)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise sm.Refusal(
                    "TLS_FILE_UNREADABLE",
                    "Cannot inspect TLS release %s: %s" % (rel_child.name, exc),
                ) from exc
            if (
                stat.S_ISLNK(rel_st.st_mode)
                or not stat.S_ISDIR(rel_st.st_mode)
                or rel_child.name.startswith("prev-")
                or not _is_disposable_staging_dir(rel_child)
            ):
                continue
            rel_candidates.append(rel_child)
        if rel_candidates:
            try:
                protected.update(_active_reserved_release_dirs(root, reap_stale=False))
                referenced = _overlay_source_paths(root / "deploy-local.compose.yml", strict=True)
            except sm.Refusal as exc:
                if exc.code in ("TLS_FILE_UNREADABLE", "TLS_RECOVERY_FAILED"):
                    return
                raise
            except OSError:
                return
            removed_rel = False
            for rel_child in rel_candidates:
                try:
                    if rel_child.resolve() in protected:
                        continue
                except OSError:
                    continue
                _sweep_disposable_candidate_under_lock(rel_child, skip_referenced=referenced)
                if not os.path.lexists(rel_child):
                    removed_rel = True
            if removed_rel:
                try:
                    _fsync_path(releases_dir)
                    _fsync_path(root)
                except OSError:
                    pass


def _is_verified_auto_ca_displaced_dir(directory, expected_digests, *, allow_staging_marker=False):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        return False
    digests = _dir_digests(directory)
    if digests is None:
        return False
    if digests == expected_digests:
        return True
    if allow_staging_marker and _STAGING_MARKER_NAME in digests:
        if not _is_disposable_staging_dir(directory):
            return False
        stripped = {k: val for k, val in digests.items() if k != _STAGING_MARKER_NAME}
        return stripped == expected_digests
    return False


def _verify_and_remove_displaced_auto_ca_dir(
    displaced_dir, expected_digests, *, allow_staging_marker=False, ignore_remove_error=False
):
    displaced_dir = Path(displaced_dir)
    if not os.path.lexists(displaced_dir):
        return
    try:
        verified = _is_verified_auto_ca_displaced_dir(
            displaced_dir, expected_digests, allow_staging_marker=allow_staging_marker
        )
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect displaced auto-CA directory %s: %s" % (displaced_dir, exc),
        ) from exc
    if not verified:
        raise sm.Refusal(
            "TLS_RECOVERY_FAILED",
            "displaced auto-CA directory failed digest/ownership verification: %s" % displaced_dir,
        )
    try:
        shutil.rmtree(displaced_dir)
    except OSError as exc:
        if not ignore_remove_error:
            raise sm.Refusal("TLS_RECOVERY_FAILED", str(exc)) from exc


def _verify_and_remove_uncommitted_auto_ca_release_dir(release_dir, expected_new_digests, keep_strs):
    release_dir = Path(release_dir)
    if str(release_dir.resolve()) in keep_strs:
        return
    if not os.path.lexists(release_dir):
        return
    try:
        verified = (
            not release_dir.is_symlink()
            and _is_managed_auto_ca_release_dir(release_dir, raise_on_oserror=True)
            and _release_files_verified(
                release_dir, expected_new_digests, allow_marker=True, raise_on_oserror=True
            )
        )
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect uncommitted auto-CA release directory %s: %s" % (release_dir, exc),
        ) from exc
    if not verified:
        raise sm.Refusal(
            "TLS_RECOVERY_FAILED",
            "uncommitted auto-CA release directory failed ownership/digest verification: %s" % release_dir,
        )
    try:
        shutil.rmtree(release_dir)
    except OSError as exc:
        raise sm.Refusal("TLS_RECOVERY_FAILED", str(exc)) from exc


def _parse_pending_auto_ca_journal(root, pending_path):
    """Read and validate `.tls-auto-ca.pending.json` strictly without mutating disk."""
    if pending_path.is_symlink() or not pending_path.is_file():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    try:
        record = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if (
        not isinstance(record, dict)
        or record.get("kind") != "auto-ca-publish"
        or isinstance(record.get("version"), bool)
        or record.get("version") != 1
        or record.get("managed") is not True
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    root_res = Path(root).resolve()
    expected_root_dir = str(root_res)
    expected_tls_dir = str(root_res / TLS_DIR_NAME)
    if (
        not isinstance(record.get("root_dir"), str)
        or record.get("root_dir") != expected_root_dir
        or not isinstance(record.get("tls_dir"), str)
        or record.get("tls_dir") != expected_tls_dir
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    phase = record.get("phase")
    if phase not in ("rolling_back", "committed"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    pre_exists = record.get("pre_exists")
    displaced_raw = record.get("displaced_dir")
    release_raw = record.get("release_dir")
    expected_new_digests = record.get("expected_new_digests")
    prior_digests = record.get("prior_digests")
    if (
        not isinstance(pre_exists, bool)
        or not isinstance(displaced_raw, str) or not displaced_raw
        or not isinstance(release_raw, str) or not release_raw
        or not isinstance(expected_new_digests, dict)
        or (pre_exists and not isinstance(prior_digests, dict))
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if set(expected_new_digests.keys()) != {LEAF_CERT_NAME, LEAF_KEY_NAME}:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    for k, v in expected_new_digests.items():
        if not isinstance(k, str) or not _validate_sha256_hex(v):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if pre_exists:
        if (
            not {LEAF_CERT_NAME, LEAF_KEY_NAME}.issubset(prior_digests.keys())
            or not set(prior_digests.keys()).issubset(_ALLOWED_TLS_DIR_NAMES)
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        for k, v in prior_digests.items():
            if not isinstance(k, str) or not _validate_sha256_hex(v):
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    elif prior_digests is not None:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    releases_raw = Path(root) / "tls-releases"
    if releases_raw.is_symlink():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    releases_root = releases_raw.resolve()
    displaced_dir = Path(displaced_raw)
    release_dir = Path(release_raw)
    if (
        not displaced_dir.is_absolute()
        or ".." in displaced_dir.parts
        or displaced_dir.is_symlink()
        or displaced_dir.parent.is_symlink()
        or not _is_within_dir(displaced_dir, releases_root)
        or not release_dir.is_absolute()
        or ".." in release_dir.parts
        or release_dir.is_symlink()
        or release_dir.parent.is_symlink()
        or not _is_within_dir(release_dir, releases_root)
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    displaced_res = displaced_dir.resolve()
    release_res = release_dir.resolve()
    if (
        displaced_res.parent != releases_root
        or not displaced_dir.name.startswith(".tls-next-")
        or displaced_res.name != displaced_dir.name
        or release_res.parent != releases_root
        or release_dir.name.startswith(".")
        or release_res.name != release_dir.name
        or displaced_res == release_res
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    return record


def _auto_ca_journal_forward_committed(root, record, *, raise_on_oserror=False):
    tls_dir = Path(root) / TLS_DIR_NAME
    release_dir = Path(record["release_dir"])
    expected = record.get("expected_new_digests")
    return (
        record.get("phase") == "committed"
        and _release_files_verified(tls_dir, expected, raise_on_oserror=raise_on_oserror)
        and _is_managed_auto_ca_release_dir(release_dir, raise_on_oserror=raise_on_oserror)
        and _release_files_verified(
            release_dir, expected, allow_marker=True, raise_on_oserror=raise_on_oserror
        )
    )


def _recover_pending_auto_ca_unlocked(root):
    pending_path = root / _PENDING_AUTO_CA_NAME
    if not pending_path.exists() and not pending_path.is_symlink():
        return {"recovered": False}
    record = _parse_pending_auto_ca_journal(root, pending_path)
    phase = record["phase"]
    pre_exists = record["pre_exists"]
    displaced_dir = Path(record["displaced_dir"])
    release_dir = Path(record["release_dir"])
    expected_new_digests = record["expected_new_digests"]
    prior_digests = record.get("prior_digests")
    tls_dir = root / TLS_DIR_NAME
    try:
        forward_committed = _auto_ca_journal_forward_committed(root, record, raise_on_oserror=True)
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect auto-CA recovery state: %s" % exc,
        ) from exc
    if forward_committed:
        preserved_dirs = set()
        warn = _try_finalize_committed_auto_ca_journal(
            root, preserved_dirs=preserved_dirs, ignore_remove_error=False
        )
        if warn is not None:
            raise sm.Refusal("TLS_RECOVERY_FAILED", warn["message"])
        return {"recovered": True, "action": "committed"}
    if phase == "committed":
        raise sm.Refusal(
            "TLS_RECOVERY_FAILED",
            "committed auto-CA journal failed forward verification; live tls/ and the release were left unchanged",
        )
    if phase != "rolling_back":
        rb_record = dict(record)
        rb_record["phase"] = "rolling_back"
        _write_json_atomic(pending_path, rb_record, mode=0o600)
    if pre_exists:
        try:
            live_matches_prior = (
                not tls_dir.is_symlink()
                and tls_dir.is_dir()
                and _release_files_verified(tls_dir, prior_digests, raise_on_oserror=True)
            )
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect live tls/ during rollback: %s" % exc,
            ) from exc
        if not live_matches_prior:
            try:
                displaced_matches_prior = (
                    not displaced_dir.is_symlink()
                    and displaced_dir.is_dir()
                    and _release_files_verified(displaced_dir, prior_digests, raise_on_oserror=True)
                )
            except OSError as exc:
                raise sm.Refusal(
                    "TLS_FILE_UNREADABLE",
                    "Cannot inspect displaced auto-CA directory during rollback: %s" % exc,
                ) from exc
            if not displaced_matches_prior:
                raise sm.Refusal(
                    "TLS_RECOVERY_FAILED",
                    "neither live tls/ nor displaced generation matches journal prior_digests and 0600 key mode",
                )
            if not os.path.lexists(tls_dir):
                try:
                    os.replace(displaced_dir, tls_dir)
                except OSError as exc:
                    raise sm.Refusal("TLS_RECOVERY_FAILED", str(exc)) from exc
            else:
                if tls_dir.is_symlink() or not tls_dir.is_dir():
                    raise sm.Refusal("TLS_RECOVERY_FAILED", "live tls/ is not a directory during rollback")
                try:
                    _swap_tls_generation(tls_dir, displaced_dir)
                except OSError as exc:
                    raise sm.Refusal("TLS_RECOVERY_FAILED", str(exc)) from exc
            if tls_dir.is_symlink() or not _release_files_verified(tls_dir, prior_digests):
                raise sm.Refusal(
                    "TLS_RECOVERY_FAILED",
                    "restored tls/ digests or key mode do not match journal prior_digests",
                )
        os.chmod(tls_dir, 0o700)
        _fsync_path(tls_dir)
        _fsync_path(root)
        _verify_and_remove_displaced_auto_ca_dir(
            displaced_dir,
            expected_new_digests,
            allow_staging_marker=True,
        )
    else:
        if os.path.lexists(tls_dir):
            try:
                live_digests = _dir_digests(tls_dir)
            except OSError as exc:
                raise sm.Refusal(
                    "TLS_FILE_UNREADABLE",
                    "Cannot inspect live tls/ during rollback: %s" % exc,
                ) from exc
            if (
                tls_dir.is_symlink()
                or not tls_dir.is_dir()
                or live_digests != expected_new_digests
            ):
                raise sm.Refusal(
                    "TLS_RECOVERY_FAILED",
                    "live tls/ does not match expected_new_digests during rollback",
                )
            failed = root / (".tls-failed-" + secrets.token_hex(8))
            try:
                os.replace(tls_dir, failed)
                _fsync_path(root)
                shutil.rmtree(failed)
            except OSError as exc:
                raise sm.Refusal("TLS_RECOVERY_FAILED", str(exc)) from exc
        if os.path.lexists(tls_dir):
            raise sm.Refusal("TLS_RECOVERY_FAILED", "tls/ still exists after rollback")
        _verify_and_remove_displaced_auto_ca_dir(
            displaced_dir,
            expected_new_digests,
            allow_staging_marker=True,
        )
        _fsync_path(root)
    committed = _load_committed_state(root)
    keep_strs = {committed.get("current"), committed.get("previous")}
    _verify_and_remove_uncommitted_auto_ca_release_dir(release_dir, expected_new_digests, keep_strs)
    pending_path.unlink()
    _fsync_path(root)
    return {"recovered": True, "action": "rolled_back"}


def _overlay_matches_prior_or_tx(
    target_p,
    *,
    prior_exists,
    prior_sha,
    expected_sha=None,
    tx_release_dir=None,
    tx_gw_dir=None,
):
    """Return True if `target_p` still reflects its prior state or a publication from this transaction."""
    target = Path(target_p)
    if not os.path.lexists(target):
        return not prior_exists
    if target.is_symlink() or not target.is_file():
        return False
    try:
        raw_bytes = target.read_bytes()
    except OSError:
        return False
    cur_sha = hashlib.sha256(raw_bytes).hexdigest()
    if prior_exists and cur_sha == prior_sha:
        return True
    # Destructive rollback is allowed only for the exact bytes this transaction
    # recorded before replacement, or for the unchanged prior document. A bind
    # that merely points at the release directory does not prove ownership.
    if expected_sha is not None and cur_sha == expected_sha:
        return True
    return False



def _digests_without_staging_marker(directory):
    """Return directory digests, ignoring a legitimate `.tls-staging.json` marker."""
    live = _dir_digests(directory)
    if not isinstance(live, dict):
        return None
    if _STAGING_MARKER_NAME in live:
        return {name: digest for name, digest in live.items() if name != _STAGING_MARKER_NAME}
    return live


def _release_content_digests(directory):
    """Return release digests, ignoring staging and release-ownership markers."""
    live = _dir_digests(directory)
    if not isinstance(live, dict):
        return None
    ignored = {_STAGING_MARKER_NAME, _RELEASE_MARKER_NAME}
    return {name: digest for name, digest in live.items() if name not in ignored}


def _classify_live_tls_tree(tls_dir, *, prior_digests, transaction_digests):
    """Classify a live tls/ tree before rollback is allowed to discard it.

    Only an absent tree, the exact recorded prior entry set, or the exact
    in-flight transaction entry set may be rolled back. Any other live or
    quarantined content must be left in place. A leftover staging marker is
    ignored so an early crash boundary can still match the journaled maps.
    """
    tls_dir = Path(tls_dir)
    if not os.path.lexists(tls_dir):
        return "absent"
    if tls_dir.is_symlink() or not tls_dir.is_dir():
        return "unexpected"
    live = _digests_without_staging_marker(tls_dir)
    if not isinstance(live, dict):
        return "unexpected"
    if isinstance(prior_digests, dict) and live == prior_digests:
        return "exact_prior"
    if isinstance(transaction_digests, dict) and live == transaction_digests:
        return "exact_transaction"
    return "unexpected"


def _quarantine_matches_rollback_maps(failed_dir, *, prior_digests, transaction_digests):
    """True when a recorded quarantine is absent or matches a journaled digest map."""
    if failed_dir is None or not os.path.lexists(failed_dir):
        return True
    failed_path = Path(failed_dir)
    if failed_path.is_symlink() or not failed_path.is_dir():
        return False
    live = _digests_without_staging_marker(failed_path)
    if not isinstance(live, dict):
        return False
    if isinstance(prior_digests, dict) and live == prior_digests:
        return True
    if isinstance(transaction_digests, dict) and live == transaction_digests:
        return True
    return False


def _candidate_tree_matches_expected(directory, expected_digests):
    """True when a candidate release or gateway tree is absent or matches journaled digests."""
    directory = Path(directory)
    if not os.path.lexists(directory):
        return True
    if directory.is_symlink() or not directory.is_dir():
        return False
    if not isinstance(expected_digests, dict):
        return False
    live = _release_content_digests(directory)
    return isinstance(live, dict) and live == expected_digests


def _candidate_has_unexpected_entries(directory, expected_digests):
    """True when a candidate tree contains names outside the journaled digest map."""
    if directory is None or not os.path.lexists(directory):
        return False
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        return True
    if not isinstance(expected_digests, dict):
        return True
    live = _release_content_digests(directory)
    if not isinstance(live, dict):
        return True
    return any(name not in expected_digests for name in live)


def _require_rollback_candidates(release_dir, expected_tls, gateway_dir=None, expected_gateway=None):
    """Refuse rollback when a candidate tree contains unexpected operator files.

    Missing or rewritten journaled files stay eligible for live rollback, but
    destructive cleanup later deletes a candidate only when its digests still match.
    """
    if _candidate_has_unexpected_entries(release_dir, expected_tls):
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    if gateway_dir is not None and _candidate_has_unexpected_entries(gateway_dir, expected_gateway):
        raise sm.Refusal("TLS_RECOVERY_FAILED")


def _remove_candidate_if_unchanged(directory, expected_digests, referenced):
    """Delete a candidate tree only when it still matches the journaled digests."""
    if directory is None:
        return
    if _candidate_tree_matches_expected(directory, expected_digests):
        _remove_unreferenced_tree(directory, referenced)


def _recover_pending_tls_activation_unlocked(gateway_dir):
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False, invalid_code="TLS_FILE_UNREADABLE")
    pending_path = root / _PENDING_ACTIVATION_NAME
    if not pending_path.exists() and not pending_path.is_symlink():
        auto_res = _recover_pending_auto_ca_unlocked(root)
        _sweep_stale_staging_dirs_unlocked(root)
        return auto_res
    if pending_path.is_symlink() or not pending_path.is_file():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    try:
        record = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None

    if isinstance(record, dict) and record.get("kind") == "restore_backup":
        return _recover_restore_backup_record(root, pending_path, record)
    if isinstance(record, dict) and record.get("kind") == "publish_material":
        return _recover_publish_material_record(root, pending_path, record)

    v = _validate_pending_record(root, record)
    phase = v["phase"]
    tls_dir = v["tls_dir"]
    dest_p = v["dest_p"]
    durable_p = v["durable_p"]
    release_id = v["release_id"]
    release_dir = v["release_dir"]
    gw_release_dir = v["gw_release_dir"]
    previous_dir = v["previous_dir"]
    incoming_dir = v["incoming_dir"]
    overlay_tmp = v["overlay_tmp"]

    if v["defer_finalize"] and durable_p is not None:
        forward_committed = (
            phase == "activating"
            and _overlay_mounts_exact_release(
                root,
                durable_p,
                release_id,
                gw_release_dir=gw_release_dir,
                expected_gateway_digests=v["expected_gateway_digests"],
                expected_push_token_sha256=v["expected_push_token_sha256"],
            )
            and _release_files_verified(release_dir, v["expected_tls"], allow_marker=True)
            and _release_files_verified(tls_dir, v["expected_tls"])
            and _gateway_files_verified(
                root,
                gw_release_dir,
                v["expected_gateway_digests"],
                v["expected_push_token_sha256"],
            )
        )
    else:
        forward_committed = (
            phase == "activating"
            and dest_p.is_file()
            and not dest_p.is_symlink()
            and hashlib.sha256(dest_p.read_bytes()).hexdigest() == v["expected_sha"]
            and _overlay_mounts_exact_release(
                root,
                dest_p,
                release_id,
                gw_release_dir=gw_release_dir,
                expected_gateway_digests=v["expected_gateway_digests"],
                expected_push_token_sha256=v["expected_push_token_sha256"],
            )
            and _release_files_verified(release_dir, v["expected_tls"], allow_marker=True)
            and _gateway_files_verified(
                root,
                gw_release_dir,
                v["expected_gateway_digests"],
                v["expected_push_token_sha256"],
            )
            and (
                _release_files_verified(tls_dir, v["expected_tls"])
                or (
                    not tls_dir.exists()
                    and not tls_dir.is_symlink()
                    and incoming_dir is not None
                    and _release_files_verified(incoming_dir, v["expected_tls"])
                )
            )
        )

    if forward_committed:
        commit_target = durable_p if (v["defer_finalize"] and durable_p is not None) else dest_p
        if stat.S_IMODE(commit_target.lstat().st_mode) != 0o600:
            os.chmod(commit_target, 0o600)
        _fsync_path(commit_target)
        if commit_target.parent.exists():
            _fsync_path(commit_target.parent)
        sm.sync_dir(gw_release_dir)
        if (not tls_dir.exists() and not tls_dir.is_symlink()) and incoming_dir is not None and incoming_dir.is_dir():
            os.replace(incoming_dir, tls_dir)
            _unlink_staging_marker(tls_dir)
            _fchmod_real_dir(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root)
        _record_completed_backup(root, previous_dir, expected_digests=v["prior_tls_digests"])
        action = "committed"
    else:
        live_disposition = _classify_live_tls_tree(
            tls_dir,
            prior_digests=v["prior_tls_digests"] if v["pre_exists"] else None,
            transaction_digests=v["expected_tls"],
        )
        if live_disposition == "unexpected":
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _quarantine_matches_rollback_maps(
            v["failed_dir"],
            prior_digests=v["prior_tls_digests"] if v["pre_exists"] else None,
            transaction_digests=v["expected_tls"],
        ):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        _require_rollback_candidates(
            release_dir,
            v["expected_tls"],
            gw_release_dir,
            v["expected_gateway_digests"],
        )
        check_dest = not v["defer_finalize"] or dest_p.parent.is_dir()
        if check_dest and not _overlay_matches_prior_or_tx(
            dest_p,
            prior_exists=v["prior_dest_exists"],
            prior_sha=v["prior_dest_sha"],
            expected_sha=v["expected_sha"],
            tx_release_dir=release_dir,
            tx_gw_dir=gw_release_dir,
        ):
            raise sm.Refusal("TLS_RECOVERY_FAILED")

        check_durable = v["defer_finalize"] and durable_p is not None and not _paths_alias(durable_p, dest_p)
        if check_durable:
            if not durable_p.parent.is_dir() or durable_p.parent.is_symlink():
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            dur_release_dir = (
                root / "tls-releases" / v["expected_durable_release_id"]
                if v.get("expected_durable_release_id")
                else release_dir
            )
            dur_gw_dir = v.get("expected_durable_gateway_dir") or gw_release_dir
            if not _overlay_matches_prior_or_tx(
                durable_p,
                prior_exists=v["prior_durable_exists"],
                prior_sha=v["prior_durable_sha"],
                expected_sha=v["expected_sha"],
                tx_release_dir=dur_release_dir,
                tx_gw_dir=dur_gw_dir,
            ):
                raise sm.Refusal("TLS_RECOVERY_FAILED")

        if phase != "rolling_back":
            rb_record = dict(record)
            rb_record["phase"] = "rolling_back"
            _write_json_atomic(pending_path, rb_record)

        if check_dest:
            try:
                _restore_destination(dest_p, v["prior_dest_bytes"], v["prior_dest_mode"])
                if v["prior_dest_exists"]:
                    if not dest_p.is_file() or dest_p.is_symlink() or hashlib.sha256(dest_p.read_bytes()).hexdigest() != v["prior_dest_sha"]:
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    _fsync_path(dest_p)
                elif dest_p.exists() or dest_p.is_symlink():
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
                if dest_p.parent.is_dir():
                    _fsync_path(dest_p.parent)
            except OSError:
                raise sm.Refusal("TLS_RECOVERY_FAILED") from None

        if check_durable:
            try:
                _restore_destination(durable_p, v["prior_durable_bytes"], v["prior_durable_mode"])
                if v["prior_durable_exists"]:
                    if (
                        not durable_p.is_file()
                        or durable_p.is_symlink()
                        or hashlib.sha256(durable_p.read_bytes()).hexdigest() != v["prior_durable_sha"]
                        or stat.S_IMODE(durable_p.lstat().st_mode) != (v["prior_durable_mode"] or 0o600)
                    ):
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    _fsync_path(durable_p)
                elif durable_p.exists() or durable_p.is_symlink():
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
                _fsync_path(durable_p.parent)
            except OSError:
                raise sm.Refusal("TLS_RECOVERY_FAILED") from None

        if v["pre_exists"]:
            _restore_previous_dir_atomic(
                root, tls_dir, previous_dir, v["prior_tls_digests"], failed_dir=v["failed_dir"]
            )
        else:
            failed_dir = v["failed_dir"]
            if tls_dir.exists() or tls_dir.is_symlink():
                if tls_dir.is_dir() and not tls_dir.is_symlink():
                    if os.path.lexists(failed_dir):
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    os.replace(tls_dir, failed_dir)
                    _fsync_path(root)
                else:
                    tls_dir.unlink()
                    _fsync_path(root)
            if tls_dir.exists() or tls_dir.is_symlink():
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            _cleanup_quarantine_dir(root, failed_dir)
            _fsync_path(root)

        ref_target = durable_p if (v["defer_finalize"] and durable_p is not None) else dest_p
        try:
            referenced = _overlay_source_paths(ref_target, strict=True)
        except sm.Refusal:
            referenced = None
        if referenced is not None:
            _remove_candidate_if_unchanged(release_dir, v["expected_tls"], referenced)
            _remove_candidate_if_unchanged(gw_release_dir, v["expected_gateway_digests"], referenced)
        action = "rolled_back"

    if incoming_dir is not None and incoming_dir.exists():
        shutil.rmtree(incoming_dir, ignore_errors=True)
    if overlay_tmp is not None and (overlay_tmp.exists() or overlay_tmp.is_symlink()):
        try:
            overlay_tmp.unlink()
        except OSError:
            pass
    pending_path.unlink()
    _fsync_path(root)
    auto_res = _recover_pending_auto_ca_unlocked(root)
    _sweep_stale_staging_dirs_unlocked(root)
    if auto_res.get("recovered"):
        return {"recovered": True, "action": action, "auto_ca": auto_res}
    return {"recovered": True, "action": action}


def _require_nonempty_text(value, *, code="TLS_ARGUMENT_INVALID"):
    if not isinstance(value, str) or not value.strip():
        raise sm.Refusal(code)
    return value


def finalize_tls_activation(
    gateway_dir, overlay_path=None, tx_id=None, *, install_lock=None, in_install_lock=False, install_lock_fd=None
):
    """Verify durable Compose publication and finalize pending TLS activation under lock."""
    if tx_id is not None:
        _require_nonempty_text(tx_id)
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False)
    overlay_p = (
        _resolve_gateway_member_path(
            _require_nonempty_path(overlay_path),
            gateway_root=root,
            invalid_code="TLS_FILE_UNREADABLE",
            allow_home_symlink=True,
        )
        if overlay_path is not None
        else None
    )
    with _tls_operation_locks(
        root, install_lock=install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
    ):
        pending_path = root / _PENDING_ACTIVATION_NAME
        if not pending_path.exists() and not pending_path.is_symlink():
            raise sm.Refusal("TLS_ACTIVATION_JOURNAL_MISSING")
        if pending_path.is_symlink() or not pending_path.is_file():
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        try:
            record = json.loads(pending_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
        v = _validate_pending_record(root, record)
        if v["phase"] != "activating":
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if tx_id is not None and tx_id != v["tx_id"]:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        target_overlay = overlay_p if overlay_p is not None else (v["durable_p"] or v["dest_p"])
        if v["durable_p"] is not None and not _paths_alias(target_overlay, v["durable_p"]):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _overlay_mounts_exact_release(
            root,
            target_overlay,
            v["release_id"],
            gw_release_dir=v["gw_release_dir"],
            expected_gateway_digests=v["expected_gateway_digests"],
            expected_push_token_sha256=v["expected_push_token_sha256"],
        ):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _release_files_verified(v["release_dir"], v["expected_tls"], allow_marker=True):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _release_files_verified(v["tls_dir"], v["expected_tls"]):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _gateway_files_verified(
            root,
            v["gw_release_dir"],
            v["expected_gateway_digests"],
            v["expected_push_token_sha256"],
        ):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        _fsync_path(target_overlay)
        _fsync_path(target_overlay.parent)
        sm.sync_dir(v["gw_release_dir"])
        _record_completed_backup(root, v["previous_dir"], expected_digests=v["prior_tls_digests"])
        if v["incoming_dir"] is not None and v["incoming_dir"].exists():
            shutil.rmtree(v["incoming_dir"], ignore_errors=True)
        if v["overlay_tmp"] is not None and (v["overlay_tmp"].exists() or v["overlay_tmp"].is_symlink()):
            try:
                v["overlay_tmp"].unlink()
            except OSError:
                pass
        pending_path.unlink()
        _fsync_path(root)
        _sweep_stale_staging_dirs_unlocked(root)
        return {"finalized": True, "release_id": v["release_id"], "tx_id": v["tx_id"]}


def recover_pending_tls_activation(gateway_dir, *, install_lock=None, in_install_lock=False, install_lock_fd=None):
    """Reconcile any interrupted TLS activation/overlay commit under the gateway lock."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False)
    with _tls_operation_locks(
        root, install_lock=install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
    ):
        return _recover_pending_tls_activation_unlocked(root)


def prune_tls_releases(
    gateway_dir,
    active_release=None,
    overlay_path=None,
    *,
    commit=True,
    reservation_id=None,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Keep the active TLS release and the last committed previous generation."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False)
    overlay_p = _resolve_gateway_member_path(
        _require_nonempty_path(overlay_path),
        gateway_root=root,
        invalid_code="TLS_FILE_UNREADABLE",
        allow_home_symlink=True,
    )
    active_p = (
        _resolve_gateway_member_path(
            _require_nonempty_path(active_release), gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
        if active_release is not None
        else None
    )
    with _tls_operation_locks(
        root, install_lock=install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
    ):
        _recover_pending_tls_activation_unlocked(root)
        return _prune_tls_releases_unlocked(
            root,
            active_release=active_p,
            overlay_path=overlay_p,
            commit=commit,
            reservation_id=reservation_id,
        )


def _is_managed_release_dir(path, *, expected_kind=None, raise_on_oserror=False):
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if not _MANAGED_RELEASE_ID_RE.fullmatch(path.name):
        return False
    marker = path / _RELEASE_MARKER_NAME
    try:
        m_st = os.lstat(marker)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if stat.S_ISLNK(m_st.st_mode) or not stat.S_ISREG(m_st.st_mode):
        return False
    try:
        raw_marker = marker.read_text(encoding="utf-8")
    except OSError:
        if raise_on_oserror:
            raise
        return False
    try:
        doc = json.loads(raw_marker)
    except ValueError:
        return False
    if (
        not isinstance(doc, dict)
        or isinstance(doc.get("version"), bool)
        or doc.get("version") != 1
        or doc.get("managed") != "tls-gateway"
    ):
        return False
    kind = doc.get("kind")
    if kind not in ("auto-ca", "custom"):
        return False
    if expected_kind is not None and kind != expected_kind:
        return False
    return True


def _is_managed_auto_ca_release_dir(path, *, raise_on_oserror=False):
    """Require a valid auto-ca ID, 0700 dir, v1 auto-ca marker, exact modes, and exact file allowlist."""
    path = Path(path)
    try:
        dir_st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode) or stat.S_IMODE(dir_st.st_mode) != 0o700:
        return False
    if not _AUTO_CA_RELEASE_ID_RE.fullmatch(path.name):
        return False
    try:
        entries = list(path.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_oserror:
            raise
        return False
    expected_modes = {
        LEAF_CERT_NAME: 0o644,
        LEAF_KEY_NAME: 0o600,
        _RELEASE_MARKER_NAME: 0o600,
    }
    if {entry.name for entry in entries} != set(expected_modes):
        return False
    for entry in entries:
        try:
            est = os.lstat(entry)
        except FileNotFoundError:
            return False
        except OSError:
            if raise_on_oserror:
                raise
            return False
        if stat.S_ISLNK(est.st_mode) or not stat.S_ISREG(est.st_mode):
            return False
        if stat.S_IMODE(est.st_mode) != expected_modes[entry.name]:
            return False
    return _is_managed_release_dir(path, expected_kind="auto-ca", raise_on_oserror=raise_on_oserror)


def _is_legacy_custom_release_dir_shape(path):
    """Return True if an unmarked directory matches legacy custom tls-releases/<id> shape."""
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        return False
    if not _MANAGED_RELEASE_ID_RE.fullmatch(path.name):
        return False
    if (path / _RELEASE_MARKER_NAME).exists() or (path / _RELEASE_MARKER_NAME).is_symlink():
        return False
    try:
        entries = list(path.iterdir())
    except OSError:
        return False
    names = set()
    for entry in entries:
        try:
            est = os.lstat(entry)
        except OSError:
            return False
        if stat.S_ISLNK(est.st_mode) or not stat.S_ISREG(est.st_mode):
            return False
        if entry.name not in ("server.crt", "key.pem", "ca.crt"):
            return False
        if entry.name == "key.pem" and stat.S_IMODE(est.st_mode) != 0o600:
            return False
        names.add(entry.name)
    return {"server.crt", "key.pem"}.issubset(names)


def _legacy_committed_release_paths(root, releases_dir):
    committed = _load_committed_state(root)
    releases_res = Path(releases_dir).resolve()
    legacy = set()
    raw_candidates = [committed.get("current"), committed.get("previous"), *(committed.get("replaced_sources") or [])]
    for raw in raw_candidates:
        if not isinstance(raw, str) or not raw:
            continue
        try:
            cand = Path(raw)
            if cand.is_symlink():
                continue
            cand_res = cand.resolve()
            rel = cand_res.relative_to(releases_res)
        except (OSError, ValueError):
            continue
        if len(rel.parts) != 1 or rel.parts[0].startswith("prev-") or rel.parts[0].startswith("."):
            continue
        if _is_legacy_custom_release_dir_shape(cand_res):
            legacy.add(cand_res)
    return legacy


def _adopt_legacy_custom_releases(root, releases_dir):
    """Stamp legacy unmarked custom releases recorded in .tls-committed.json so they rotate/prune cleanly."""
    adopted = []
    ownership = {entry["name"]: entry for entry in _load_release_ownership_entries(releases_dir)}
    for cand_res in sorted(_legacy_committed_release_paths(root, releases_dir)):
        marker = cand_res / _RELEASE_MARKER_NAME
        if marker.exists() or marker.is_symlink():
            continue
        entry = ownership.get(cand_res.name)
        if entry is not None and _release_ownership_mismatch(cand_res, entry):
            continue
        _write_json_atomic(marker, {"version": 1, "managed": "tls-gateway", "kind": "custom"}, mode=0o600)
        adopted.append(cand_res)
    return adopted


def _verified_release_dir_candidate(releases_dir, candidate, *, legacy_allowed=None, raise_on_oserror=False):
    try:
        releases_path = Path(releases_dir)
        try:
            rel_dir_st = os.lstat(releases_path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(rel_dir_st.st_mode) or not stat.S_ISDIR(rel_dir_st.st_mode):
            return None
        releases_res = releases_path.resolve()
        cand_path = Path(candidate)
        try:
            cand_st = os.lstat(cand_path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(cand_st.st_mode) or not _is_within_dir(
            cand_path, releases_path, raise_on_oserror=raise_on_oserror
        ):
            return None
        cand_res = cand_path.resolve()
        rel = cand_res.relative_to(releases_res)
    except (OSError, ValueError) as exc:
        if raise_on_oserror and isinstance(exc, OSError):
            raise
        return None
    if len(rel.parts) != 1 or rel.parts[0].startswith("prev-") or rel.parts[0].startswith("."):
        return None
    if not _is_managed_release_dir(cand_res, raise_on_oserror=raise_on_oserror):
        if legacy_allowed is None or cand_res not in legacy_allowed:
            return None
    marker_path = cand_res / _STAGING_MARKER_NAME
    if marker_path.exists() or marker_path.is_symlink():
        return None
    cert_path = cand_res / "server.crt"
    key_path = cand_res / "key.pem"
    try:
        try:
            cert_st = os.lstat(cert_path)
            key_st = os.lstat(key_path)
        except FileNotFoundError:
            return None
        if (
            not stat.S_ISREG(cert_st.st_mode)
            or stat.S_ISLNK(cert_st.st_mode)
            or not stat.S_ISREG(key_st.st_mode)
            or stat.S_ISLNK(key_st.st_mode)
            or stat.S_IMODE(key_st.st_mode) != 0o600
        ):
            return None
    except OSError:
        if raise_on_oserror:
            raise
        return None
    return cand_res


def _verified_overlay_release_dir(root, overlay_path, *, legacy_allowed=None, raise_on_oserror=False):
    """Extract an unambiguous release dir from verified `:ro` TLS mount(s) in `overlay_path`."""
    overlay = Path(overlay_path)
    try:
        ov_st = os.lstat(overlay)
    except FileNotFoundError:
        return None
    except OSError:
        if raise_on_oserror:
            raise
        return None
    if stat.S_ISLNK(ov_st.st_mode) or not stat.S_ISREG(ov_st.st_mode):
        return None
    try:
        overlay_dir = Path(schema._safe_abspath(str(overlay))).parent
        raw_ov = overlay.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        if raise_on_oserror:
            raise
        return None
    except schema.ConfigError:
        return None
    try:
        document = json.loads(raw_ov)
    except ValueError:
        return None
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        return None
    nginx = services.get("nginx")
    if not isinstance(nginx, dict):
        return None
    volumes = nginx.get("volumes")
    if not isinstance(volumes, list):
        return None
    releases_path = Path(root) / "tls-releases"
    try:
        rel_dir_st = os.lstat(releases_path)
    except FileNotFoundError:
        return None
    except OSError:
        if raise_on_oserror:
            raise
        return None
    if (
        stat.S_ISLNK(rel_dir_st.st_mode)
        or not stat.S_ISDIR(rel_dir_st.st_mode)
        or not _is_within_dir(releases_path, root, raise_on_oserror=raise_on_oserror)
    ):
        return None
    try:
        releases_dir = releases_path.resolve()
    except OSError:
        if raise_on_oserror:
            raise
        return None
    expected_file_targets = {
        "/etc/mega-tls/server.crt": "server.crt",
        "/etc/mega-tls/key.pem": "key.pem",
    }
    matched_file_releases = {}
    matched_dir_releases = []
    for volume in volumes:
        norm_target, invalid = _extract_volume_target_norm(volume)
        if invalid:
            return None
        if _is_target_within_prefix(norm_target, "/etc/mega-tls"):
            if not isinstance(volume, dict):
                return None
            if norm_target == "/etc/mega-tls":
                if volume.get("type") != "bind" or volume.get("read_only") is not True:
                    return None
                src_path = _resolve_overlay_bind_source(volume.get("source"), overlay_dir)
                if src_path is None:
                    return None
                try:
                    try:
                        src_st = os.lstat(src_path)
                    except FileNotFoundError:
                        return None
                    if stat.S_ISLNK(src_st.st_mode) or not _is_within_dir(
                        src_path, releases_path, raise_on_oserror=raise_on_oserror
                    ):
                        return None
                    src_res = src_path.resolve()
                    rel = src_res.relative_to(releases_dir)
                except (OSError, ValueError) as exc:
                    if raise_on_oserror and isinstance(exc, OSError):
                        raise
                    return None
                if len(rel.parts) != 1:
                    return None
                rel_dir = _verified_release_dir_candidate(
                    releases_path, releases_path / rel.parts[0], raise_on_oserror=raise_on_oserror
                )
                if rel_dir is None or not _is_managed_auto_ca_release_dir(rel_dir, raise_on_oserror=raise_on_oserror):
                    return None
                matched_dir_releases.append(rel_dir)
                continue
            if norm_target not in expected_file_targets:
                return None
            target = norm_target
        else:
            continue
        if volume.get("type") != "bind" or volume.get("read_only") is not True or target in matched_file_releases:
            return None
        src_path = _resolve_overlay_bind_source(volume.get("source"), overlay_dir)
        if src_path is None:
            return None
        try:
            try:
                src_st = os.lstat(src_path)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(src_st.st_mode) or not _is_within_dir(
                src_path, releases_path, raise_on_oserror=raise_on_oserror
            ):
                return None
            src_res = src_path.resolve()
            rel = src_res.relative_to(releases_dir)
        except (OSError, ValueError) as exc:
            if raise_on_oserror and isinstance(exc, OSError):
                raise
            return None
        if len(rel.parts) != 2 or rel.parts[1] != expected_file_targets[target]:
            return None
        rel_dir = _verified_release_dir_candidate(
            releases_path,
            releases_path / rel.parts[0],
            legacy_allowed=legacy_allowed,
            raise_on_oserror=raise_on_oserror,
        )
        if rel_dir is None:
            return None
        matched_file_releases[target] = rel_dir
    if matched_dir_releases:
        if matched_file_releases or len(matched_dir_releases) != 1:
            return None
        return matched_dir_releases[0]
    if set(matched_file_releases) != set(expected_file_targets):
        return None
    unique_releases = set(matched_file_releases.values())
    if len(unique_releases) != 1:
        return None
    release_dir = next(iter(unique_releases))
    if not _overlay_tls_mounts_all_readonly(root, overlay, document, release_id=release_dir.name):
        return None
    return release_dir


def _pid_is_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _inspect_reservation_entry(root_path, entry, *, releases_dir=None):
    """Inspect a reservation JSON file; fail closed with TLS_FILE_UNREADABLE on I/O, JSON, or schema errors."""
    entry = Path(entry)
    if releases_dir is None:
        releases_dir = Path(root_path) / "tls-releases"
    try:
        entry_st = os.lstat(entry)
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect TLS reservation %s: %s" % (entry.name, exc),
        ) from exc
    if not entry.name.endswith(".json"):
        return ("skip", None, None)
    if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISREG(entry_st.st_mode):
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "TLS reservation %s is not a regular file." % entry.name,
        )
    try:
        raw_entry = entry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot read TLS reservation %s: %s" % (entry.name, exc),
        ) from exc
    try:
        doc = json.loads(raw_entry)
    except ValueError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Malformed TLS reservation %s: %s" % (entry.name, exc),
        ) from exc
    if not isinstance(doc, dict):
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s: expected JSON object." % entry.name)
    required_keys = {"release_id", "release_dir", "pid", "rendered"}
    allowed_keys = required_keys | {"overlay_path"}
    if not required_keys.issubset(doc.keys()) or not set(doc.keys()).issubset(allowed_keys):
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s schema." % entry.name)
    pid = doc.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s pid." % entry.name)
    rel_id = doc.get("release_id")
    if not isinstance(rel_id, str) or not rel_id.strip():
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s release_id." % entry.name)
    rel_raw = doc.get("release_dir")
    if not isinstance(rel_raw, str) or not rel_raw.strip():
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s release_dir." % entry.name)
    rel_path = Path(rel_raw)
    if not rel_path.is_absolute() or ".." in rel_path.parts or not _MANAGED_RELEASE_ID_RE.fullmatch(rel_path.name) or rel_path.name != rel_id:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s release path." % entry.name)
    if not isinstance(doc.get("rendered"), bool):
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s rendered flag." % entry.name)
    if "overlay_path" in doc and (not isinstance(doc["overlay_path"], str) or not doc["overlay_path"].strip()):
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Invalid TLS reservation %s overlay_path." % entry.name)
    try:
        rel_under_releases = rel_path.parent.resolve() == releases_dir.resolve()
    except OSError:
        rel_under_releases = rel_path.parent == releases_dir
    if not rel_under_releases:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "TLS reservation %s release_dir outside tls-releases." % entry.name)
    if not _pid_is_alive(pid):
        return ("stale", None, None)
    try:
        rel_st = os.lstat(rel_path)
    except FileNotFoundError:
        return ("stale", None, None)
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect reserved release %s: %s" % (rel_raw, exc),
        ) from exc
    if stat.S_ISLNK(rel_st.st_mode) or not stat.S_ISDIR(rel_st.st_mode):
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Reserved release %s failed verification." % rel_raw,
        )
    cand = None
    try:
        rel_dir_st = os.lstat(releases_dir)
    except FileNotFoundError:
        rel_dir_st = None
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect reserved release %s: %s" % (rel_raw, exc),
        ) from exc
    if rel_dir_st is not None and not stat.S_ISLNK(rel_dir_st.st_mode) and stat.S_ISDIR(rel_dir_st.st_mode):
        try:
            cand = _verified_release_dir_candidate(releases_dir, rel_raw, raise_on_oserror=True)
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect reserved release %s: %s" % (rel_raw, exc),
            ) from exc
    if cand is None:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Reserved release %s failed verification." % rel_raw,
        )
    if doc.get("rendered") and isinstance(doc.get("overlay_path"), str) and doc["overlay_path"]:
        ov_p = Path(doc["overlay_path"])
        try:
            ov_st = os.lstat(ov_p)
        except FileNotFoundError:
            return ("stale", None, None)
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect reserved overlay %s: %s" % (ov_p, exc),
            ) from exc
        if stat.S_ISLNK(ov_st.st_mode):
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Reserved overlay %s is a symlink." % ov_p,
            )
        if not stat.S_ISREG(ov_st.st_mode):
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Reserved overlay %s is not a regular file." % ov_p,
            )
        try:
            ov_rels = _overlay_release_dirs(root_path, ov_p, raise_on_oserror=True, raise_on_invalid=True)
            replacement = _verified_overlay_release_dir(root_path, ov_p, raise_on_oserror=True)
        except (OSError, UnicodeDecodeError) as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot read reserved overlay %s: %s" % (ov_p, exc),
            ) from exc
        if str(cand) not in ov_rels:
            if replacement is None or str(replacement) == str(cand):
                raise sm.Refusal(
                    "TLS_FILE_UNREADABLE",
                    "Reserved overlay %s lacks a valid replacement TLS binding." % ov_p,
                )
            return ("stale", None, None)
    return ("live", cand, doc)


def _assert_reservation_id_available_unlocked(root_path, reservation_id):
    """Refuse reusing an explicit reservation ID held by an active live reservation."""
    res_id = str(reservation_id)
    if not _RESERVATION_ID_RE.fullmatch(res_id):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    res_dir = _validate_reservations_dir(root_path)
    try:
        os.lstat(res_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot inspect reservations directory: %s" % exc) from exc
    res_file = res_dir / f"{res_id}.json"
    try:
        res_st = os.lstat(res_file)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot inspect TLS reservation %s: %s" % (res_id, exc)) from exc
    if stat.S_ISLNK(res_st.st_mode):
        raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked reservation file.")
    if not stat.S_ISREG(res_st.st_mode):
        raise sm.Refusal("TLS_FILE_UNREADABLE", "TLS reservation %s is not a regular file." % res_id)
    status, _cand, _doc = _inspect_reservation_entry(root_path, res_file)
    if status == "live":
        raise sm.Refusal("TLS_ARGUMENT_INVALID", "Auto-CA reservation %s is already active." % res_id)


def _active_reserved_release_dirs(root_path, *, reap_stale=True):
    """Return active reserved `tls-releases/<id>` Paths under the gateway lock."""
    res_dir = _validate_reservations_dir(root_path)
    try:
        os.lstat(res_dir)
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot inspect reservations directory: %s" % exc) from exc
    releases_dir = Path(root_path) / "tls-releases"
    reserved = set()
    stale_entries = []
    try:
        entries = sorted(res_dir.iterdir())
    except OSError as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot list reservations directory: %s" % exc) from exc
    for entry in entries:
        status, cand, _doc = _inspect_reservation_entry(root_path, entry, releases_dir=releases_dir)
        if status == "skip":
            continue
        if status == "stale":
            if reap_stale:
                stale_entries.append(entry)
            continue
        reserved.add(cand)
    for entry in stale_entries:
        entry.unlink(missing_ok=True)
    return reserved


def _record_auto_ca_reservation(
    root_path,
    release_dir,
    reservation_id,
    *,
    owner_pid=None,
    overlay_path=None,
    rendered=False,
):
    res_id = str(reservation_id)
    if not _RESERVATION_ID_RE.fullmatch(res_id):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    _assert_reservation_id_available_unlocked(root_path, res_id)
    res_dir = _validate_reservations_dir(root_path)
    res_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(res_dir, 0o700)
    payload = {
        "release_id": Path(release_dir).name,
        "release_dir": str(Path(release_dir).resolve()),
        "pid": int(owner_pid) if owner_pid is not None else os.getpid(),
        "rendered": bool(rendered),
    }
    if overlay_path is not None:
        payload["overlay_path"] = str(Path(overlay_path).resolve())
    _write_json_atomic(res_dir / f"{res_id}.json", payload, mode=0o600)


def mark_auto_ca_reservation_rendered(
    root,
    reservation_id,
    overlay_path,
    *,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Mark a held auto-CA reservation as rendered to `overlay_path` under the operation locks."""
    if not reservation_id:
        return
    res_id = str(reservation_id)
    if not _RESERVATION_ID_RE.fullmatch(res_id):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    root_path = _validate_root_arg(root)
    res_dir = root_path / _RESERVATIONS_DIR_NAME
    if not res_dir.is_dir() or res_dir.is_symlink():
        raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation directory is missing or invalid")
    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        res_file = res_dir / f"{res_id}.json"
        if not res_file.is_file() or res_file.is_symlink():
            raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s is missing" % res_id)
        try:
            doc = json.loads(res_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s is unreadable" % res_id) from exc
        if not isinstance(doc, dict):
            raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s is invalid" % res_id)
        rel_raw = doc.get("release_dir")
        releases_dir = root_path / "tls-releases"
        cand = (
            _verified_release_dir_candidate(releases_dir, rel_raw)
            if isinstance(rel_raw, str) and rel_raw and releases_dir.is_dir() and not releases_dir.is_symlink()
            else None
        )
        if cand is None or not _is_managed_auto_ca_release_dir(cand):
            raise sm.Refusal("TLS_RECOVERY_FAILED", "pinned auto-CA release directory is missing or invalid")
        doc["rendered"] = True
        if overlay_path is not None:
            doc["overlay_path"] = str(Path(overlay_path).resolve())
        _write_json_atomic(res_file, doc, mode=0o600)


def _validate_owner_pid(owner_pid):
    """Validate an auto-CA reservation owner PID (int or decimal string) before any state change."""
    if isinstance(owner_pid, bool):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if isinstance(owner_pid, int):
        parsed = owner_pid
    elif isinstance(owner_pid, str):
        raw = owner_pid.strip()
        if not raw.isascii() or not raw.isdecimal():
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        sig = raw.lstrip("0")
        if not sig or len(sig) > 10:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        parsed = int(sig, 10)
    else:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if parsed <= 0 or parsed > 2147483647 or not _pid_is_alive(parsed):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    return parsed


def _validate_auto_ca_overlay_dest(root, dest_path, *, install_lock=None):
    """Refuse overlay destinations resolving into managed CA, TLS, release, lock, or tx state."""
    root_path = _validate_root_arg(root)
    if dest_path is None or isinstance(dest_path, bool):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    try:
        raw_str = os.fspath(dest_path)
    except TypeError as exc:
        raise sm.Refusal("TLS_ARGUMENT_INVALID") from exc
    if not isinstance(raw_str, str) or not raw_str.strip():
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    dest_p = Path(raw_str)
    root_res = Path(os.path.realpath(str(root_path)))
    dest_res = Path(os.path.realpath(str(dest_p)))
    if dest_res == root_res:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    try:
        rel_parts = dest_res.relative_to(root_res).parts
    except ValueError:
        rel_parts = ()
    if rel_parts and rel_parts[0].startswith((".tls-", ".ca-")):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    managed_dirs = [
        root_res / CA_DIR_NAME,
        root_res / TLS_DIR_NAME,
        root_res / "tls-releases",
        root_res / _RESERVATIONS_DIR_NAME,
    ]
    managed_files = [
        root_res / _GATEWAY_LOCK_NAME,
        root_res / "install.lock",
        root_res.parent / "install.lock",
        root_res / _PENDING_ACTIVATION_NAME,
        root_res / _PENDING_AUTO_CA_NAME,
        root_res / _COMMITTED_STATE_NAME,
        root_res / _COMPLETED_BACKUPS_NAME,
    ]
    recorded_lock = _peek_pending_install_lock(root_res)
    if recorded_lock is not None:
        try:
            rec_cand = _resolve_gateway_member_path(
                recorded_lock, gateway_root=root_res, invalid_code="TLS_FILE_UNREADABLE"
            )
            managed_files.append(Path(os.path.realpath(str(rec_cand))))
        except sm.Refusal:
            pass
    if install_lock is not None:
        lock_raw = str(install_lock).strip()
        if lock_raw:
            managed_files.append(Path(os.path.realpath(lock_raw)))
    if os.path.isdir(root_res):
        try:
            with os.scandir(root_res) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith((".tls-", ".ca-")) or (
                        name.startswith("gateway-") and entry.is_dir(follow_symlinks=False)
                    ):
                        entry_res = Path(os.path.realpath(entry.path))
                        if entry.is_dir(follow_symlinks=False):
                            managed_dirs.append(entry_res)
                        else:
                            managed_files.append(entry_res)
        except OSError:
            pass
    for mdir in managed_dirs:
        if dest_res == mdir or mdir in dest_res.parents:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
    for mfile in managed_files:
        if dest_res == mfile or mfile in dest_res.parents:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
    managed_inodes = set()
    for mpath in (*managed_dirs, *managed_files):
        try:
            if os.path.lexists(mpath):
                st_m = os.stat(mpath)
                managed_inodes.add((st_m.st_dev, st_m.st_ino))
        except OSError:
            continue
    if managed_inodes:
        for chk in (dest_p, dest_p.parent):
            try:
                if os.path.lexists(chk):
                    st_c = os.stat(chk)
                    if (st_c.st_dev, st_c.st_ino) in managed_inodes:
                        raise sm.Refusal("TLS_ARGUMENT_INVALID")
            except OSError:
                continue
    if os.path.lexists(dest_p):
        if dest_p.is_symlink():
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Refusing symlinked overlay destination.")
        if not dest_p.is_file():
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Overlay destination is not a regular file.")
    return dest_p


def _publish_auto_ca_gateway_overlay_unlocked(
    root_path, reservation_id, release_dir, staged_overlay_path, dest_path, *, install_lock=None
):
    """Verify reservation + pinned release under lock, atomically publish overlay, and mark rendered."""
    res_id = str(reservation_id)
    dest_p = Path(dest_path)
    staged_p = Path(staged_overlay_path)
    expected_rel = str(Path(release_dir).resolve())
    res_dir = root_path / _RESERVATIONS_DIR_NAME
    res_file = res_dir / f"{res_id}.json"
    if (
        not res_dir.is_dir()
        or res_dir.is_symlink()
        or not res_file.is_file()
        or res_file.is_symlink()
    ):
        raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s is missing or invalid" % res_id)
    try:
        doc = json.loads(res_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s is unreadable" % res_id) from exc
    if not isinstance(doc, dict) or doc.get("release_dir") != expected_rel or not _pid_is_alive(doc.get("pid")):
        raise sm.Refusal("TLS_RECOVERY_FAILED", "auto-CA reservation %s no longer matches release" % res_id)
    releases_dir = root_path / "tls-releases"
    cand = (
        _verified_release_dir_candidate(releases_dir, release_dir)
        if releases_dir.is_dir() and not releases_dir.is_symlink()
        else None
    )
    if cand is None or str(cand) != expected_rel or not _is_managed_auto_ca_release_dir(cand):
        raise sm.Refusal("TLS_RECOVERY_FAILED", "pinned auto-CA release directory %s is missing or invalid" % expected_rel)
    _validate_auto_ca_overlay_dest(root_path, dest_p, install_lock=install_lock)
    prior_exists = os.path.lexists(dest_p)
    prior_bytes = None
    prior_mode = None
    if prior_exists:
        if not dest_p.is_file():
            raise sm.Refusal("TLS_FILE_UNREADABLE", "Overlay destination is not a regular file.")
        prior_bytes = dest_p.read_bytes()
        prior_mode = stat.S_IMODE(dest_p.lstat().st_mode)
    try:
        os.replace(staged_p, dest_p)
        os.chmod(dest_p, 0o600)
        _fsync_path(dest_p)
        _fsync_path(dest_p.parent)
        doc["rendered"] = True
        doc["overlay_path"] = str(dest_p.resolve())
        _write_json_atomic(res_file, doc, mode=0o600)
    except BaseException as pub_exc:
        # Reconcile actual destination state under the gateway lock even if an
        # interrupt occurred immediately after os.replace took effect.
        restore_mode = prior_mode if prior_mode is not None else 0o600
        needs_rollback = True
        if prior_exists:
            try:
                if (
                    not dest_p.is_symlink()
                    and dest_p.is_file()
                    and dest_p.read_bytes() == prior_bytes
                    and stat.S_IMODE(dest_p.lstat().st_mode) == restore_mode
                ):
                    needs_rollback = False
            except BaseException:
                needs_rollback = True
        else:
            try:
                if not os.path.lexists(dest_p):
                    needs_rollback = False
            except BaseException:
                needs_rollback = True
        if needs_rollback:
            rollback_confirmed = False
            try:
                if prior_exists:
                    restore_staged = _stage_sibling_file(dest_p, prior_bytes, restore_mode)
                    try:
                        os.replace(restore_staged, dest_p)
                        try:
                            os.chmod(dest_p, restore_mode)
                        except OSError:
                            pass
                    finally:
                        if os.path.lexists(restore_staged):
                            try:
                                restore_staged.unlink()
                            except OSError:
                                pass
                    _fsync_path(dest_p.parent)
                    rollback_confirmed = (
                        not dest_p.is_symlink()
                        and dest_p.is_file()
                        and dest_p.read_bytes() == prior_bytes
                        and stat.S_IMODE(dest_p.lstat().st_mode) == restore_mode
                    )
                else:
                    if os.path.lexists(dest_p):
                        dest_p.unlink()
                    _fsync_path(dest_p.parent)
                    rollback_confirmed = not os.path.lexists(dest_p)
            except BaseException:
                rollback_confirmed = False
            if not rollback_confirmed:
                try:
                    pub_exc._retain_gateway_artifacts = True
                except AttributeError:
                    err = sm.Refusal(
                        "TLS_RECOVERY_FAILED",
                        "Gateway overlay publication failed and destination rollback could not be confirmed: %s" % pub_exc,
                    )
                    err._retain_gateway_artifacts = True
                    raise err from pub_exc
        raise


def publish_auto_ca_gateway_overlay(
    root,
    reservation_id,
    release_dir,
    staged_overlay_path,
    dest_path,
    *,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Verify reservation + pinned release under lock, atomically publish overlay, and mark rendered."""
    if not reservation_id:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    res_id = str(reservation_id)
    if not _RESERVATION_ID_RE.fullmatch(res_id):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    root_path = _validate_root_arg(root)
    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        _publish_auto_ca_gateway_overlay_unlocked(
            root_path, res_id, release_dir, staged_overlay_path, dest_path, install_lock=install_lock
        )


def _overlay_matches_expected_bytes(
    root,
    dest_path,
    expected_bytes,
    *,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Return True under lock if dest_path matches expected_bytes or cannot be ruled out."""
    root_path = _validate_root_arg(root)
    dest_p = Path(dest_path)
    expected_digest = hashlib.sha256(expected_bytes).hexdigest()
    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        try:
            if dest_p.is_symlink() or not dest_p.is_file():
                return False
            return hashlib.sha256(dest_p.read_bytes()).hexdigest() == expected_digest
        except OSError:
            return True


def _release_committed_reservations(root_path, *, active=None, overlay_path=None, active_release=None, reservation_id=None):
    res_dir = Path(root_path) / _RESERVATIONS_DIR_NAME
    if not res_dir.is_dir() or res_dir.is_symlink():
        return
    ov_resolved = str(Path(overlay_path).resolve()) if overlay_path else None
    active_str = str(Path(active).resolve()) if active is not None else None
    res_id_str = str(reservation_id) if reservation_id else None
    removed = False
    for entry in list(res_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith(".json"):
            continue
        try:
            doc = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        doc_ov = doc.get("overlay_path")
        doc_rel = doc.get("release_dir")
        if res_id_str is not None:
            if entry.stem == res_id_str and (active_str is None or doc_rel == active_str):
                entry.unlink(missing_ok=True)
                removed = True
            continue
        if not doc.get("rendered"):
            continue
        if ov_resolved is not None:
            if doc_ov == ov_resolved and active_str is not None and doc_rel == active_str:
                entry.unlink(missing_ok=True)
                removed = True
        elif active_release is not None and active_str is not None and doc_rel == active_str:
            entry.unlink(missing_ok=True)
            removed = True
    if removed:
        _fsync_path(res_dir)


def _mark_disposable_staging_dir(stage_dir):
    stage_dir = Path(stage_dir)
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    marker = stage_dir / _STAGING_MARKER_NAME
    if os.path.lexists(marker):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(marker))
    payload = (
        json.dumps({"version": 1, "managed": "tls-gateway", "kind": "disposable-staging"}, sort_keys=True) + "\n"
    ).encode("utf-8")
    fd, temporary = tempfile.mkstemp(
        prefix="." + stage_dir.name + ".staging.",
        suffix=".tmp",
        dir=str(stage_dir.parent),
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_path(temporary)
        os.replace(temporary, marker)
        os.chmod(marker, 0o600)
        _fsync_path(marker)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.lexists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def release_auto_ca_reservation(
    root,
    reservation_id,
    *,
    expected_release_dir=None,
    expected_pid=None,
    expected_overlay_path=None,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Release an in-flight auto-CA generation reservation under the operation locks."""
    if not reservation_id:
        return
    res_id = str(reservation_id)
    if not _RESERVATION_ID_RE.fullmatch(res_id):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    root_path = _validate_root_arg(root)
    res_dir = _validate_reservations_dir(root_path) if os.path.lexists(root_path) else (root_path / _RESERVATIONS_DIR_NAME)
    if not os.path.lexists(res_dir):
        return
    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        res_dir = _validate_reservations_dir(root_path)
        if not os.path.lexists(res_dir):
            return
        res_file = res_dir / f"{res_id}.json"
        if not os.path.lexists(res_file):
            return
        if (
            expected_release_dir is not None
            or expected_pid is not None
            or expected_overlay_path is not None
        ):
            if res_file.is_symlink() or not res_file.is_file():
                return
            try:
                doc = json.loads(res_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(doc, dict):
                return
            if expected_release_dir is not None and doc.get("release_dir") != str(Path(expected_release_dir).resolve()):
                return
            if expected_pid is not None and doc.get("pid") != int(expected_pid):
                return
            if expected_overlay_path is not None and doc.get("overlay_path") != str(Path(expected_overlay_path).resolve()):
                return
        if res_file.exists() or res_file.is_symlink():
            res_file.unlink(missing_ok=True)
            _fsync_path(res_dir)


def _sweep_stale_tls_staging_dirs(root_path, *, exclude_dirs=None):
    """Sweep verified disposable `.ca-stage-*`, `.tls-stage-*`, and `.tls-next-*` dirs under lock."""
    root = Path(root_path)
    try:
        protected = _active_reserved_release_dirs(root, reap_stale=True)
    except sm.Refusal as exc:
        if exc.code == "TLS_FILE_UNREADABLE":
            return
        raise
    if exclude_dirs:
        for ex_dir in exclude_dirs:
            try:
                protected.add(Path(ex_dir).resolve())
            except OSError:
                pass
    for journal_name in (_PENDING_ACTIVATION_NAME, _PENDING_AUTO_CA_NAME):
        pending_file = root / journal_name
        if pending_file.is_file() and not pending_file.is_symlink():
            try:
                pdoc = json.loads(pending_file.read_text(encoding="utf-8"))
                if isinstance(pdoc, dict):
                    for key in ("incoming_dir", "previous_dir", "release_dir", "displaced_dir"):
                        val = pdoc.get(key)
                        if isinstance(val, str) and val:
                            try:
                                protected.add(Path(val).resolve())
                            except OSError:
                                pass
            except (OSError, ValueError):
                pass
    _recover_ca_publish_records(root)
    if root.is_dir() and not root.is_symlink():
        for child in list(root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name.startswith((".ca-stage-", ".tls-stage-", ".tls-next-")) and _is_disposable_staging_dir(child):
                try:
                    if child.resolve() in protected:
                        continue
                except OSError:
                    continue
                _sweep_disposable_candidate_under_lock(child)
    releases = root / "tls-releases"
    if releases.is_dir() and not releases.is_symlink():
        for child in list(releases.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name.startswith((".tls-next-", ".tls-stage-")) and _is_disposable_staging_dir(child):
                try:
                    if child.resolve() in protected:
                        continue
                except OSError:
                    continue
                _sweep_disposable_candidate_under_lock(child)


def _is_prunable_release_entry(releases_dir, candidate, *, legacy_allowed=None):
    """Return True only for installer-generated release dirs or verified disposable staging dirs."""
    if candidate.is_symlink() or not candidate.is_dir():
        return False
    if _is_disposable_staging_dir(candidate):
        return True
    if not (_RELEASE_DIR_NAME_RE.fullmatch(candidate.name) or _MANAGED_RELEASE_ID_RE.fullmatch(candidate.name)):
        return False
    try:
        cand_res = candidate.resolve()
    except OSError:
        return False
    is_legacy = legacy_allowed is not None and cand_res in legacy_allowed
    is_managed = _is_managed_release_dir(candidate)
    ledger_owned = candidate.name in _load_release_ownership(releases_dir)
    if not (is_managed or is_legacy or ledger_owned):
        return False
    try:
        entries = list(candidate.iterdir())
    except OSError:
        return False
    allowed = {"server.crt", "key.pem", "ca.crt", _RELEASE_MARKER_NAME}
    names = set()
    for item in entries:
        if item.is_symlink() or not item.is_file() or item.name not in allowed:
            return False
        names.add(item.name)
    if is_managed:
        return _RELEASE_MARKER_NAME in names
    return "server.crt" in names and "key.pem" in names



_RELEASE_LEDGER_NAME = ".release-ownership.json"


def _load_release_ownership_entries(releases_dir):
    """Installer-published release records, including full file digests when known."""
    path = Path(releases_dir) / _RELEASE_LEDGER_NAME
    if path.is_symlink() or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        key_sha = entry.get("key_sha256")
        if not (isinstance(name, str) and _MANAGED_RELEASE_ID_RE.fullmatch(name) and _validate_sha256_hex(key_sha)):
            continue
        files = entry.get("files")
        record = {"name": name, "key_sha256": key_sha}
        if files is not None:
            if (
                not isinstance(files, dict)
                or not files
                or any(not isinstance(fname, str) or not _validate_sha256_hex(digest) for fname, digest in files.items())
                or files.get("key.pem") != key_sha
            ):
                continue
            record["files"] = dict(files)
        kept.append(record)
    return kept


def _load_release_ownership(releases_dir):
    """Names of release directories this installer actually published."""
    return {entry["name"] for entry in _load_release_ownership_entries(releases_dir)}


def _write_release_ownership_entries(releases_dir, entries):
    releases_dir = Path(releases_dir)
    payload = []
    for entry in entries:
        item = {"name": entry["name"], "key_sha256": entry["key_sha256"]}
        if isinstance(entry.get("files"), dict):
            item["files"] = dict(entry["files"])
        payload.append(item)
    _write_json_atomic(releases_dir / _RELEASE_LEDGER_NAME, {"entries": payload})
    _fsync_path(releases_dir)


def _release_ownership_mismatch(directory, entry):
    """True when a readable directory is not the recorded snapshot.

    An unreadable directory is not a mismatch: the caller must keep the ledger
    entry so a later prune can retry. Staging and release markers are ignored so
    a DL-29 ledger remains comparable after marker adoption.
    """
    live = _release_content_digests(directory)
    if live is None:
        return False
    recorded = entry.get("files")
    if isinstance(recorded, dict):
        recorded_content = {
            name: digest
            for name, digest in recorded.items()
            if name not in (_STAGING_MARKER_NAME, _RELEASE_MARKER_NAME)
        }
        return live != recorded_content
    key_sha = live.get("key.pem")
    if key_sha != entry.get("key_sha256"):
        return True
    return bool(set(live) - {"server.crt", "key.pem", "ca.crt"})


def _record_release_ownership(releases_dir, release_dir):
    """Persist positive ownership evidence when a release is published."""
    releases_dir = Path(releases_dir)
    release_dir = Path(release_dir)
    if not _MANAGED_RELEASE_ID_RE.fullmatch(release_dir.name):
        return
    files = _release_content_digests(release_dir)
    if not isinstance(files, dict) or not _validate_sha256_hex(files.get("key.pem")):
        raise sm.Refusal("TLS_RECOVERY_FAILED", "published release has no readable private key")
    key_sha = files["key.pem"]
    merged = [entry for entry in _load_release_ownership_entries(releases_dir) if entry["name"] != release_dir.name]
    merged.append({"name": release_dir.name, "key_sha256": key_sha, "files": files})
    _write_release_ownership_entries(releases_dir, merged)
    return merged


def _retire_release_ownership_names(releases_dir, names):
    drop = {name for name in names if isinstance(name, str)}
    if not drop:
        return
    kept = [entry for entry in _load_release_ownership_entries(releases_dir) if entry["name"] not in drop]
    _write_release_ownership_entries(releases_dir, kept)


_PREV_LEDGER_NAME = ".prev-ownership.json"
def _load_prev_ledger(releases_dir):
    path = Path(releases_dir) / _PREV_LEDGER_NAME
    if path.is_symlink() or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        key_sha = entry.get("key_sha256")
        files = entry.get("files")
        if (
            isinstance(name, str)
            and name.startswith("prev-")
            and "/" not in name
            and _validate_sha256_hex(key_sha)
        ):
            record = {"name": name, "key_sha256": key_sha}
            if files is not None:
                if (
                    not isinstance(files, dict)
                    or not files
                    or any(not isinstance(fname, str) or not _validate_sha256_hex(digest) for fname, digest in files.items())
                    or files.get("key.pem") != key_sha
                ):
                    continue
                record["files"] = dict(files)
            kept.append(record)
    return kept


def _record_displaced_prev(releases_dir, previous):
    """Remember an installer-owned `tls/` snapshot moved to `prev-<hex>`."""
    previous = Path(previous)
    releases_dir = Path(releases_dir)
    if not previous.name.startswith("prev-") or previous.is_symlink() or not previous.is_dir():
        return
    files = _dir_digests(previous)
    if not isinstance(files, dict) or not _validate_sha256_hex(files.get("key.pem")):
        return
    entries = [item for item in _load_prev_ledger(releases_dir) if item["name"] != previous.name]
    record = {"name": previous.name, "key_sha256": files["key.pem"], "files": files}
    entries.append(record)
    _write_json_atomic(releases_dir / _PREV_LEDGER_NAME, {"entries": entries})
    _fsync_path(releases_dir)


def _retire_displaced_prevs(root, releases, referenced):
    """Drop installer-owned `prev-*` copies once no pending rollback names them.

    A directory is removed only when its `key.pem` digest still matches the
    ledger entry recorded at the swap. Unknown directories, supplied originals,
    and a `prev-*` still named by the activation journal are left in place.
    """
    releases = Path(releases)
    needed = set()
    pending = Path(root) / _PENDING_ACTIVATION_NAME
    if pending.is_symlink():
        return
    if pending.is_file():
        try:
            record = json.loads(pending.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        previous_raw = record.get("previous_dir") if isinstance(record, dict) else None
        if isinstance(previous_raw, str) and previous_raw.strip():
            needed.add(Path(previous_raw).name)
    remaining = []
    removal_failed = []
    for entry in _load_prev_ledger(releases):
        name = entry["name"]
        child = releases / name
        if name in needed:
            remaining.append(entry)
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        live = _dir_digests(child)
        recorded = entry.get("files")
        if live is None:
            remaining.append(entry)
            continue
        if isinstance(recorded, dict):
            if live != recorded:
                continue
        else:
            if live.get("key.pem") != entry["key_sha256"] or set(live) - {"server.crt", "key.pem", "ca.crt"}:
                continue
        key_path = child / "key.pem"
        if key_path.is_symlink() or not key_path.is_file():
            remaining.append(entry)
            continue
        if referenced is not None and _path_is_referenced(child, referenced):
            remaining.append(entry)
            continue
        shutil.rmtree(child, ignore_errors=True)
        if os.path.lexists(child):
            remaining.append(entry)
            removal_failed.append(name)
    ledger_path = releases / _PREV_LEDGER_NAME
    if remaining or ledger_path.exists():
        _write_json_atomic(ledger_path, {"entries": remaining})
        _fsync_path(releases)
    if removal_failed:
        # The retry entry is persisted above; a later prune can succeed once the
        # permissions recover, but this run must not report success.
        raise sm.Refusal(
            "TLS_RECOVERY_FAILED",
            "obsolete TLS snapshot could not be removed: %s" % ",".join(sorted(removal_failed)),
        )


def _prune_tls_releases_unlocked(gateway_dir, active_release=None, overlay_path=None, *, commit=True, reservation_id=None):
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if overlay_path is None:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    releases = _require_real_releases_dir(
        root,
        create=False,
        require_exists=True,
        missing_code="TLS_RECOVERY_FAILED",
        invalid_code="TLS_FILE_UNREADABLE",
    )
    _validate_reservations_dir(root)
    legacy_allowed = set(_adopt_legacy_custom_releases(root, releases) if commit else _legacy_committed_release_paths(root, releases))
    active = _verified_overlay_release_dir(root, overlay_path, legacy_allowed=legacy_allowed)
    if active is None:
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    if active_release is not None:
        explicit_active = _verified_release_dir_candidate(releases, active_release, legacy_allowed=legacy_allowed)
        if explicit_active is None or explicit_active != active:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
    durable_overlay = root / "deploy-local.compose.yml"
    if os.path.lexists(durable_overlay):
        durable_active = _verified_overlay_release_dir(root, durable_overlay, legacy_allowed=legacy_allowed)
        if durable_active is None or durable_active != active:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
    try:
        referenced = _overlay_source_paths(overlay_path, strict=True, raise_on_oserror=True)
        if os.path.lexists(durable_overlay):
            referenced |= _overlay_source_paths(durable_overlay, strict=True, raise_on_oserror=True)
    except (OSError, UnicodeDecodeError) as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot read gateway overlay %s: %s" % (overlay_path, exc)) from exc
    reserved_dirs = _active_reserved_release_dirs(root)

    committed = _load_committed_state(root)
    committed_cur = committed.get("current")
    committed_prev = committed.get("previous")
    replaced_sources = committed.get("replaced_sources") or []
    completed_backups = _load_completed_backups(root)
    active_str = str(active) if active is not None else None

    if commit and active_str is not None:
        if committed_cur and committed_cur != active_str and Path(committed_cur).is_dir():
            new_prev = committed_cur
        elif not committed_cur and replaced_sources:
            new_prev = next(
                (src for src in replaced_sources if src != active_str and Path(src).is_dir()),
                committed_prev,
            )
        else:
            new_prev = committed_prev
    else:
        new_prev = committed_prev

    prune_candidates = []
    for child in list(releases.iterdir()):
        try:
            resolved = child.resolve()
            managed = _is_managed_release_dir(child, raise_on_oserror=True)
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect TLS release %s: %s" % (child.name, exc),
            ) from exc
        ledger_owned = child.name in _load_release_ownership(releases)
        if managed or resolved in legacy_allowed or ledger_owned:
            prune_candidates.append((child, resolved))
    keep = set()
    keep.update(reserved_dirs)
    if active is not None:
        keep.add(active)
    if commit and active_str is not None:
        if new_prev and Path(new_prev).is_dir():
            keep.add(Path(new_prev).resolve())
        elif replaced_sources:
            for src in replaced_sources:
                if src != active_str and Path(src).is_dir():
                    keep.add(Path(src).resolve())
                    break
    else:
        for ref in (committed_cur, committed_prev, *replaced_sources):
            if ref and Path(ref).is_dir():
                keep.add(Path(ref).resolve())

    # Persist and fsync the new committed record (naming active + new_prev, both present on disk)
    # BEFORE deleting obsolete releases so crashes/ENOSPC cannot leave a dangling pointer.
    if commit and active_str is not None:
        _write_json_atomic(
            root / _COMMITTED_STATE_NAME,
            {
                "current": active_str,
                "previous": new_prev,
                "replaced_sources": [],
            },
        )
    prune_errors = False
    retired_release_names = []
    ownership_by_name = {entry["name"]: entry for entry in _load_release_ownership_entries(releases)}
    for child, resolved in prune_candidates:
        entry = ownership_by_name.get(child.name)
        if entry is not None and child.is_dir() and not child.is_symlink():
            if resolved not in keep and _release_ownership_mismatch(child, entry):
                continue
        if not _is_prunable_release_entry(releases, child, legacy_allowed=legacy_allowed):
            continue
        if resolved in keep or _path_is_referenced(child, referenced):
            continue
        if entry is not None and _release_ownership_mismatch(child, entry):
            continue
        try:
            shutil.rmtree(child)
        except OSError:
            prune_errors = True
        if os.path.lexists(child):
            prune_errors = True
        elif child.name in ownership_by_name:
            retired_release_names.append(child.name)
    try:
        present_names = {child.name for child in releases.iterdir()}
    except OSError:
        present_names = None
        prune_errors = True
    if present_names is not None:
        for name in ownership_by_name:
            if name not in present_names and name not in retired_release_names:
                retired_release_names.append(name)
    if retired_release_names:
        _retire_release_ownership_names(releases, retired_release_names)

    pending_prev = None
    pending_file = root / _PENDING_ACTIVATION_NAME
    if pending_file.is_file() and not pending_file.is_symlink():
        try:
            pending_doc = json.loads(pending_file.read_text(encoding="utf-8"))
            if isinstance(pending_doc, dict) and isinstance(pending_doc.get("previous_dir"), str) and pending_doc["previous_dir"]:
                pending_prev = Path(pending_doc["previous_dir"]).resolve()
        except (OSError, ValueError):
            pass

    releases_resolved = releases.resolve()
    retained_backups = []
    for backup_entry in completed_backups:
        backup_path = Path(backup_entry["path"])
        if not os.path.lexists(backup_path):
            continue
        try:
            b_st = os.lstat(backup_path)
            if (
                stat.S_ISLNK(b_st.st_mode)
                or not stat.S_ISDIR(b_st.st_mode)
                or ".." in backup_path.parts
                or backup_path.name != backup_entry["name"]
                or not backup_path.name.startswith("prev-")
                or not _is_within_dir(backup_path, releases_resolved, raise_on_oserror=True)
                or backup_path.parent.resolve() != releases_resolved
            ):
                sys.stderr.write(
                    "TLS_CLEANUP_WARNING: preserved unverified backup path %s\n" % backup_path
                )
                continue
        except (OSError, schema.ConfigError):
            sys.stderr.write(
                "TLS_CLEANUP_WARNING: preserved unreadable backup path %s\n" % backup_path
            )
            continue
        resolved_backup = backup_path.resolve()
        if (
            (pending_prev is not None and resolved_backup == pending_prev)
            or resolved_backup in keep
            or _path_is_referenced(backup_path, referenced)
        ):
            retained_backups.append(backup_entry)
            continue
        try:
            actual_digests = _dir_digests(backup_path)
        except OSError:
            actual_digests = None
        if (
            actual_digests is None
            or not set(actual_digests.keys()).issubset(_ALLOWED_TLS_DIR_NAMES)
            or not {"server.crt", "key.pem"}.issubset(actual_digests.keys())
            or actual_digests != backup_entry["digests"]
        ):
            sys.stderr.write(
                "TLS_CLEANUP_WARNING: preserved tampered or unverified backup directory %s\n" % backup_path
            )
            continue
        shutil.rmtree(backup_path, ignore_errors=True)
        if os.path.lexists(backup_path):
            retained_backups.append(backup_entry)

    if retained_backups != completed_backups:
        _save_completed_backups(root, retained_backups)
    if commit and active_str is not None:
        _release_committed_reservations(
            root,
            active=active,
            overlay_path=overlay_path,
            active_release=active_release,
            reservation_id=reservation_id,
        )
    if prune_errors:
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    _retire_displaced_prevs(root, releases, referenced)
    return {"kept": sorted(str(item) for item in keep)}


def _stage_sibling_file(dest_path, data, mode=0o600):
    dest_path = Path(dest_path)
    parent = dest_path.parent
    if not parent.is_dir():
        raise FileNotFoundError(str(parent))
    fd, temporary = tempfile.mkstemp(prefix="." + dest_path.name + ".", suffix=".tmp", dir=str(parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_path(temporary)
        return Path(temporary)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.lexists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise


def _restore_destination(dest_path, prior_bytes, prior_mode):
    dest_path = Path(dest_path)
    if prior_bytes is None:
        if dest_path.is_file() or dest_path.is_symlink():
            dest_path.unlink()
        return
    staged = _stage_sibling_file(dest_path, prior_bytes, prior_mode or 0o600)
    os.replace(staged, dest_path)
    os.chmod(dest_path, prior_mode or 0o600)


def _verify_owned_active_tls_dir(tls_dir):
    """The active TLS directory must be exactly the installer-owned snapshot.

    Anything unexpected (operator notes, supplied originals, subdirectories)
    refuses the swap instead of being moved to prev-* and deleted later.
    """
    tls_dir = Path(tls_dir)
    if tls_dir.is_symlink() or not tls_dir.is_dir():
        raise sm.Refusal("TLS_FILE_UNREADABLE", "active TLS directory is not a real directory")
    allowed = {"server.crt", "key.pem", "ca.crt"}
    names = set()
    for item in tls_dir.iterdir():
        if item.is_symlink() or not item.is_file() or item.name not in allowed:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "unexpected entry in the active TLS directory: %s" % item.name,
            )
        names.add(item.name)
    if not {"server.crt", "key.pem"} <= names:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "active TLS directory is incomplete")


def activate_tls_release(gateway_dir, published, *, _pending_record=None, _pre_incoming=None):
    """Point `tls/` at a completed release without deleting the previous release."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    tls_dir = root / "tls"
    if tls_dir.is_symlink() or (os.path.lexists(tls_dir) and not tls_dir.is_dir()):
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    releases_dir = _require_real_releases_dir(root, create=False)
    incoming_lock_fd = None
    if _pre_incoming is not None:
        incoming = Path(_pre_incoming)
    else:
        incoming = Path(tempfile.mkdtemp(prefix=".tls-next-", dir=root))
        try:
            _fchmod_real_dir(incoming, 0o700)
            incoming_lock_fd = _acquire_staging_dir_lock(incoming)
            _write_staging_marker(incoming)
            copied_digests = {}
            for field, name in _TARGETS.items():
                source = published.get(field)
                if not source:
                    continue
                data = _copy_staged_file(source, incoming / name, 0o600 if field == "key_file" else 0o644)
                copied_digests[name] = hashlib.sha256(data).hexdigest()
            expected_pub_digests = published.get("digests")
            if expected_pub_digests is not None and copied_digests != expected_pub_digests:
                raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
            _fsync_path(incoming)
        except BaseException:
            if incoming.exists():
                shutil.rmtree(incoming, ignore_errors=True)
            if incoming_lock_fd is not None:
                try:
                    os.close(incoming_lock_fd)
                except OSError:
                    pass
            raise
    previous = None
    if _pending_record is not None and _pending_record.get("previous_dir"):
        previous = Path(_pending_record["previous_dir"])
    try:
        if os.path.lexists(tls_dir):
            if _tls_snapshot(tls_dir) is None:
                raise sm.Refusal("TLS_FILE_UNREADABLE", "Refusing unowned or incomplete prior tls/ directory.")
            releases_dir = _require_real_releases_dir(root, create=True, chmod_dir=True)
            if previous is None:
                previous = releases_dir / ("prev-" + secrets.token_hex(8))
            elif not _is_within_dir(previous, releases_dir) or previous.parent.resolve() != releases_dir.resolve():
                raise sm.Refusal("TLS_FILE_UNREADABLE")
            os.replace(tls_dir, previous)
            try:
                _fsync_path(releases_dir)
            except BaseException:
                if _pending_record is None and previous.exists() and not tls_dir.exists():
                    try:
                        os.replace(previous, tls_dir)
                        _fsync_path(root)
                    except OSError:
                        pass
                raise
        renamed = False
        try:
            os.replace(incoming, tls_dir)
            renamed = True
            _unlink_staging_marker(tls_dir)
            _fchmod_real_dir(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root)
            if previous is not None and previous.exists() and not previous.is_symlink():
                _record_displaced_prev(releases_dir, previous)
        except BaseException:
            if renamed and tls_dir.exists():
                failed = None
                if _pending_record is not None and _pending_record.get("failed_dir"):
                    cand_failed = Path(_pending_record["failed_dir"])
                    if not os.path.lexists(cand_failed):
                        failed = cand_failed
                if failed is None:
                    failed = root / (".tls-failed-" + secrets.token_hex(8))
                try:
                    os.replace(tls_dir, failed)
                except OSError:
                    failed = None
                try:
                    if previous is not None and previous.exists():
                        os.replace(previous, tls_dir)
                        _fsync_path(tls_dir)
                        _fsync_path(root)
                        if releases_dir.is_dir() and not releases_dir.is_symlink():
                            _fsync_path(releases_dir)
                    elif tls_dir.exists():
                        shutil.rmtree(tls_dir, ignore_errors=True)
                finally:
                    if failed is not None and Path(failed).exists():
                        shutil.rmtree(failed, ignore_errors=True)
            elif previous is not None and previous.exists() and not tls_dir.exists():
                os.replace(previous, tls_dir)
                _fsync_path(tls_dir)
                _fsync_path(root)
                if releases_dir.is_dir() and not releases_dir.is_symlink():
                    _fsync_path(releases_dir)
            raise
    finally:
        if incoming.exists():
            shutil.rmtree(incoming, ignore_errors=True)
        if incoming_lock_fd is not None:
            try:
                os.close(incoming_lock_fd)
            except OSError:
                pass
    return {
        "cert_file": str(tls_dir / "server.crt"),
        "key_file": str(tls_dir / "key.pem"),
        **({"ca_file": str(tls_dir / "ca.crt")} if published.get("ca_file") else {}),
    }


def _validate_publish_material_record(root, record):
    """Strictly validate a `publish_material` pending activation journal before mutating anything."""
    required_keys = {
        "version",
        "kind",
        "tx_id",
        "phase",
        "pre_exists",
        "release_id",
        "release_dir",
        "tls_dir",
        "incoming_dir",
        "previous_dir",
        "prior_tls_digests",
        "expected_tls_digests",
        "failed_dir",
        "install_lock",
    }
    if not isinstance(record, dict) or set(record.keys()) != required_keys:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if record.get("version") != _PENDING_ACTIVATION_VERSION or isinstance(record.get("version"), bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    if record.get("kind") != "publish_material":
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    tx_id = record.get("tx_id")
    if not isinstance(tx_id, str) or not tx_id.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    phase = record.get("phase")
    if phase not in ("activating", "rolling_back"):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    pre_exists = record.get("pre_exists")
    if not isinstance(pre_exists, bool):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    tls_raw = record.get("tls_dir")
    release_id = record.get("release_id")
    release_raw = record.get("release_dir")
    expected_tls = record.get("expected_tls_digests")
    previous_raw = record.get("previous_dir")
    prior_tls_digests = record.get("prior_tls_digests")
    if (
        not isinstance(tls_raw, str)
        or not tls_raw
        or not isinstance(release_id, str)
        or not release_id
        or "/" in release_id
        or release_id in (".", "..")
        or not isinstance(release_raw, str)
        or not release_raw
        or not isinstance(expected_tls, dict)
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    for req_name in ("server.crt", "key.pem"):
        if not _validate_sha256_hex(expected_tls.get(req_name)):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    for k, val in expected_tls.items():
        if k not in ("server.crt", "key.pem", "ca.crt") or not _validate_sha256_hex(val):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    try:
        root_res = root.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    tls_dir, tls_res = _validate_journal_tls_dir(root, root_res, tls_raw)

    releases_root = root / "tls-releases"
    if releases_root.is_symlink() or (os.path.lexists(releases_root) and not releases_root.is_dir()):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    release_dir = Path(release_raw)
    try:
        releases_res = releases_root.resolve()
        ca_res = (root / "ca").resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if releases_res.parent != root_res or not _is_within_dir(releases_root, root):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    forbidden_targets = {root_res, tls_res, releases_res, ca_res}
    if (
        release_dir.is_symlink()
        or ".." in release_dir.parts
        or not _is_within_dir(release_dir, releases_root)
        or release_dir.parent.resolve() != releases_res
        or release_dir.name != release_id
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    if pre_exists:
        if (
            not isinstance(previous_raw, str)
            or not previous_raw
            or not isinstance(prior_tls_digests, dict)
            or "server.crt" not in prior_tls_digests
            or "key.pem" not in prior_tls_digests
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        for k, val in prior_tls_digests.items():
            if not isinstance(k, str) or "/" in k or not _validate_sha256_hex(val):
                raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        previous_dir = Path(previous_raw)
        if (
            previous_dir.is_symlink()
            or ".." in previous_dir.parts
            or not _is_within_dir(previous_dir, releases_root)
            or previous_dir.parent.resolve() != releases_res
            or not previous_dir.name.startswith("prev-")
        ):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        prev_ok = previous_dir.is_dir() and _dir_digests(previous_dir) == prior_tls_digests
        live_prior_ok = tls_dir.is_dir() and not tls_dir.is_symlink() and _dir_digests(tls_dir) == prior_tls_digests
        if not (prev_ok or live_prior_ok):
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    else:
        if previous_raw is not None or prior_tls_digests is not None:
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        previous_dir = None

    incoming_raw = record.get("incoming_dir")
    if not isinstance(incoming_raw, str) or not incoming_raw.strip():
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    incoming_dir = _resolve_gateway_member_path(
        incoming_raw, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
    )
    if incoming_dir.is_symlink() or ".." in incoming_dir.parts:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
    try:
        incoming_parent_res = incoming_dir.parent.resolve()
        incoming_res = incoming_dir.resolve()
    except OSError:
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID") from None
    if (
        incoming_parent_res != root_res
        or not _STAGING_DIR_NAME_RE.fullmatch(incoming_dir.name)
        or incoming_res in forbidden_targets
    ):
        raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")

    failed_dir = _validate_journal_failed_dir(
        root, root_res, record.get("failed_dir"), forbidden_targets, allow_none=False
    )

    install_lock_raw = record.get("install_lock")
    if install_lock_raw is not None:
        if not isinstance(install_lock_raw, str) or not install_lock_raw.strip():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        install_lock_in = Path(install_lock_raw)
        if not install_lock_in.is_absolute():
            raise sm.Refusal("TLS_RECOVERY_JOURNAL_INVALID")
        install_lock_p = _resolve_gateway_member_path(
            install_lock_in, gateway_root=root, invalid_code="TLS_RECOVERY_JOURNAL_INVALID"
        )
    else:
        install_lock_p = None

    return {
        "tx_id": tx_id,
        "phase": phase,
        "pre_exists": pre_exists,
        "tls_dir": tls_dir,
        "release_id": release_id,
        "release_dir": release_dir,
        "expected_tls_digests": expected_tls,
        "previous_dir": previous_dir,
        "prior_tls_digests": prior_tls_digests,
        "incoming_dir": incoming_dir,
        "failed_dir": failed_dir,
        "install_lock": install_lock_p,
    }


def _recover_publish_material_record(root, pending_path, record):
    v = _validate_publish_material_record(root, record)
    phase = v["phase"]
    tls_dir = v["tls_dir"]
    release_dir = v["release_dir"]
    previous_dir = v["previous_dir"]
    incoming_dir = v["incoming_dir"]
    forward_committed = (
        phase == "activating"
        and _release_files_verified(tls_dir, v["expected_tls_digests"])
        and _release_files_verified(release_dir, v["expected_tls_digests"], allow_marker=True)
    )
    if forward_committed:
        if stat.S_IMODE(tls_dir.lstat().st_mode) != 0o700:
            _fchmod_real_dir(tls_dir, 0o700)
        _fsync_path(tls_dir)
        _fsync_path(release_dir)
        _fsync_path(root)
        action = "committed"
    else:
        live_disposition = _classify_live_tls_tree(
            tls_dir,
            prior_digests=v["prior_tls_digests"] if v["pre_exists"] else None,
            transaction_digests=v["expected_tls_digests"],
        )
        if live_disposition == "unexpected":
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        if not _quarantine_matches_rollback_maps(
            v["failed_dir"],
            prior_digests=v["prior_tls_digests"] if v["pre_exists"] else None,
            transaction_digests=v["expected_tls_digests"],
        ):
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        _require_rollback_candidates(release_dir, v["expected_tls_digests"])
        if phase != "rolling_back":
            rb_record = dict(record)
            rb_record["phase"] = "rolling_back"
            _write_json_atomic(pending_path, rb_record)
        if v["pre_exists"]:
            _restore_previous_dir_atomic(
                root, tls_dir, previous_dir, v["prior_tls_digests"], failed_dir=v["failed_dir"]
            )
        else:
            failed_dir = v["failed_dir"]
            if tls_dir.exists() or tls_dir.is_symlink():
                if tls_dir.is_dir() and not tls_dir.is_symlink():
                    if os.path.lexists(failed_dir):
                        raise sm.Refusal("TLS_RECOVERY_FAILED")
                    os.replace(tls_dir, failed_dir)
                    _fsync_path(root)
                else:
                    tls_dir.unlink()
                    _fsync_path(root)
            if tls_dir.exists() or tls_dir.is_symlink():
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            _cleanup_quarantine_dir(root, failed_dir)
            _fsync_path(root)
        try:
            referenced = _overlay_source_paths(root / "deploy-local.compose.yml", strict=True)
        except sm.Refusal:
            referenced = None
        if referenced is not None:
            _remove_candidate_if_unchanged(release_dir, v["expected_tls_digests"], referenced)
        action = "rolled_back"

    if incoming_dir is not None and incoming_dir.exists():
        shutil.rmtree(incoming_dir, ignore_errors=True)
    pending_path.unlink()
    _fsync_path(root)
    _sweep_stale_staging_dirs_unlocked(root)
    return {"recovered": True, "action": action}


def publish_custom_material(gateway_dir, result, *, install_lock=None, in_install_lock=False, install_lock_fd=None):
    """Publish preflight-staged TLS bytes as an immutable release, then activate tls/.

    Host source paths are never reopened. If staging or the release write fails,
    the prior published release under `gateway_dir/tls` stays intact.
    """
    root = _require_real_gateway_dir(gateway_dir, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False)
    if install_lock is not None:
        raw_lock = _require_nonempty_path(install_lock)
        resolved_install_lock = _resolve_gateway_member_path(
            raw_lock, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
    else:
        resolved_install_lock = None
    with _tls_operation_locks(
        root, install_lock=resolved_install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
    ):
        _recover_pending_tls_activation_unlocked(root)
        _require_real_releases_dir(root, create=False)
        tls_dir = root / "tls"
        if tls_dir.is_symlink() or (os.path.lexists(tls_dir) and not tls_dir.is_dir()):
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        pre_exists = tls_dir.exists() or tls_dir.is_symlink()
        prior_tls = _tls_snapshot(tls_dir) if pre_exists else None
        if pre_exists and prior_tls is None:
            raise sm.Refusal("TLS_FILE_UNREADABLE")
        prior_tls_digests = (
            {name: hashlib.sha256(data).hexdigest() for name, (data, _m) in prior_tls.items()}
            if pre_exists
            else None
        )
        published = write_tls_release(root, result, keep_staging_marker=True)
        pending_path = root / _PENDING_ACTIVATION_NAME
        pending_written = False
        incoming_stage = None
        incoming_lock_fd = None
        activated = False
        previous_dir = None
        failed_dir = None
        pending_record = None
        try:
            incoming_stage = Path(tempfile.mkdtemp(prefix=".tls-next-", dir=root))
            _fchmod_real_dir(incoming_stage, 0o700)
            incoming_lock_fd = _acquire_staging_dir_lock(incoming_stage)
            _write_staging_marker(incoming_stage)
            expected_tls_digests = {}
            for field, name in _TARGETS.items():
                source = published.get(field)
                if not source:
                    continue
                data = _copy_staged_file(source, incoming_stage / name, 0o600 if field == "key_file" else 0o644)
                expected_tls_digests[name] = hashlib.sha256(data).hexdigest()
            expected_pub_digests = published.get("digests")
            if expected_pub_digests is not None and expected_tls_digests != expected_pub_digests:
                raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
            _fsync_path(incoming_stage)

            releases_dir = _require_real_releases_dir(root, create=False, require_exists=True)
            previous_dir = releases_dir / ("prev-" + secrets.token_hex(8)) if pre_exists else None
            failed_dir = root / (".tls-failed-" + secrets.token_hex(8))
            pending_record = {
                "version": _PENDING_ACTIVATION_VERSION,
                "kind": "publish_material",
                "tx_id": secrets.token_hex(16),
                "phase": "activating",
                "pre_exists": pre_exists,
                "release_id": Path(published["release_dir"]).name,
                "release_dir": str(published["release_dir"]),
                "tls_dir": str(tls_dir),
                "incoming_dir": str(incoming_stage),
                "previous_dir": str(previous_dir) if previous_dir is not None else None,
                "prior_tls_digests": prior_tls_digests,
                "expected_tls_digests": expected_tls_digests,
                "failed_dir": str(failed_dir),
                "install_lock": str(resolved_install_lock) if resolved_install_lock is not None else None,
            }
            _validate_publish_material_record(root, pending_record)
            _write_json_atomic(pending_path, pending_record)
            pending_written = True
            _unlink_staging_marker(incoming_stage)
            _fsync_path(incoming_stage)
            _unlink_staging_marker(published["release_dir"])
            _fsync_path(published["release_dir"])

            activate_tls_release(
                root,
                published,
                _pending_record=pending_record,
                _pre_incoming=incoming_stage,
            )
            incoming_stage = None
            if incoming_lock_fd is not None:
                os.close(incoming_lock_fd)
                incoming_lock_fd = None
            activated = True
            pending_path.unlink()
            _fsync_path(root)
            pending_written = False
        except BaseException:
            if incoming_stage is not None and incoming_stage.exists():
                shutil.rmtree(incoming_stage, ignore_errors=True)
            if incoming_lock_fd is not None:
                try:
                    os.close(incoming_lock_fd)
                except OSError:
                    pass
            if pending_written:
                rb_record = dict(pending_record)
                rb_record["phase"] = "rolling_back"
                _write_json_atomic(pending_path, rb_record)
            rollback_err = None
            tls_needs_restore = activated or (
                pending_written
                and (
                    (previous_dir is not None and (previous_dir.exists() or previous_dir.is_symlink()))
                    or (pre_exists and _dir_digests(tls_dir) != prior_tls_digests)
                    or (not pre_exists and (tls_dir.exists() or tls_dir.is_symlink()))
                )
            )
            if tls_needs_restore:
                try:
                    if pre_exists:
                        if previous_dir is not None and (previous_dir.exists() or previous_dir.is_symlink()):
                            _restore_previous_dir_atomic(
                                root, tls_dir, previous_dir, prior_tls_digests, failed_dir=failed_dir
                            )
                        else:
                            _restore_tls_snapshot(tls_dir, prior_tls, failed_dir=failed_dir)
                            _repair_and_verify_restored_tls_dir(tls_dir, prior_tls_digests)
                    else:
                        _restore_tls_snapshot(tls_dir, None, failed_dir=failed_dir)
                        if tls_dir.exists() or tls_dir.is_symlink():
                            raise sm.Refusal("TLS_RECOVERY_FAILED")
                except BaseException as exc:
                    rollback_err = exc
            if rollback_err is not None:
                raise rollback_err
            if pending_written:
                pending_path.unlink()
                _fsync_path(root)
                pending_written = False
            try:
                referenced = _overlay_source_paths(root / "deploy-local.compose.yml", strict=True)
            except sm.Refusal:
                referenced = None
            if referenced is not None:
                _remove_unreferenced_tree(published["release_dir"], referenced)
            raise
    active = {
        "cert_file": str(root / "tls" / "server.crt"),
        "key_file": str(root / "tls" / "key.pem"),
        "release_dir": published["release_dir"],
    }
    if published.get("ca_file"):
        active["ca_file"] = str(root / "tls" / "ca.crt")
    return active



def _write_gateway_file(path, text):
    data = text.encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    _fsync_path(path)
    return data


def _gateway_bind_mount(source, target):
    return {
        "type": "bind",
        "source": str(source),
        "target": target,
        "read_only": True,
        "bind": {"create_host_path": False},
    }


def build_gateway_overlay_services(
    base,
    root,
    release,
    bind,
    domain,
    webport,
    gitport,
    objport,
    sshport="",
    *,
    tls_mounts,
    platform=None,
    role_meta=None,
    return_document=False,
):
    """Build the Nginx HTTPS gateway service map.

    ``tls_mounts`` selects the TLS bind list. The auto-CA gateway mounts one
    directory at ``/etc/mega-tls``. Custom mode mounts the published certificate
    and key files. This builder does not create ``ca/``.
    """
    root = Path(root)
    release = Path(release)
    services_map = base.get("services") or {}
    web = "megaui-next" in services_map
    if platform is None:
        platform = "linux" if app._effective_network_mode(services_map, "mega2") == "host" else "macos"
    if role_meta is None:
        role_meta = app._effective_role_endpoint_meta(
            base, platform, "megaui" if web else "storage", strict_host=False, omit_unpublished_bridge=False
        )
    host = domain or bind
    sshport = str(sshport).strip()
    entry_ports = ([webport] if web else []) + [gitport, objport] + ([sshport] if sshport else [])

    _saved_secret_map = {
        "rustfs-secret": sm.S3,
        "admin-token": sm.ADMIN,
        "auth-secret": sm.AUTH,
        "collab-token": sm.COLLAB,
        "mail-token": sm.MAIL,
    }

    def secret(name):
        file = root / name
        if not file.exists():
            seed_val = None
            if name in _saved_secret_map and (root / sm.GENERATION_FILE).exists():
                try:
                    cand = sm.saved_values(root, validate_dsns=False).get(_saved_secret_map[name])
                    if isinstance(cand, str) and re.fullmatch("[a-f0-9]{64}", cand):
                        seed_val = cand
                except (sm.Refusal, OSError, ValueError):
                    seed_val = None
            fd, tmp = tempfile.mkstemp(dir=root)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write((seed_val or secrets.token_hex(32)) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(tmp, file)
                except FileExistsError:
                    pass
                else:
                    sm.sync_dir(root)
            finally:
                os.unlink(tmp)
        app.private_source(file)
        value = file.read_text(encoding="utf-8").strip()
        if not re.fullmatch("[a-f0-9]{64}", value):
            raise ValueError(app.ui_text("无效的部署凭据文件 ", "Invalid deployment credential file: ") + name)
        return value

    services = {}

    def env(service, **values):
        services.setdefault(service, {}).setdefault("environment", {}).update(values)

    origin = "https://" + host + ":"
    env(
        "mega2",
        MEGA_HTTP__PUBLIC_BASE_URL=origin + gitport,
        MEGA_LFS__SSH__HTTP_URL=origin + gitport,
        MEGA_GIT__ANONYMOUS_ACCESS="false",
        MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL=origin + objport,
    )
    s3key = secret("rustfs-secret")
    env("rustfs", RUSTFS_SECRET_KEY=s3key, RUSTFS_CONSOLE_ENABLE="false")
    env("rustfs-init", RUSTFS_SECRET_KEY=s3key)
    services["rustfs-init"]["entrypoint"] = [
        "/bin/sh",
        "-ec",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs "$$RUSTFS_SECRET_KEY" && '
        '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
    ]
    inputs = {"rustfs-secret": str(root / "rustfs-secret")}
    env("mega2", MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY="$${file:/run/secrets/rustfs-secret}")
    if web:
        admin_token = secret("admin-token")
        inputs["admin-token"] = str(root / "admin-token")
        env("mega2", MEGA_OAUTH__INTERNAL_ADMIN_TOKEN="$${file:/run/secrets/admin-token}")
        env("megaui-next", MEGA2_INTERNAL_ADMIN_BEARER=admin_token)
        env(
            "megaui-next",
            APP_BASE_URL=origin + webport,
            BETTER_AUTH_URL=origin + webport,
            BETTER_AUTH_TRUSTED_ORIGINS=origin + webport,
            BETTER_AUTH_SECRET=secret("auth-secret"),
            MEGA_COLLAB_BROWSER_URL="/collab",
            MEGA_COLLAB_INTERNAL_TOKEN=secret("collab-token"),
            MEGA2_INTERNAL_MAIL_BEARER=secret("mail-token"),
            S3_ACCESS_KEY_SECRET=s3key,
            S3_PUBLIC_URL=origin + objport + "/mega2",
            MEGA2_OCI_PUBLIC_URL=origin + gitport,
        )
        internal_web = app.env_of(base["services"]["mega2"])["MEGA_OAUTH__WEBSITE_API_BASE_URL"]
        env(
            "megaui-collab",
            MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED="0",
            MEGA_COLLAB_INTERNAL_TOKEN=secret("collab-token"),
            MEGA_COLLAB_AUTHZ_URL=internal_web.rstrip("/") + "/api/internal/collab/access",
        )
        env(
            "mega2",
            MEGA_OAUTH__ALLOWED_CORS_ORIGINS=origin + webport,
            MEGA_CEDAR__ENFORCEMENT="enforce",
        )
    else:
        secret("push-token")
        profile = release / "config.gateway.toml"
        _write_gateway_file(
            profile,
            '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n',
        )
        env("mega2", MEGA_PROFILE="gateway", MEGA_GIT__PUSH_AUTH="token")
        inputs.update({"config.gateway.toml": str(profile), "mega2-push-token": str(root / "push-token")})

    nonce = secrets.token_hex(16)
    private = {}
    for key in ("mega2-config", "mega2-secrets"):
        private[key] = {"external": True, "name": key + "-" + nonce}
    for name in ("mega2", *app.UPGRADE_SERVICES[1:]):
        if name not in services_map:
            continue
        if name != "mega2":
            env(name, **services["mega2"]["environment"])
        services[name].update(
            user="10001:10001",
            volumes=[
                {"type": "volume", "source": key, "target": target, "read_only": True, "volume": {"nocopy": True}}
                for key, target in (("mega2-config", app.CONFIG_DIR), ("mega2-secrets", app.SECRET_DIR))
            ],
        )

    linux = platform == "linux"
    if linux:
        def _host_upstream(role, fallback_port):
            port, ip, _ = role_meta.get(role, (fallback_port, "127.0.0.1", False))
            host_ip = "127.0.0.1" if ip in ("", "0.0.0.0", "::") else str(ip)
            return f"{host_ip}:{port}"
        upstream = {
            "git": _host_upstream("mega2", "8000"),
            "s3": _host_upstream("rustfs", "9000"),
        }
        if web:
            upstream.update(
                web=_host_upstream("web", "7001"),
                ws=_host_upstream("collab", "7002"),
            )
    else:
        m2_tgt = app._mega2_http_target_port(services_map["mega2"], is_host=False)
        rfs_tgt = app._role_target_port(services_map.get("rustfs") or {}, "rustfs") or "9000"
        upstream = {"git": f"mega2:{m2_tgt}", "s3": f"rustfs:{rfs_tgt}"}
        if web:
            web_tgt = app._role_target_port(services_map["megaui-next"], "web") or "7001"
            ws_tgt = app._role_target_port(services_map["megaui-collab"], "collab") or "7002"
            upstream.update(web=f"megaui-next:{web_tgt}", ws=f"megaui-collab:{ws_tgt}")
    common = """
    ssl_certificate /etc/mega-tls/server.crt;
    ssl_certificate_key /etc/mega-tls/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    server_tokens off;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    client_max_body_size 0;
    proxy_request_buffering off;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    access_log off;
    proxy_hide_header X-Mega-Upstream;
    add_header X-Mega-Upstream $mega_probe_result always;
"""
    blocks = []

    def server(port, locations):
        address = bind + ":" + port if linux else port
        blocks.append(
            "server {\n    listen "
            + address
            + " ssl;\n    server_name "
            + host
            + ";\n"
            + common
            + "    if ($host != "
            + host.lower()
            + ") { return 421; }\n"
            + locations
            + "\n}\n"
        )

    if web:
        server(
            webport,
            """
    location ~* ^/api/internal(?:/|$) { return 404; }
    location ~ ^/collab/?$ {
        if ($http_upgrade !~* ^websocket$) { return 426; }
        rewrite ^ / break;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection upgrade;
        proxy_set_header Host $http_host;
        proxy_pass http://"""
            + upstream["ws"]
            + """;
    }
    location / { proxy_pass http://"""
            + upstream["web"]
            + "; }",
        )
    server(gitport, "    location / { proxy_pass http://" + upstream["git"] + "; }")
    server(
        objport,
        '    proxy_set_header Cookie "";\n'
        "    location = /_mega_gateway_health { proxy_pass http://"
        + upstream["s3"]
        + "/health; }\n"
        "    location ^~ /mega2/ { proxy_pass http://"
        + upstream["s3"]
        + "; }\n"
        "    location / { return 404; }",
    )
    conf = release / "default.conf"
    # Only expose a per-request observation, never an upstream address.
    # A nonempty upstream address includes attempted connections and retries.
    observation = """
map $upstream_addr $mega_upstream_seen {
    "" 0;
    default 1;
}
map $http_x_mega_probe $mega_probe_result {
    default "";
    "~^[0-9a-f]{32}$" "$http_x_mega_probe:$mega_upstream_seen";
}
"""
    _write_gateway_file(conf, observation + "\n".join(blocks))
    volumes = [_gateway_bind_mount(conf, "/etc/nginx/conf.d/default.conf")]
    volumes.extend(tls_mounts)
    labels = {
        "ai.gitmega.deploy-local.gateway": "1",
        "ai.gitmega.bind": bind,
        "ai.gitmega.domain": domain,
        "ai.gitmega.web-port": webport,
        "ai.gitmega.git-port": gitport,
        "ai.gitmega.object-port": objport,
    }
    if sshport:
        m2_svc = services_map["mega2"]
        cg = app._import_compose_gen()
        eff_argv = cg._effective_mega2_argv(m2_svc.get("command"), m2_svc.get("entrypoint"))
        m2_bindings, _ = cg._parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
        ssh_binding = next((b for b in m2_bindings if b[0] == "ports.mega2_ssh"), None)
        if ssh_binding is not None:
            ssh_host = "127.0.0.1" if str(ssh_binding[2]) in ("", "0.0.0.0", "::") else str(ssh_binding[2])
            internal_ssh = str(ssh_binding[3])
        else:
            ssh_host = "127.0.0.1"
            internal_ssh = app.command_ssh_port(m2_svc) or "2222"
        upstream_ssh = f"{ssh_host}:{internal_ssh}" if linux else f"mega2:{internal_ssh}"
        listen_ssh = (bind + ":" + sshport) if linux else sshport
        nginx_conf = release / "nginx.conf"
        _write_gateway_file(
            nginx_conf,
            "user  nginx;\n"
            "worker_processes  auto;\n"
            "error_log  /var/log/nginx/error.log notice;\n"
            "pid        /var/run/nginx.pid;\n\n"
            "events {\n"
            "    worker_connections  1024;\n"
            "}\n\n"
            "http {\n"
            "    include       /etc/nginx/mime.types;\n"
            "    default_type  application/octet-stream;\n"
            "    sendfile      on;\n"
            "    keepalive_timeout  65;\n"
            "    include /etc/nginx/conf.d/*.conf;\n"
            "}\n\n"
            "stream {\n"
            "    server {\n"
            f"        listen {listen_ssh};\n"
            f"        proxy_pass {upstream_ssh};\n"
            "        proxy_connect_timeout 10s;\n"
            "        proxy_timeout 3600s;\n"
            "    }\n"
            "}\n",
        )
        volumes.append(_gateway_bind_mount(nginx_conf, "/etc/nginx/nginx.conf"))
        labels["ai.gitmega.ssh-port"] = sshport
    nginx = {
        "image": app.gateway_defaults(base)["GATEWAY_IMAGE"],
        "volumes": volumes,
        "restart": "unless-stopped",
        "labels": labels,
    }
    if linux:
        nginx["network_mode"] = "host"
    else:
        nginx["ports"] = [bind + ":" + p + ":" + p for p in entry_ports]
    services["nginx"] = nginx
    sm.sync_dir(release)
    sm.sync_dir(root)
    if return_document:
        return {"services": services, "volumes": private, "x-mega2-private": inputs}
    return services


def custom_gateway_overlay(
    config,
    dest,
    state,
    bind,
    domain,
    webport,
    gitport,
    objport,
    sshport="",
    *,
    cert_file,
    key_file,
    ca_file=None,
    expected_digests=None,
    expected_cert_sha256=None,
    expected_key_sha256=None,
    expected_ca_sha256=None,
    defer_finalize=False,
    durable_dest=None,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Render the Nginx HTTPS gateway overlay for tls.mode=custom without creating ca/."""
    config_path = _require_nonempty_path(config)
    dest_path_in = _require_nonempty_path(dest)
    # Reject a relative destination before any gateway directory, secret, or
    # ownership record is created. Canonicalization after that point is too late.
    if not dest_path_in.is_absolute():
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    root = _require_real_gateway_dir(state, create=False)
    if os.path.lexists(root / "tls-releases"):
        _require_real_releases_dir(root, create=False)
    if (root / "tls").is_symlink():
        raise sm.Refusal("TLS_FILE_UNREADABLE")
    # Supplied originals must live outside the directory that activation swaps
    # to prev-*, otherwise renewal would move and then delete the inputs.
    live_tls_dir = root / "tls"
    for supplied in (cert_file, key_file, ca_file):
        candidate = _nonempty_path_or_none(supplied)
        if candidate is None:
            continue
        try:
            resolved_input = Path(candidate).resolve()
        except OSError:
            continue
        if _is_within_dir(resolved_input, live_tls_dir):
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "supplied TLS material must not live inside the active TLS directory",
            )
    if defer_finalize:
        durable_path_in = _require_nonempty_path(durable_dest)
    elif durable_dest is not None:
        durable_path_in = _require_nonempty_path(durable_dest)
    else:
        durable_path_in = None
    if durable_path_in is not None:
        if not durable_path_in.is_absolute():
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        if _paths_alias(durable_path_in, dest_path_in):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        durable_path_in = _resolve_gateway_member_path(
            durable_path_in, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE", allow_home_symlink=True
        )
    input_paths = (
        config_path,
        _nonempty_path_or_none(cert_file),
        _nonempty_path_or_none(key_file),
        _nonempty_path_or_none(ca_file),
    )
    _reject_output_input_aliases((dest_path_in, durable_path_in), input_paths)
    input_inodes = _capture_input_inodes(input_paths)
    if install_lock is not None:
        raw_lock = _require_nonempty_path(install_lock)
    elif defer_finalize:
        raw_lock = root.parent / "install.lock"
    else:
        raw_lock = None
    if raw_lock is not None:
        resolved_install_lock = _resolve_gateway_member_path(
            raw_lock, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
    else:
        resolved_install_lock = None

    app.validate_address(bind, domain)
    os.umask(0o077)
    base = json.loads(config_path.read_text(encoding="utf-8"))
    services_map = base.get("services") or {}
    platform = "linux" if app._effective_network_mode(services_map, "mega2") == "host" else "macos"
    web = "megaui-next" in services_map
    role_meta = app._effective_role_endpoint_meta(
        base, platform, "megaui" if web else "storage", strict_host=False, omit_unpublished_bridge=False
    )
    sshport = str(sshport).strip()
    entry_ports = ([webport] if web else []) + [gitport, objport] + ([sshport] if sshport else [])
    if (
        len(set(entry_ports)) != len(entry_ports)
        or not all(str(p).isdecimal() and 1024 <= int(p) <= 65535 for p in entry_ports)
    ):
        raise ValueError("External ports must be valid and distinct.")

    expected_preflight_digests = _resolve_expected_preflight_digests(
        ca_file=ca_file,
        expected_digests=expected_digests,
        expected_cert_sha256=expected_cert_sha256,
        expected_key_sha256=expected_key_sha256,
        expected_ca_sha256=expected_ca_sha256,
    )
    preflight = custom_preflight(
        cert_file,
        key_file,
        bind,
        domain=domain or None,
        ca_file=ca_file,
        stage_parent=root if (root.is_dir() and not root.is_symlink()) else None,
    )
    try:
        if expected_preflight_digests is not None and preflight.get("staged_digests") != expected_preflight_digests:
            raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
        with _tls_operation_locks(
            root, install_lock=resolved_install_lock, in_install_lock=in_install_lock, install_lock_fd=install_lock_fd
        ):
            _recover_pending_tls_activation_unlocked(root)
            tls_dir = root / "tls"
            pre_exists = os.path.lexists(tls_dir)
            prior_tls = _tls_snapshot(tls_dir)
            if pre_exists and prior_tls is None:
                raise sm.Refusal("TLS_FILE_UNREADABLE", "Refusing unowned or incomplete prior tls/ directory.")
            dest_path = dest_path_in
            durable_path = durable_path_in
            _reject_output_input_aliases((dest_path, durable_path), input_paths, input_inodes=input_inodes)
            if durable_path is not None and _paths_alias(durable_path, dest_path):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
            prior_dest = None
            prior_mode = None
            prior_overlay_releases = []
            if dest_path.is_file() and not dest_path.is_symlink():
                prior_dest = dest_path.read_bytes()
                prior_mode = stat.S_IMODE(dest_path.stat().st_mode)
                prior_overlay_releases = _overlay_release_dirs(root, dest_path)

            prior_durable = None
            prior_durable_mode = None
            if durable_path is not None:
                if durable_path.is_symlink():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                if durable_path.exists() and not durable_path.is_file():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                if durable_path.is_file():
                    prior_durable = durable_path.read_bytes()
                    prior_durable_mode = stat.S_IMODE(durable_path.stat().st_mode)
                for src in _overlay_release_dirs(root, durable_path):
                    if src not in prior_overlay_releases:
                        prior_overlay_releases.append(src)
            if prior_overlay_releases:
                _load_committed_state(root)
            if os.path.lexists(root / "tls-releases"):
                _require_real_releases_dir(root, create=False)

            published = write_tls_release(
                root,
                preflight,
                expected_digests=preflight["staged_digests"],
                keep_staging_marker=True,
            )
            _release_staged_dir(preflight.get("staged_dir"))
            release = None
            overlay_tmp = None
            activated = False
            dest_replaced = False
            pending_path = root / _PENDING_ACTIVATION_NAME
            pending_written = False
            incoming_stage = None
            incoming_lock_fd = None
            pre_exists = False
            previous_dir = None
            prior_tls_digests = None
            failed_dir = None
            pending_record = None

            try:
                release = Path(tempfile.mkdtemp(prefix="gateway-", dir=root))
                tls_mounts = [
                    _gateway_bind_mount(published["cert_file"], "/etc/mega-tls/server.crt"),
                    _gateway_bind_mount(published["key_file"], "/etc/mega-tls/key.pem"),
                ]
                overlay_doc = build_gateway_overlay_services(
                    base,
                    root,
                    release,
                    bind,
                    domain,
                    webport,
                    gitport,
                    objport,
                    sshport,
                    tls_mounts=tls_mounts,
                    platform=platform,
                    role_meta=role_meta,
                    return_document=True,
                )
                expected_gateway_digests = _dir_digests(release)
                if not expected_gateway_digests or "default.conf" not in expected_gateway_digests:
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                expected_push_token_sha256 = None
                if "config.gateway.toml" in expected_gateway_digests:
                    push_token_path = _require_regular_file(root / "push-token", "TLS_FILE_UNREADABLE")
                    expected_push_token_sha256 = hashlib.sha256(
                        _read_regular_file_checked(push_token_path)
                    ).hexdigest()

                overlay_bytes = (json.dumps(overlay_doc, indent=2) + "\n").encode("utf-8")
                overlay_tmp = _stage_sibling_file(dest_path, overlay_bytes)

                incoming_stage = Path(tempfile.mkdtemp(prefix=".tls-next-", dir=root))
                _fchmod_real_dir(incoming_stage, 0o700)
                incoming_lock_fd = _acquire_staging_dir_lock(incoming_stage)
                _write_staging_marker(incoming_stage)
                expected_tls_digests = {}
                for field, name in _TARGETS.items():
                    source = published.get(field)
                    if not source:
                        continue
                    data = _copy_staged_file(source, incoming_stage / name, 0o600 if field == "key_file" else 0o644)
                    expected_tls_digests[name] = hashlib.sha256(data).hexdigest()
                if expected_tls_digests != preflight["staged_digests"]:
                    raise sm.Refusal("TLS_PREFLIGHT_MISMATCH")
                _fsync_path(incoming_stage)

                tls_dir = root / "tls"
                pre_exists = tls_dir.exists() or tls_dir.is_symlink()
                if pre_exists and prior_tls is None:
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                prior_tls_digests = (
                    {name: hashlib.sha256(data).hexdigest() for name, (data, _m) in prior_tls.items()}
                    if pre_exists
                    else None
                )
                releases_dir = _require_real_releases_dir(root, create=False, require_exists=True)
                previous_dir = (
                    releases_dir / ("prev-" + secrets.token_hex(8))
                    if pre_exists
                    else None
                )
                failed_dir = root / (".tls-failed-" + secrets.token_hex(8))
                pending_record = {
                    "version": _PENDING_ACTIVATION_VERSION,
                    "tx_id": secrets.token_hex(16),
                    "phase": "activating",
                    "pre_exists": pre_exists,
                    "defer_finalize": bool(defer_finalize),
                    "dest_path": str(dest_path),
                    "durable_dest_path": str(durable_path) if durable_path is not None else None,
                    "release_id": Path(published["release_dir"]).name,
                    "new_overlay_sha256": hashlib.sha256(overlay_bytes).hexdigest(),
                    "expected_tls_digests": expected_tls_digests,
                    "expected_gateway_digests": expected_gateway_digests,
                    "expected_push_token_sha256": expected_push_token_sha256,
                    "tls_dir": str(tls_dir),
                    "previous_dir": str(previous_dir) if previous_dir is not None else None,
                    "prior_tls_digests": prior_tls_digests,
                    "prior_dest_exists": prior_dest is not None,
                    "prior_dest_b64": base64.b64encode(prior_dest).decode("ascii") if prior_dest is not None else None,
                    "prior_dest_sha256": hashlib.sha256(prior_dest).hexdigest() if prior_dest is not None else None,
                    "prior_dest_mode": prior_mode if prior_dest is not None else None,
                    "prior_durable_exists": prior_durable is not None,
                    "prior_durable_b64": base64.b64encode(prior_durable).decode("ascii") if prior_durable is not None else None,
                    "prior_durable_sha256": hashlib.sha256(prior_durable).hexdigest() if prior_durable is not None else None,
                    "prior_durable_mode": prior_durable_mode if prior_durable is not None else None,
                    "expected_durable_release_id": (
                        Path(published["release_dir"]).name if (defer_finalize and durable_path is not None) else None
                    ),
                    "expected_durable_gateway_dir": str(release) if (defer_finalize and durable_path is not None) else None,
                    "incoming_dir": str(incoming_stage),
                    "failed_dir": str(failed_dir),
                    "overlay_tmp": str(overlay_tmp),
                    "release_dir": str(published["release_dir"]),
                    "gateway_release_dir": str(release),
                    "install_lock": str(resolved_install_lock) if resolved_install_lock is not None else None,
                }
                _validate_pending_record(root, pending_record)
                _write_json_atomic(pending_path, pending_record)
                pending_written = True
                _unlink_staging_marker(incoming_stage)
                _fsync_path(incoming_stage)
                _unlink_staging_marker(published["release_dir"])
                _fsync_path(published["release_dir"])

                activate_tls_release(
                    root,
                    published,
                    _pending_record=pending_record,
                    _pre_incoming=incoming_stage,
                )
                incoming_stage = None
                if incoming_lock_fd is not None:
                    os.close(incoming_lock_fd)
                    incoming_lock_fd = None
                activated = True
                _reject_output_input_aliases((dest_path, durable_path), input_paths, input_inodes=input_inodes)
                if durable_path is not None and _paths_alias(durable_path, dest_path):
                    raise sm.Refusal("TLS_ARGUMENT_INVALID")
                os.replace(overlay_tmp, dest_path)
                overlay_tmp = None
                dest_replaced = True
                os.chmod(dest_path, 0o600)
                _fsync_path(dest_path)
                if dest_path.parent.exists():
                    _fsync_path(dest_path.parent)
                if prior_overlay_releases:
                    committed = _load_committed_state(root)
                    committed["replaced_sources"] = [
                        src for src in prior_overlay_releases if src != str(Path(published["release_dir"]).resolve())
                    ]
                    _write_json_atomic(root / _COMMITTED_STATE_NAME, committed)
                if pending_written and not defer_finalize:
                    _record_completed_backup(root, previous_dir, expected_digests=prior_tls_digests)
                    pending_path.unlink()
                    _fsync_path(root)
                    pending_written = False
                # Prune only after a successful gateway start. Overlay write is not
                # the commit point: a later apply_stack failure restores the previous
                # overlay, which still mounts the prior tls-releases generation.
            except BaseException:
                if incoming_stage is not None and incoming_stage.exists():
                    shutil.rmtree(incoming_stage, ignore_errors=True)
                if incoming_lock_fd is not None:
                    try:
                        os.close(incoming_lock_fd)
                    except OSError:
                        pass
                if overlay_tmp is not None and overlay_tmp.exists():
                    try:
                        overlay_tmp.unlink()
                    except OSError:
                        pass
                if pending_written:
                    rb_record = dict(pending_record)
                    rb_record["phase"] = "rolling_back"
                    _write_json_atomic(pending_path, rb_record)
                rollback_err = None
                prior_dest_sha = hashlib.sha256(prior_dest).hexdigest() if prior_dest is not None else None
                if dest_replaced:
                    try:
                        _restore_destination(dest_path, prior_dest, prior_mode)
                        if prior_dest is not None:
                            if not dest_path.is_file() or hashlib.sha256(dest_path.read_bytes()).hexdigest() != prior_dest_sha:
                                raise sm.Refusal("TLS_RECOVERY_FAILED")
                            _fsync_path(dest_path)
                        elif dest_path.exists() or dest_path.is_symlink():
                            raise sm.Refusal("TLS_RECOVERY_FAILED")
                        if dest_path.parent.exists():
                            _fsync_path(dest_path.parent)
                    except BaseException as exc:
                        rollback_err = exc
                tls_needs_restore = activated or (
                    pending_written
                    and (
                        (previous_dir is not None and (previous_dir.exists() or previous_dir.is_symlink()))
                        or (pre_exists and _dir_digests(tls_dir) != prior_tls_digests)
                        or (not pre_exists and (tls_dir.exists() or tls_dir.is_symlink()))
                    )
                )
                if tls_needs_restore:
                    try:
                        if pre_exists:
                            if previous_dir is not None and (previous_dir.exists() or previous_dir.is_symlink()):
                                _restore_previous_dir_atomic(
                                    root, tls_dir, previous_dir, prior_tls_digests, failed_dir=failed_dir
                                )
                            else:
                                _restore_tls_snapshot(tls_dir, prior_tls, failed_dir=failed_dir)
                                _repair_and_verify_restored_tls_dir(tls_dir, prior_tls_digests)
                        else:
                            _restore_tls_snapshot(tls_dir, None, failed_dir=failed_dir)
                            if tls_dir.exists() or tls_dir.is_symlink():
                                raise sm.Refusal("TLS_RECOVERY_FAILED")
                    except BaseException as exc:
                        if rollback_err is None:
                            rollback_err = exc
                if rollback_err is not None:
                    # Keep pending_path (phase="rolling_back") and candidate refs so restart recovery finishes rollback.
                    raise rollback_err
                if pending_written:
                    pending_path.unlink()
                    _fsync_path(root)
                    pending_written = False
                ref_target = durable_path if (defer_finalize and durable_path is not None) else dest_path
                try:
                    referenced = _overlay_source_paths(ref_target, strict=True)
                except sm.Refusal:
                    referenced = None
                if referenced is not None:
                    expected_tls_cleanup = None
                    expected_gateway_cleanup = None
                    if pending_record is not None:
                        expected_tls_cleanup = pending_record.get("expected_tls_digests")
                        expected_gateway_cleanup = pending_record.get("expected_gateway_digests")
                    if expected_tls_cleanup is None:
                        expected_tls_cleanup = published.get("digests")
                    if release is not None and isinstance(expected_gateway_cleanup, dict):
                        _remove_candidate_if_unchanged(release, expected_gateway_cleanup, referenced)
                    elif release is not None and pending_record is None:
                        # Early failure before the journal recorded gateway digests.
                        _remove_unreferenced_tree(release, referenced)
                    _remove_candidate_if_unchanged(published["release_dir"], expected_tls_cleanup, referenced)
                raise
    finally:
        _release_staged_dir(preflight.get("staged_dir"))
    result = {
        "mode": "custom",
        "chain": preflight["chain"],
        "published": published,
        "dest": str(dest),
        "tx_id": pending_record["tx_id"],
        "fingerprint_sha256": preflight.get("fingerprint_sha256", ""),
        "not_before": preflight.get("not_before", ""),
        "not_after": preflight.get("not_after", ""),
        "tls_created": bool(not pre_exists),
        "gateway_release_dir": str(release) if release is not None else "",
    }
    if not pre_exists:
        result["tls_dir_real"] = str(tls_dir.resolve())
        result["tls_digests"] = dict(expected_tls_digests)
    if preflight.get("ca_fingerprint_sha256"):
        result["ca_fingerprint_sha256"] = preflight["ca_fingerprint_sha256"]
    return result


# ---------------------------------------------------------------------------
# DL-86: private CA directory lifecycle (ca/key.pem 0600, 398-day gate,
# 397-day leaf, ca/ca.key conflict, --dry-run read-only validation).
# ---------------------------------------------------------------------------

CA_MIN_DAYS = 398
LEAF_DAYS = 397
CA_DIR_NAME = "ca"
TLS_DIR_NAME = "tls"
CA_CERT_NAME = "ca.crt"
CA_KEY_NAME = "key.pem"
CA_CONFLICT_NAME = "ca.key"
LEAF_CERT_NAME = "server.crt"
LEAF_KEY_NAME = "key.pem"
CA_VALIDITY_DAYS = 3650
_ALLOWED_TLS_DIR_NAMES = {LEAF_CERT_NAME, LEAF_KEY_NAME, CA_CERT_NAME}
_NOT_AFTER_RE = re.compile(r"^([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}:\d{2}:\d{2})\s+(\d{4})\s+GMT$")
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _write_private_text(path, text, mode=0o600):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _write_fd_at(dir_fd, name, data, mode):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(name, flags, mode, dir_fd=dir_fd)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _fsync_dir_fd(dir_fd):
    os.fsync(dir_fd)


def _validate_root_arg(root):
    """Resolve root ancestors, then refuse symlinks and filesystem roots."""
    if root is None or isinstance(root, bool):
        raise sm.Refusal("TLS_ROOT_REQUIRED")
    if isinstance(root, os.PathLike):
        raw_in = os.fspath(root)
    elif isinstance(root, str):
        raw_in = root
    else:
        raise sm.Refusal("TLS_ROOT_REQUIRED")
    if not isinstance(raw_in, str) or not raw_in.strip():
        raise sm.Refusal("TLS_ROOT_REQUIRED")
    raw = schema._expand_user_path(raw_in)
    try:
        schema._reject_control(None, raw)
        schema._validate_utf8_string(None, raw)
        absp = Path(schema._safe_abspath(raw))
    except schema.ConfigError:
        raise sm.Refusal("TLS_ROOT_INVALID") from None
    if str(absp) in ("/", "//") or absp.parent == absp or absp == Path(absp.anchor):
        raise sm.Refusal("TLS_ROOT_INVALID")
    cg = app._import_compose_gen()
    sec_anc = next((c for c in reversed((absp, *absp.parents)) if cg._is_secrets_dir_name(str(c))), None)
    if sec_anc is not None:
        dep_root = sec_anc.parent
        try:
            dep_phys = Path(cg._canonical_physical_path(str(dep_root)))
        except OSError as exc:
            raise schema.ConfigError("UNSAFE_PATH", "Refusing to access state through a symlink.") from exc
        cur_phys = dep_phys
        for part in absp.relative_to(dep_root).parts:
            cur_phys = cur_phys / part
            if cur_phys.is_symlink():
                raise schema.ConfigError("UNSAFE_PATH", "Refusing to access state through a symlink.")
            if os.path.lexists(cur_phys) and not stat.S_ISDIR(os.lstat(cur_phys).st_mode):
                raise sm.Refusal("TLS_ROOT_INVALID")
        root_path = cur_phys
    else:
        path = Path(raw)
        if not path.is_absolute():
            path = absp
        try:
            resolved_parent = path.parent.resolve()
        except OSError as exc:
            raise schema.ConfigError("UNSAFE_PATH", "Refusing to access state through a symlink.") from exc
        root_path = resolved_parent / path.name
    try:
        norm_root = Path(schema._safe_abspath(str(root_path)))
    except schema.ConfigError:
        raise sm.Refusal("TLS_ROOT_INVALID") from None
    if str(norm_root) in ("/", "//") or norm_root.parent == norm_root or norm_root == Path(norm_root.anchor):
        raise sm.Refusal("TLS_ROOT_INVALID")
    if root_path.is_symlink():
        raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked project directory.")
    if os.path.lexists(root_path):
        st = os.lstat(root_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise sm.Refusal("TLS_ROOT_INVALID")
    return schema._assert_no_symlink_path(root_path)


def _validate_bind_and_domain(bind_ip, domain, require_san=False):
    bind_str = None
    if bind_ip is not None and str(bind_ip) != "":
        try:
            bind_str = str(ip_address(str(bind_ip)))
        except ValueError:
            raise sm.Refusal("TLS_BIND_ADDRESS_INVALID") from None
    domain_str = None
    if domain is not None and str(domain) != "":
        dom = str(domain).rstrip(".")
        if (
            not dom
            or len(dom) > 253
            or re.fullmatch(r"[0-9.]+", dom)
            or not all(_DNS_LABEL_RE.fullmatch(label) for label in dom.split("."))
        ):
            raise sm.Refusal("TLS_DOMAIN_INVALID")
        domain_str = dom
    if require_san and not bind_str and not domain_str:
        raise sm.Refusal("TLS_BIND_ADDRESS_INVALID")
    return bind_str, domain_str


def _parse_openssl_gmt_timestamp(raw, code):
    match = _NOT_AFTER_RE.match(str(raw or "").strip())
    if not match:
        raise sm.Refusal(code)
    month, day, clock, year = match.groups()
    try:
        return datetime.strptime(
            "%s %s %s %s" % (month, day, clock, year), "%b %d %H:%M:%S %Y"
        ).replace(tzinfo=timezone.utc)
    except ValueError:
        raise sm.Refusal(code) from None


def ca_remaining_days(cert_path):
    """Whole days until the CA certificate expires (UTC)."""
    out = _openssl("TLS_CA_INVALID", "x509", "-in", str(cert_path), "-noout", "-enddate").decode(
        "utf-8", errors="replace"
    )
    raw = None
    for line in out.splitlines():
        if line.startswith("notAfter="):
            raw = line.split("=", 1)[1].strip()
            break
    expiry = _parse_openssl_gmt_timestamp(raw, "TLS_CA_INVALID")
    remaining = expiry - datetime.now(timezone.utc)
    return int(remaining.total_seconds() // 86400)


def _assert_ca_key_mode(key_path):
    st = os.lstat(key_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise sm.Refusal("TLS_CA_INVALID")
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o600:
        abs_key = str(Path(key_path).resolve())
        raise sm.Refusal(
            "TLS_CA_KEY_PERMISSIONS",
            "%s is mode %04o; require 0600. The key may have been exposed. "
            "After checking for exposure, run chmod 600 %s, or rotate the CA."
            % (abs_key, mode, abs_key),
        )


def _ca_dir_entries(ca_dir):
    if not os.path.lexists(ca_dir):
        return []
    try:
        return sorted(ca_dir.iterdir())
    except OSError as exc:
        raise sm.Refusal("TLS_CA_INVALID") from exc


def _assert_ca_absent_ready(ca_dir):
    """Shared dry-run/live check: an absent CA may occupy only an empty 0700 directory."""
    if not os.path.lexists(ca_dir):
        return
    entries = _ca_dir_entries(ca_dir)
    if entries:
        raise sm.Refusal("TLS_CA_INVALID")


def check_auto_ca_conflict(root):
    """Read-only pre-lock check for conflicting ca/ca.key before any state or lock mutation."""
    root_path = _validate_root_arg(root)
    if os.path.lexists(root_path):
        ca_dir = root_path / CA_DIR_NAME
        schema._assert_no_symlink_path(ca_dir)
        if os.path.lexists(ca_dir / CA_CONFLICT_NAME):
            raise sm.Refusal("TLS_CA_KEY_CONFLICT")
    return {"status": "ok"}


def _validate_ca_dir_and_state(root_path):
    ca_dir = root_path / CA_DIR_NAME
    conflict_path = ca_dir / CA_CONFLICT_NAME
    if os.path.lexists(conflict_path):
        raise sm.Refusal("TLS_CA_KEY_CONFLICT")
    schema._assert_no_symlink_path(ca_dir)
    if os.path.lexists(ca_dir):
        ca_st = os.lstat(ca_dir)
        if stat.S_ISLNK(ca_st.st_mode):
            raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked CA directory.")
        if not stat.S_ISDIR(ca_st.st_mode):
            raise sm.Refusal("TLS_CA_INVALID")
        if stat.S_IMODE(ca_st.st_mode) != 0o700:
            raise sm.Refusal("TLS_CA_DIR_PERMISSIONS")
    ca_cert = ca_dir / CA_CERT_NAME
    ca_key = ca_dir / CA_KEY_NAME
    has_cert = os.path.lexists(ca_cert)
    has_key = os.path.lexists(ca_key)
    if has_cert != has_key:
        raise sm.Refusal("TLS_CA_INCOMPLETE")
    if not has_cert:
        _assert_ca_absent_ready(ca_dir)
        return "absent"
    schema._assert_no_symlink_path(ca_cert)
    schema._assert_no_symlink_path(ca_key)
    cert_st = os.lstat(ca_cert)
    if stat.S_ISLNK(cert_st.st_mode) or not stat.S_ISREG(cert_st.st_mode):
        raise sm.Refusal("TLS_CA_INVALID")
    _assert_ca_key_mode(ca_key)
    return "present"


def _validate_ca_cert_constraints(ca_cert):
    text = _openssl("TLS_CA_INVALID", "x509", "-in", str(ca_cert), "-noout", "-text").decode(
        "utf-8", errors="replace"
    )
    lines = text.splitlines()
    version_v3 = False
    in_extensions = False
    basic_constraints_values = []
    key_usage_values = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not in_extensions:
            if stripped.startswith("Version:") and "3 (0x2)" in stripped:
                version_v3 = True
            elif line == "        X509v3 extensions:":
                in_extensions = True
            idx += 1
            continue
        if line and not line.startswith("        "):
            break
        if line.startswith("            X509v3 Basic Constraints:"):
            val_lines = []
            idx += 1
            while idx < len(lines) and lines[idx].startswith("                "):
                val_lines.append(lines[idx].strip())
                idx += 1
            basic_constraints_values.append(",".join(val_lines))
            continue
        if line.startswith("            X509v3 Key Usage:"):
            val_lines = []
            idx += 1
            while idx < len(lines) and lines[idx].startswith("                "):
                val_lines.append(lines[idx].strip())
                idx += 1
            key_usage_values.append(",".join(val_lines))
            continue
        idx += 1

    if not version_v3 or len(basic_constraints_values) != 1:
        raise sm.Refusal(
            "TLS_CA_INVALID",
            "CA certificate must be X.509v3 with Basic Constraints CA:TRUE.",
        )
    bc_tokens = {tok.strip() for tok in basic_constraints_values[0].split(",") if tok.strip()}
    if "CA:TRUE" not in bc_tokens or "CA:FALSE" in bc_tokens:
        raise sm.Refusal(
            "TLS_CA_INVALID",
            "CA certificate Basic Constraints must assert CA:TRUE.",
        )
    if key_usage_values:
        if len(key_usage_values) != 1:
            raise sm.Refusal("TLS_CA_INVALID", "CA certificate contains duplicate Key Usage extensions.")
        ku_tokens = {tok.strip() for tok in key_usage_values[0].split(",") if tok.strip()}
        if "Certificate Sign" not in ku_tokens and "keyCertSign" not in ku_tokens:
            raise sm.Refusal(
                "TLS_CA_INVALID",
                "CA certificate Key Usage must permit Certificate Sign (keyCertSign).",
            )


def _validate_existing_ca_crypto(ca_cert, ca_key, stderr=None):
    public = _openssl("TLS_CA_INVALID", "x509", "-in", str(ca_cert), "-noout", "-pubkey")
    derived = _openssl("TLS_CA_INVALID", "pkey", "-in", str(ca_key), "-passin", "pass:", "-pubout")
    if not public or public != derived:
        raise sm.Refusal("TLS_CA_KEY_MISMATCH")
    _validate_ca_cert_constraints(ca_cert)
    dates_out = _openssl("TLS_CA_INVALID", "x509", "-in", str(ca_cert), "-noout", "-dates").decode(
        "utf-8", errors="replace"
    )
    not_before_raw = None
    not_after_raw = None
    for line in dates_out.splitlines():
        if line.startswith("notBefore="):
            not_before_raw = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            not_after_raw = line.split("=", 1)[1].strip()
    not_before = _parse_openssl_gmt_timestamp(not_before_raw, "TLS_CA_INVALID")
    _parse_openssl_gmt_timestamp(not_after_raw, "TLS_CA_INVALID")
    now = datetime.now(timezone.utc)
    if not_before > now:
        raise sm.Refusal("TLS_CA_INVALID", "CA certificate is not yet valid.")
    remaining = ca_remaining_days(ca_cert)
    if remaining < CA_MIN_DAYS:
        err_stream = sys.stderr if stderr is None else stderr
        err_stream.write(json.dumps({
            "warning": {
                "code": "TLS_CA_EXPIRY_WARNING",
                "remaining_days": remaining,
                "required_days": CA_MIN_DAYS,
                "ca_file": str(ca_cert),
            }
        }, sort_keys=True) + "\n")
        raise sm.Refusal("TLS_CA_RENEWAL_BLOCKED")
    return remaining


def _validate_tls_releases_dir(root_path):
    """Ensure tls-releases/, if present, is a non-symlinked directory."""
    releases = Path(root_path) / "tls-releases"
    schema._assert_no_symlink_path(releases)
    if not os.path.lexists(releases):
        return releases
    st = os.lstat(releases)
    if stat.S_ISLNK(st.st_mode):
        raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked tls-releases directory.")
    if not stat.S_ISDIR(st.st_mode):
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "tls-releases exists as a non-directory.")
    return releases


def _validate_reservations_dir(root_path):
    """Ensure .tls-reservations, if present, is a non-symlinked directory."""
    res_dir = Path(root_path) / _RESERVATIONS_DIR_NAME
    schema._assert_no_symlink_path(res_dir)
    try:
        st = os.lstat(res_dir)
    except FileNotFoundError:
        return res_dir
    except OSError as exc:
        raise sm.Refusal("TLS_FILE_UNREADABLE", "Cannot inspect reservations directory: %s" % exc) from exc
    if stat.S_ISLNK(st.st_mode):
        raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked reservation directory.")
    if not stat.S_ISDIR(st.st_mode):
        raise schema.ConfigError("UNSAFE_PATH", "Refusing non-directory reservation path.")
    return res_dir


def _open_verified_tls_releases_dir(root_path, *, create=True):
    """Open tls-releases with O_NOFOLLOW|O_DIRECTORY after validation, tightening mode to 0700."""
    releases = _validate_tls_releases_dir(root_path)
    if create and not os.path.lexists(releases):
        try:
            os.mkdir(releases, 0o700)
        except FileExistsError:
            _validate_tls_releases_dir(root_path)
        except OSError as exc:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", str(exc)) from exc
    if not os.path.lexists(releases):
        return releases, None
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(releases, dir_flags)
    except OSError as exc:
        if releases.is_symlink():
            raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked tls-releases directory.") from exc
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", str(exc)) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "tls-releases is not a directory.")
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return releases, fd


def _validate_tls_dir_targets(tls_dir):
    tls_dir = Path(tls_dir)
    schema._assert_no_symlink_path(tls_dir)
    if not os.path.lexists(tls_dir):
        return
    st = os.lstat(tls_dir)
    if stat.S_ISLNK(st.st_mode):
        raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked TLS directory.")
    if not stat.S_ISDIR(st.st_mode):
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "tls exists as a non-directory.")
    try:
        entries = list(tls_dir.iterdir())
    except OSError as exc:
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", str(exc)) from exc
    present_names = set()
    for entry in entries:
        tst = os.lstat(entry)
        if stat.S_ISLNK(tst.st_mode):
            raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked TLS file.")
        if entry.name not in _ALLOWED_TLS_DIR_NAMES:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "Unowned entry inside tls/: %s" % entry.name)
        if not stat.S_ISREG(tst.st_mode):
            raise schema.ConfigError("UNSAFE_PATH", "Refusing non-regular TLS file.")
        present_names.add(entry.name)
    if not {LEAF_CERT_NAME, LEAF_KEY_NAME}.issubset(present_names):
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "Pre-existing tls/ directory lacks managed pair.")


def _ca_publish_record_path(root_path, stage_name):
    return Path(root_path) / (".ca-publish-" + stage_name + ".json")


def _ca_payload_matches(directory, record):
    """True when directory holds the CA pair named by a publication record."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        return False
    try:
        names = set()
        for entry in directory.iterdir():
            if entry.is_symlink():
                return False
            names.add(entry.name)
        if not {"ca.crt", "key.pem"}.issubset(names) or not names.issubset({"ca.crt", "key.pem", _STAGING_MARKER_NAME}):
            return False
        key = directory / "key.pem"
        cert = directory / "ca.crt"
        key_st = os.lstat(key)
        if not stat.S_ISREG(key_st.st_mode) or stat.S_IMODE(key_st.st_mode) != 0o600:
            return False
        if not stat.S_ISREG(os.lstat(cert).st_mode):
            return False
        return (
            hashlib.sha256(key.read_bytes()).hexdigest() == record.get("key_sha256")
            and hashlib.sha256(cert.read_bytes()).hexdigest() == record.get("cert_sha256")
        )
    except OSError:
        return False


def _recover_ca_publish_records(root_path):
    """Finish or discard a CA publication interrupted across the stage rename."""
    root = Path(root_path)
    if not root.is_dir() or root.is_symlink():
        return
    for record_path in list(root.iterdir()):
        if record_path.is_symlink() or not record_path.is_file():
            continue
        if not (record_path.name.startswith(".ca-publish-") and record_path.name.endswith(".json")):
            continue
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("kind") != "ca-publish" or record.get("version") != 1:
            continue
        stage_name = record.get("stage")
        if not isinstance(stage_name, str) or not stage_name.startswith(".ca-stage-") or "/" in stage_name or stage_name == ".":
            continue
        if record_path.name != (".ca-publish-" + stage_name + ".json"):
            continue
        stage = root / stage_name
        ca_dir = root / CA_DIR_NAME
        if os.path.lexists(stage) and not stage.is_symlink() and _ca_payload_matches(stage, record):
            if not _is_disposable_staging_dir(stage):
                continue
            shutil.rmtree(stage)
            _fsync_path(root)
            record_path.unlink(missing_ok=True)
            _fsync_path(root)
            continue
        if not os.path.lexists(stage) and _ca_payload_matches(ca_dir, record):
            marker = ca_dir / _STAGING_MARKER_NAME
            if os.path.lexists(marker) and not marker.is_symlink() and marker.is_file():
                marker.unlink()
                _fsync_path(ca_dir)
            record_path.unlink(missing_ok=True)
            _fsync_path(root)
            continue
        if not os.path.lexists(stage):
            record_path.unlink(missing_ok=True)
            _fsync_path(root)


def _first_issuance_ca_may_rollback(root_path):
    """True only when first-issuance leaf publication never committed or finished rollback."""
    root_path = Path(root_path)
    pending = root_path / _PENDING_AUTO_CA_NAME
    tls_dir = root_path / TLS_DIR_NAME
    if os.path.lexists(pending) or os.path.lexists(tls_dir):
        return False
    return True


def _rollback_verified_new_ca(root_path, ca_dir, digests):
    """Remove a CA this transaction just created, and only when its bytes still match."""
    ca_dir = Path(ca_dir)
    if ca_dir.is_symlink() or not ca_dir.is_dir() or not isinstance(digests, dict):
        return
    try:
        current = _dir_digests(ca_dir)
    except OSError:
        return
    if current != digests or set(current) != {"ca.crt", "key.pem"}:
        return
    key = ca_dir / "key.pem"
    try:
        if stat.S_IMODE(os.lstat(key).st_mode) != 0o600:
            return
    except OSError:
        return
    failed = Path(root_path) / (".ca-failed-" + secrets.token_hex(8))
    os.rename(ca_dir, failed)
    shutil.rmtree(failed)
    _fsync_path(root_path)


def _issue_ca(root_path, ca_dir):
    _recover_ca_publish_records(root_path)
    stage = Path(tempfile.mkdtemp(prefix=".ca-stage-", dir=root_path))
    try:
        try:
            os.chmod(stage, 0o700)
            _mark_disposable_staging_dir(stage)
            config = stage / "ca.cnf"
            _write_private_text(
                config,
                "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
                "[dn]\nCN=Mega local deployment CA\n[ca]\n"
                "basicConstraints=critical,CA:TRUE,pathlen:0\n"
                "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
                mode=0o600,
            )
            key = stage / CA_KEY_NAME
            cert = stage / CA_CERT_NAME
            _openssl("TLS_CA_CREATE_FAILED", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
                     "-days", str(CA_VALIDITY_DAYS), "-config", str(config),
                     "-keyout", str(key), "-out", str(cert))
            os.chmod(key, 0o600)
            os.chmod(cert, 0o644)
            config.unlink()
            public = _openssl("TLS_CA_CREATE_FAILED", "x509", "-in", str(cert), "-noout", "-pubkey")
            derived = _openssl("TLS_CA_CREATE_FAILED", "pkey", "-in", str(key), "-passin", "pass:", "-pubout")
            if not public or public != derived:
                raise sm.Refusal("TLS_CA_CREATE_FAILED")
            if ca_remaining_days(cert) < CA_MIN_DAYS:
                raise sm.Refusal("TLS_CA_CREATE_FAILED")
            _fsync_path(key)
            _fsync_path(cert)
            _fsync_path(stage)
        except OSError as exc:
            raise sm.Refusal("TLS_CA_CREATE_FAILED", str(exc)) from exc
        _assert_ca_absent_ready(ca_dir)
        if os.path.lexists(ca_dir):
            try:
                os.rmdir(ca_dir)
            except OSError as exc:
                raise sm.Refusal("TLS_CA_INVALID") from exc
        publish_record = _ca_publish_record_path(root_path, stage.name)
        try:
            _write_json_atomic(
                publish_record,
                {
                    "version": 1,
                    "kind": "ca-publish",
                    "stage": stage.name,
                    "key_sha256": hashlib.sha256((stage / CA_KEY_NAME).read_bytes()).hexdigest(),
                    "cert_sha256": hashlib.sha256((stage / CA_CERT_NAME).read_bytes()).hexdigest(),
                },
                mode=0o600,
            )
            os.rename(stage, ca_dir)
            _fsync_path(root_path)
            marker = ca_dir / _STAGING_MARKER_NAME
            if os.path.lexists(marker) and not marker.is_symlink() and marker.is_file():
                marker.unlink()
                _fsync_path(ca_dir)
            publish_record.unlink(missing_ok=True)
            _fsync_path(root_path)
        except OSError as exc:
            raise sm.Refusal("TLS_CA_CREATE_FAILED", str(exc)) from exc
    finally:
        if os.path.lexists(stage):
            shutil.rmtree(stage, ignore_errors=True)
    return ca_dir / CA_CERT_NAME, ca_dir / CA_KEY_NAME


def _replace_leaf_path(src, dst):
    os.replace(src, dst)


def _after_leaf_publication(root_path, tls_dir):
    return None


def _after_tls_activation(root_path, tls_dir):
    return None


def _load_libc():
    return ctypes.CDLL(None, use_errno=True)


def _last_errno():
    return ctypes.get_errno()


def _swap_tls_generation(left, right):
    """Atomically exchange two existing directories so tls/ never disappears."""
    left = Path(left)
    right = Path(right)
    libc = _load_libc()
    unsupported_errnos = {
        errno.ENOSYS,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EINVAL,
    }
    if sys.platform == "darwin":
        fn = libc.renameatx_np
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = fn(-2, os.fsencode(left), -2, os.fsencode(right), 0x00000002)
    else:
        if not hasattr(libc, "renameat2"):
            raise sm.Refusal(
                "TLS_LEAF_CREATE_FAILED",
                "atomic directory exchange is unavailable on this libc/filesystem "
                "(requires renameat2(..., RENAME_EXCHANGE) on Linux or renameatx_np(..., RENAME_SWAP) on macOS); "
                "remove %s manually after verifying backups to recover" % left,
            )
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = fn(-100, os.fsencode(left), -100, os.fsencode(right), 2)
    if rc != 0:
        err = _last_errno()
        if err in unsupported_errnos:
            raise sm.Refusal(
                "TLS_LEAF_CREATE_FAILED",
                "atomic directory exchange is not supported by this filesystem/libc (errno %d); "
                "requires renameat2(..., RENAME_EXCHANGE) on Linux or renameatx_np(..., RENAME_SWAP) on macOS; "
                "remove %s manually after verifying backups to recover" % (err, left),
            )
        raise OSError(err, "atomic TLS generation swap failed", str(left), str(right))


def _restore_previous_tls(tls_dir, previous, activated):
    tls_dir = Path(tls_dir)
    if previous is not None and Path(previous).exists():
        if tls_dir.exists():
            _swap_tls_generation(tls_dir, previous)
        elif not tls_dir.exists():
            os.replace(previous, tls_dir)
        return
    if activated and previous is None and tls_dir.exists():
        shutil.rmtree(tls_dir)


def _reconcile_and_restore_auto_ca_rollback(root_path, tls_dir, incoming, journal_record):
    """Reconcile on-disk live tls/ and displaced generation digests against the journal and restore."""
    tls_dir = Path(tls_dir)
    if tls_dir.is_symlink():
        raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "tls/ is a symlink during rollback")
    pre_exists = journal_record["pre_exists"]
    prior_digests = journal_record.get("prior_digests")
    expected_new_digests = journal_record["expected_new_digests"]
    displaced_dir = Path(journal_record["displaced_dir"])
    if not displaced_dir.exists() and Path(incoming).exists():
        displaced_dir = Path(incoming)

    if pre_exists:
        if not tls_dir.is_symlink() and _release_files_verified(tls_dir, prior_digests):
            os.chmod(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root_path)
            return
        if not displaced_dir.is_symlink() and _release_files_verified(displaced_dir, prior_digests):
            _restore_previous_tls(tls_dir, displaced_dir, True)
            if tls_dir.is_symlink() or not _release_files_verified(tls_dir, prior_digests):
                raise sm.Refusal(
                    "TLS_RECOVERY_FAILED",
                    "restored tls/ digests or key mode do not match journal prior_digests",
                )
            os.chmod(tls_dir, 0o700)
            _fsync_path(tls_dir)
            _fsync_path(root_path)
            return
        raise sm.Refusal(
            "TLS_RECOVERY_FAILED",
            "neither live tls/ nor displaced generation matches journal prior_digests and 0600 key mode",
        )

    if not os.path.lexists(tls_dir):
        _fsync_path(root_path)
        return
    live_digests = _dir_digests(tls_dir)
    if not tls_dir.is_symlink() and live_digests == expected_new_digests:
        _restore_previous_tls(tls_dir, None, True)
        if os.path.lexists(tls_dir):
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "tls/ still exists after rollback")
        _fsync_path(root_path)
        return
    raise sm.Refusal(
        "TLS_LEAF_CREATE_FAILED",
        "live tls/ does not match expected_new_digests during rollback",
    )


def _publish_leaf_pair(root_path, stage_cert, stage_key):
    """Publish a verified leaf pair to an immutable tls-releases/<id>/ and live tls/.

    Each issuance receives an immutable directory under tls-releases/<id>/ for
    gateway overlay pinning. A separate sibling staging directory activates into
    tls/ via atomic directory exchange so readers never observe a missing tls/.
    """
    root_path = Path(root_path)
    tls_dir = root_path / TLS_DIR_NAME
    _validate_tls_releases_dir(root_path)
    _validate_tls_dir_targets(tls_dir)
    cert_bytes = Path(stage_cert).read_bytes()
    key_bytes = Path(stage_key).read_bytes()
    releases, rel_dir_fd = _open_verified_tls_releases_dir(root_path, create=True)
    release_id = secrets.token_hex(8)
    swap_name = ".tls-next-" + secrets.token_hex(8)
    release_dir = releases / release_id
    incoming = releases / swap_name
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    created_release = False
    created_swap = False
    try:
        os.mkdir(release_id, 0o700, dir_fd=rel_dir_fd)
        created_release = True
        rel_fd = os.open(release_id, dir_flags, dir_fd=rel_dir_fd)
        try:
            os.fchmod(rel_fd, 0o700)
            marker_bytes = (json.dumps({"version": 1, "managed": "tls-gateway", "kind": "auto-ca"}, sort_keys=True) + "\n").encode("utf-8")
            _write_fd_at(rel_fd, _RELEASE_MARKER_NAME, marker_bytes, 0o600)
            _fsync_dir_fd(rel_fd)
            _fsync_dir_fd(rel_dir_fd)
            _write_fd_at(rel_fd, LEAF_KEY_NAME, key_bytes, 0o600)
            _write_fd_at(rel_fd, LEAF_CERT_NAME, cert_bytes, 0o644)
            _fsync_dir_fd(rel_fd)
        finally:
            os.close(rel_fd)
        _record_release_ownership(releases, release_dir)

        os.mkdir(swap_name, 0o700, dir_fd=rel_dir_fd)
        created_swap = True
        swap_fd = os.open(swap_name, dir_flags, dir_fd=rel_dir_fd)
        try:
            os.fchmod(swap_fd, 0o700)
            staging_bytes = (
                json.dumps({"version": 1, "managed": "tls-gateway", "kind": "disposable-staging"}, sort_keys=True) + "\n"
            ).encode("utf-8")
            _write_fd_at(swap_fd, _STAGING_MARKER_NAME, staging_bytes, 0o600)
            _fsync_dir_fd(swap_fd)
            _fsync_dir_fd(rel_dir_fd)
            _write_fd_at(swap_fd, LEAF_KEY_NAME, key_bytes, 0o600)
            _write_fd_at(swap_fd, LEAF_CERT_NAME, cert_bytes, 0o644)
            _fsync_dir_fd(swap_fd)
        finally:
            os.close(swap_fd)
        _fsync_dir_fd(rel_dir_fd)
    except BaseException:
        if created_swap:
            shutil.rmtree(incoming, ignore_errors=True)
        if created_release:
            shutil.rmtree(release_dir, ignore_errors=True)
        raise
    finally:
        if rel_dir_fd is not None:
            os.close(rel_dir_fd)

    previous = None
    activated = False
    committed = False
    journal_cleaned = True
    restored = False
    restore_failed = False
    pending_auto_ca_path = root_path / _PENDING_AUTO_CA_NAME
    pending_written = False
    pending_record = None
    expected_new_digests = {
        LEAF_CERT_NAME: hashlib.sha256(cert_bytes).hexdigest(),
        LEAF_KEY_NAME: hashlib.sha256(key_bytes).hexdigest(),
    }
    warnings = []
    try:
        public = _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-in", str(release_dir / LEAF_CERT_NAME), "-noout", "-pubkey")
        derived = _openssl("TLS_LEAF_CREATE_FAILED", "pkey", "-in", str(release_dir / LEAF_KEY_NAME), "-passin", "pass:", "-pubout")
        if not public or public != derived:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED")
        pre_exists = os.path.lexists(tls_dir)
        prior_digests = None
        if pre_exists:
            _validate_tls_dir_targets(tls_dir)
            prior_digests = _dir_digests(tls_dir)
            if prior_digests is None:
                raise sm.Refusal("TLS_LEAF_CREATE_FAILED")
        pending_record = {
            "version": 1,
            "managed": True,
            "kind": "auto-ca-publish",
            "phase": "rolling_back",
            "root_dir": str(root_path.resolve()),
            "tls_dir": str(tls_dir.resolve()),
            "displaced_dir": str(incoming.resolve()),
            "release_dir": str(release_dir.resolve()),
            "pre_exists": pre_exists,
            "expected_new_digests": expected_new_digests,
            "prior_digests": prior_digests,
        }
        _write_json_atomic(pending_auto_ca_path, pending_record, mode=0o600)
        pending_written = True
        (incoming / _STAGING_MARKER_NAME).unlink(missing_ok=True)
        _fsync_path(incoming)
        if pre_exists:
            _swap_tls_generation(tls_dir, incoming)
            previous = incoming
        else:
            _replace_leaf_path(incoming, tls_dir)
        activated = True
        _after_tls_activation(root_path, tls_dir)
        if tls_dir.is_symlink() or not tls_dir.is_dir():
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "live tls/ is missing or invalid after activation")
        os.chmod(tls_dir, 0o700)
        _fsync_path(root_path)
        _after_leaf_publication(root_path, tls_dir)
        live_key = tls_dir / LEAF_KEY_NAME
        if (
            tls_dir.is_symlink()
            or not tls_dir.is_dir()
            or _dir_digests(tls_dir) != expected_new_digests
            or live_key.is_symlink()
            or not live_key.is_file()
            or stat.S_IMODE(live_key.lstat().st_mode) != 0o600
        ):
            raise sm.Refusal(
                "TLS_LEAF_CREATE_FAILED",
                "published tls/ directory failed post-publication verification",
            )
        committed_record = dict(pending_record)
        committed_record["phase"] = "committed"
        _write_json_atomic(pending_auto_ca_path, committed_record, mode=0o600)
        pending_record = committed_record
        committed = True
        try:
            if (
                previous is not None
                and os.path.lexists(previous)
                and not previous.is_symlink()
                and _is_verified_auto_ca_displaced_dir(previous, prior_digests)
            ):
                _mark_disposable_staging_dir(previous)
                _fsync_path(previous)
            pending_auto_ca_path.unlink(missing_ok=True)
            pending_written = False
            _fsync_path(root_path)
        except OSError as exc:
            journal_cleaned = False
            journal_still_present = pending_auto_ca_path.exists() or pending_auto_ca_path.is_symlink()
            warnings.append({
                "code": "TLS_CLEANUP_WARNING",
                "message": (
                    "Committed new TLS pair, but %s; preserved rollback generation; run recover-gateway --gateway-dir %s once resolved: %s"
                    % (
                        "could not remove recovery journal (%s)" % pending_auto_ca_path.name
                        if journal_still_present
                        else "parent directory fsync failed after removing recovery journal",
                        root_path,
                        exc,
                    )
                ),
                "recovery_status": "committed_journal_pending" if journal_still_present else "committed_fsync_pending",
                "journal_path": str(pending_auto_ca_path),
                "recovery_command": "tls_gateway.py recover-gateway --gateway-dir %s" % root_path,
            })
        if journal_cleaned and previous is not None:
            try:
                if os.path.lexists(previous):
                    if not previous.is_symlink() and _is_verified_auto_ca_displaced_dir(
                        previous, prior_digests, allow_staging_marker=True
                    ):
                        shutil.rmtree(previous)
                    else:
                        warnings.append({
                            "code": "TLS_CLEANUP_WARNING",
                            "message": "Committed new TLS pair, but preserved staging directory that failed verification",
                        })
            except (OSError, sm.Refusal) as exc:
                warnings.append({
                    "code": "TLS_CLEANUP_WARNING",
                    "message": "Committed new TLS pair, but could not verify or remove staging directory: %s" % exc,
                })
    except BaseException as pub_exc:
        if not committed:
            journal_record = None
            disk_phase = None
            if pending_written:
                if pending_auto_ca_path.is_file() and not pending_auto_ca_path.is_symlink():
                    try:
                        journal_record = _parse_pending_auto_ca_journal(root_path, pending_auto_ca_path)
                        disk_phase = journal_record.get("phase")
                    except OSError as parse_os_exc:
                        restore_failed = True
                        raise sm.Refusal(
                            "TLS_FILE_UNREADABLE",
                            "Cannot inspect auto-CA recovery state: %s" % parse_os_exc,
                        ) from parse_os_exc
                    except (ValueError, sm.Refusal):
                        journal_record = None
                if journal_record is None and pending_record is not None:
                    journal_record = dict(pending_record)
            if journal_record is not None:
                try:
                    forward_committed = _auto_ca_journal_forward_committed(
                        root_path, journal_record, raise_on_oserror=True
                    )
                except OSError as inspect_exc:
                    restore_failed = True
                    raise sm.Refusal(
                        "TLS_FILE_UNREADABLE",
                        "Cannot inspect auto-CA publication state: %s" % inspect_exc,
                    ) from inspect_exc
                if forward_committed:
                    if isinstance(pub_exc, (KeyboardInterrupt, SystemExit)):
                        restore_failed = True
                        raise
                    committed = True
                    pending_record = journal_record
                    warnings.append({
                        "code": "TLS_CLEANUP_WARNING",
                        "message": (
                            "Committed new TLS pair, but recovery journal sync failed; preserved rollback generation; "
                            "run recover-gateway --gateway-dir %s once resolved: %s"
                            % (root_path, pub_exc)
                        ),
                        "recovery_status": "committed_journal_pending",
                        "journal_path": str(pending_auto_ca_path),
                        "recovery_command": "tls_gateway.py recover-gateway --gateway-dir %s" % root_path,
                    })
                    return tls_dir / LEAF_CERT_NAME, tls_dir / LEAF_KEY_NAME, release_dir.resolve(), warnings
                if disk_phase != "rolling_back":
                    rb_record = dict(journal_record)
                    rb_record["phase"] = "rolling_back"
                    try:
                        _write_json_atomic(pending_auto_ca_path, rb_record, mode=0o600)
                    except OSError as rb_write_exc:
                        restore_failed = True
                        raise sm.Refusal(
                            "TLS_LEAF_CREATE_FAILED",
                            "TLS publication failed and rollback intent could not be recorded: %s" % rb_write_exc,
                        ) from rb_write_exc
                    journal_record = rb_record
                try:
                    _reconcile_and_restore_auto_ca_rollback(root_path, tls_dir, incoming, journal_record)
                    _verify_and_remove_displaced_auto_ca_dir(
                        incoming,
                        expected_new_digests,
                        allow_staging_marker=True,
                    )
                    restored = True
                    pending_auto_ca_path.unlink(missing_ok=True)
                    pending_written = False
                    _fsync_path(root_path)
                except BaseException as restore_error:
                    restore_failed = True
                    if isinstance(restore_error, (KeyboardInterrupt, SystemExit)):
                        raise
                    raise sm.Refusal(
                        "TLS_LEAF_CREATE_FAILED",
                        "TLS publication failed and the previous pair could not be restored: %s" % restore_error,
                    ) from restore_error
        if isinstance(pub_exc, OSError) and not isinstance(pub_exc, sm.Refusal):
            raise TlsGatewayError("TLS_LEAF_CREATE_FAILED", str(pub_exc), errno_val=pub_exc.errno) from pub_exc
        raise
    finally:
        if not restore_failed:
            if (
                os.path.lexists(incoming)
                and not incoming.is_symlink()
                and incoming.parent.resolve() == releases.resolve()
                and incoming.name.startswith(".tls-next-")
                and not committed
                and not pending_written
                and (restored or not activated)
                and _is_verified_auto_ca_displaced_dir(
                    incoming, expected_new_digests, allow_staging_marker=True
                )
            ):
                shutil.rmtree(incoming, ignore_errors=True)
            if (
                not committed
                and not pending_written
                and os.path.lexists(release_dir)
                and not release_dir.is_symlink()
                and _is_managed_auto_ca_release_dir(release_dir)
            ):
                shutil.rmtree(release_dir, ignore_errors=True)
            if created_release and not os.path.lexists(release_dir):
                _retire_release_ownership_names(root_path / "tls-releases", [release_id])
    return tls_dir / LEAF_CERT_NAME, tls_dir / LEAF_KEY_NAME, release_dir.resolve(), warnings


def _issue_leaf(ca_cert, ca_key, tls_dir, bind_ip, domain, stage_parent=None):
    tls_dir = Path(tls_dir)
    _validate_tls_releases_dir(tls_dir.parent)
    _validate_tls_dir_targets(tls_dir)
    parent_dir = Path(stage_parent) if stage_parent is not None else tls_dir.parent
    stage = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=".tls-stage-", dir=parent_dir))
        os.chmod(stage, 0o700)
        _mark_disposable_staging_dir(stage)
        csr = stage / "server.csr"
        key = stage / LEAF_KEY_NAME
        cert = stage / LEAF_CERT_NAME
        ext = stage / "leaf.ext"
        sans = []
        if bind_ip:
            sans.append("IP:" + str(bind_ip))
        if domain:
            sans.append("DNS:" + str(domain))
        _write_private_text(
            ext,
            "[leaf]\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
            "extendedKeyUsage=serverAuth\nsubjectAltName=" + ",".join(sans) + "\n",
            mode=0o600,
        )
        serial = "0x%032x" % (secrets.randbits(127) | 1)
        _openssl("TLS_LEAF_CREATE_FAILED", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                 "-subj", "/CN=Mega gateway", "-keyout", str(key), "-out", str(csr))
        _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-req", "-in", str(csr),
                 "-CA", str(ca_cert), "-CAkey", str(ca_key), "-set_serial", serial,
                 "-days", str(LEAF_DAYS), "-sha256", "-extfile", str(ext),
                 "-extensions", "leaf", "-out", str(cert))
        _openssl("TLS_LEAF_CREATE_FAILED", "verify", "-purpose", "sslserver",
                 "-CAfile", str(ca_cert), str(cert))
        public = _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-in", str(cert), "-noout", "-pubkey")
        derived = _openssl("TLS_LEAF_CREATE_FAILED", "pkey", "-in", str(key), "-passin", "pass:", "-pubout")
        if not public or public != derived:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED")
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
        leaf_cert, leaf_key, release_dir, warnings = _publish_leaf_pair(tls_dir.parent, cert, key)
    except OSError as exc:
        if isinstance(exc, (sm.Refusal, FileExistsError)):
            raise
        raise TlsGatewayError("TLS_LEAF_CREATE_FAILED", str(exc), errno_val=exc.errno) from exc
    finally:
        if stage is not None and os.path.lexists(stage):
            shutil.rmtree(stage, ignore_errors=True)
    return leaf_cert, leaf_key, release_dir, warnings


def _matching_auto_ca_release_dir(root_path, *, expected_release_id=None):
    """Return a strictly verified managed auto-ca tls-releases/<id> matching the active tls/ pair."""
    releases = _validate_tls_releases_dir(root_path)
    if not os.path.lexists(releases):
        return None
    tls_dir = Path(root_path) / TLS_DIR_NAME
    live_cert = tls_dir / LEAF_CERT_NAME
    live_key = tls_dir / LEAF_KEY_NAME
    if live_cert.is_symlink() or live_key.is_symlink() or not live_cert.is_file() or not live_key.is_file():
        return None
    cert_bytes = live_cert.read_bytes()
    key_bytes = live_key.read_bytes()
    candidates = []
    for child in releases.iterdir():
        if expected_release_id is not None and child.name != expected_release_id:
            continue
        if not _is_managed_auto_ca_release_dir(child):
            continue
        c_cert = child / LEAF_CERT_NAME
        c_key = child / LEAF_KEY_NAME
        if c_cert.read_bytes() == cert_bytes and c_key.read_bytes() == key_bytes:
            candidates.append(child)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return candidates[0].resolve()


def _release_matches_request(root_path, release_dir, bind_ip, domain=None):
    """Verify CA chain, key pairing, validity, and requested SANs on a release directory."""
    try:
        ca_cert = _require_regular_file(root_path / CA_DIR_NAME / CA_CERT_NAME, "TLS_CA_INVALID")
        ca_key = _require_regular_file(root_path / CA_DIR_NAME / CA_KEY_NAME, "TLS_CA_INVALID")
        _validate_existing_ca_crypto(ca_cert, ca_key)
        leaf_cert = _require_regular_file(Path(release_dir) / LEAF_CERT_NAME, "TLS_LEAF_CREATE_FAILED")
        leaf_key = _require_regular_file(Path(release_dir) / LEAF_KEY_NAME, "TLS_LEAF_CREATE_FAILED")
        if stat.S_IMODE(os.lstat(leaf_key).st_mode) != 0o600:
            return False
        public = _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-in", str(leaf_cert), "-noout", "-pubkey")
        derived = _openssl("TLS_LEAF_CREATE_FAILED", "pkey", "-in", str(leaf_key), "-passin", "pass:", "-pubout")
        if not public or public != derived:
            return False
        _check_not_before(leaf_cert)
        _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-in", str(leaf_cert), "-noout", "-checkend", "0")
        _openssl("TLS_LEAF_CREATE_FAILED", "verify", "-purpose", "sslserver", "-CAfile", str(ca_cert), str(leaf_cert))
        sans = _parse_sans(leaf_cert)
        if bind_ip is not None and str(bind_ip) != "":
            ip_sans = {ip_address(v) for k, v in sans if k == "IP Address"}
            if ip_address(str(bind_ip)) not in ip_sans:
                return False
        if domain:
            dns_sans = [str(v) for k, v in sans if k == "DNS"]
            if not _dns_matches(domain, dns_sans):
                return False
        return True
    except (OSError, ValueError, sm.Refusal, schema.ConfigError):
        return False


def _refuse_if_pending_tls_activation(root_path):
    root = Path(root_path)
    activation_pending = root / _PENDING_ACTIVATION_NAME
    if activation_pending.exists() or activation_pending.is_symlink():
        raise sm.Refusal("TLS_ACTIVATION_PENDING")
    auto_ca_pending = root / _PENDING_AUTO_CA_NAME
    if auto_ca_pending.exists() or auto_ca_pending.is_symlink():
        try:
            record = _parse_pending_auto_ca_journal(root, auto_ca_pending)
        except sm.Refusal:
            raise sm.Refusal("TLS_ACTIVATION_PENDING") from None
        try:
            forward = _auto_ca_journal_forward_committed(root, record, raise_on_oserror=True)
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect auto-CA journal state: %s" % exc,
            ) from exc
        if not forward:
            raise sm.Refusal("TLS_ACTIVATION_PENDING")


def _try_finalize_committed_auto_ca_journal(root_path, *, preserved_dirs=None, ignore_remove_error=True):
    pending_path = Path(root_path) / _PENDING_AUTO_CA_NAME
    if not pending_path.exists() and not pending_path.is_symlink():
        return None
    record = _parse_pending_auto_ca_journal(root_path, pending_path)
    try:
        forward = _auto_ca_journal_forward_committed(root_path, record, raise_on_oserror=True)
    except OSError as exc:
        raise sm.Refusal(
            "TLS_FILE_UNREADABLE",
            "Cannot inspect auto-CA journal state: %s" % exc,
        ) from exc
    if not forward:
        raise sm.Refusal("TLS_ACTIVATION_PENDING")
    displaced_dir = Path(record["displaced_dir"])
    pre_exists = record["pre_exists"]
    expected_disp = record.get("prior_digests") if pre_exists else record["expected_new_digests"]
    if os.path.lexists(displaced_dir):
        try:
            verified = _is_verified_auto_ca_displaced_dir(
                displaced_dir, expected_disp, allow_staging_marker=True
            )
        except OSError as exc:
            raise sm.Refusal(
                "TLS_FILE_UNREADABLE",
                "Cannot inspect displaced auto-CA directory %s: %s" % (displaced_dir, exc),
            ) from exc
        if not verified:
            raise sm.Refusal(
                "TLS_RECOVERY_FAILED",
                "displaced auto-CA directory failed digest/ownership verification: %s" % displaced_dir,
            )
    try:
        pending_path.unlink(missing_ok=True)
        _fsync_path(root_path)
    except OSError as exc:
        journal_still_present = pending_path.exists() or pending_path.is_symlink()
        if journal_still_present:
            raise sm.Refusal(
                "TLS_ACTIVATION_PENDING",
                "Previous TLS issuance committed live cert, but recovery journal (%s) could not be removed; "
                "preserved rollback generation (%s); run recover-gateway --gateway-dir %s once resolved: %s"
                % (pending_path.name, displaced_dir, root_path, exc),
            ) from exc
        if preserved_dirs is not None and os.path.lexists(displaced_dir):
            try:
                preserved_dirs.add(displaced_dir.resolve())
            except OSError:
                pass
        return {
            "code": "TLS_CLEANUP_WARNING",
            "message": (
                "Previous TLS issuance already committed live cert, but parent directory fsync failed after journal removal: %s"
                % exc
            ),
            "recovery_status": "committed_fsync_pending",
            "journal_path": str(pending_path),
            "recovery_command": "tls_gateway.py recover-gateway --gateway-dir %s" % root_path,
        }
    _verify_and_remove_displaced_auto_ca_dir(
        displaced_dir,
        expected_disp,
        allow_staging_marker=True,
        ignore_remove_error=ignore_remove_error,
    )
    return None


def _ensure_auto_ca_unlocked(
    root_path,
    bind_str,
    domain_str,
    *,
    report,
    stderr=None,
    prefinalized=False,
    prior_warning=None,
    exclude_dirs=None,
):
    check_auto_ca_conflict(root_path)
    _validate_reservations_dir(root_path)
    if not prefinalized:
        _refuse_if_pending_tls_activation(root_path)
        preserved_dirs = set(exclude_dirs or ())
        prior_warning = _try_finalize_committed_auto_ca_journal(root_path, preserved_dirs=preserved_dirs)
        _sweep_stale_tls_staging_dirs(root_path, exclude_dirs=preserved_dirs)
    ca_dir = root_path / CA_DIR_NAME
    tls_dir = root_path / TLS_DIR_NAME
    ca_cert = ca_dir / CA_CERT_NAME
    ca_key = ca_dir / CA_KEY_NAME
    _recover_ca_publish_records(root_path)
    ca_state = _validate_ca_dir_and_state(root_path)
    _validate_tls_releases_dir(root_path)
    _validate_tls_dir_targets(tls_dir)
    ca_created = ca_state == "absent"
    created_digests = None
    if ca_created:
        _issue_ca(root_path, ca_dir)
        _validate_ca_dir_and_state(root_path)
        created_digests = _dir_digests(ca_dir)
    try:
        remaining = _validate_existing_ca_crypto(ca_cert, ca_key, stderr=stderr)
        report["ca_remaining_days"] = remaining
        tls_pre_exists = os.path.lexists(tls_dir)
        leaf_cert, leaf_key, release_dir, warnings = _issue_leaf(
            ca_cert, ca_key, tls_dir, bind_str, domain_str, stage_parent=root_path
        )
    except BaseException:
        if (
            ca_created
            and created_digests is not None
            and _first_issuance_ca_may_rollback(root_path)
        ):
            _rollback_verified_new_ca(root_path, ca_dir, created_digests)
        raise
    all_warnings = []
    if prior_warning is not None:
        all_warnings.append(prior_warning)
    if warnings:
        all_warnings.extend(warnings)
    report["status"] = "issued"
    report["leaf_cert"] = str(leaf_cert)
    report["leaf_key"] = str(leaf_key)
    report["release_dir"] = str(release_dir)
    report["leaf_days"] = LEAF_DAYS
    report["ca_created"] = bool(ca_created)
    if ca_created:
        report["ca_dir_real"] = str(ca_dir.resolve())
        report["ca_digests"] = _dir_digests(ca_dir)
    tls_created = not tls_pre_exists
    report["tls_created"] = bool(tls_created)
    if tls_created:
        report["tls_dir_real"] = str(tls_dir.resolve())
        report["tls_digests"] = _dir_digests(tls_dir)
    if all_warnings:
        report["warnings"] = all_warnings
    return report


def resolve_or_issue_auto_ca_release(
    root,
    bind_ip=None,
    domain=None,
    *,
    preissued=False,
    reservation_id=None,
    expected_release_id=None,
    owner_pid=None,
    overlay_path=None,
    rendered=False,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Return an immutable tls-releases/<id>/ directory for an auto-ca gateway overlay."""
    root_path = _validate_root_arg(root)
    bind_str, domain_str = _validate_bind_and_domain(bind_ip, domain, require_san=True)
    if reservation_id is not None and not _RESERVATION_ID_RE.fullmatch(str(reservation_id)):
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    eff_owner_pid = os.getpid() if owner_pid is None else _validate_owner_pid(owner_pid)
    if overlay_path is not None:
        _validate_auto_ca_overlay_dest(root_path, overlay_path, install_lock=install_lock)
    check_auto_ca_conflict(root_path)
    if os.path.lexists(root_path):
        _validate_reservations_dir(root_path)
    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        check_auto_ca_conflict(root_path)
        _validate_reservations_dir(root_path)
        if reservation_id is not None:
            _assert_reservation_id_available_unlocked(root_path, reservation_id)
        _refuse_if_pending_tls_activation(root_path)
        preserved_dirs = set()
        prior_warning = _try_finalize_committed_auto_ca_journal(root_path, preserved_dirs=preserved_dirs)
        _sweep_stale_tls_staging_dirs(root_path, exclude_dirs=preserved_dirs)
        selected = None
        if preissued:
            _validate_ca_dir_and_state(root_path)
            _validate_tls_releases_dir(root_path)
            _validate_tls_dir_targets(root_path / TLS_DIR_NAME)
            matched = _matching_auto_ca_release_dir(root_path, expected_release_id=expected_release_id)
            if matched is not None and _release_matches_request(root_path, matched, bind_str, domain_str):
                selected = matched
        if selected is None:
            report = {"mode": "auto-ca", "dry_run": False, "ca_dir": str(root_path / CA_DIR_NAME)}
            _ensure_auto_ca_unlocked(
                root_path,
                bind_str,
                domain_str,
                report=report,
                prefinalized=True,
                prior_warning=prior_warning,
                exclude_dirs=preserved_dirs,
            )
            selected = Path(report["release_dir"]).resolve()
        if reservation_id is not None:
            _record_auto_ca_reservation(
                root_path,
                selected,
                reservation_id,
                owner_pid=eff_owner_pid,
                overlay_path=overlay_path,
                rendered=rendered,
            )
        return selected


def ensure_auto_ca(
    root,
    bind_ip=None,
    domain=None,
    dry_run=False,
    stderr=None,
    *,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    """Validate (and when allowed refresh) the private CA directory and leaf.

    Refuses a conflicting ``ca/ca.key`` (``TLS_CA_KEY_CONFLICT``), an incomplete CA
    directory (``TLS_CA_INCOMPLETE``), a CA directory that is not ``0700``
    (``TLS_CA_DIR_PERMISSIONS``), a CA key that is not ``0600``
    (``TLS_CA_KEY_PERMISSIONS``), a CA certificate/key mismatch
    (``TLS_CA_KEY_MISMATCH``) and a CA with less than 398 days of remaining
    validity: the structured warning ``TLS_CA_EXPIRY_WARNING`` is emitted and the
    automatic renewal is blocked with ``TLS_CA_RENEWAL_BLOCKED``. ``dry_run`` never
    writes into the persistent ``ca/`` directory.
    """
    root_path = _validate_root_arg(root)
    bind_str, domain_str = _validate_bind_and_domain(bind_ip, domain, require_san=not dry_run)
    ca_dir = root_path / CA_DIR_NAME
    ca_cert = ca_dir / CA_CERT_NAME
    ca_key = ca_dir / CA_KEY_NAME
    check_auto_ca_conflict(root_path)
    if os.path.lexists(root_path):
        _validate_ca_dir_and_state(root_path)
        _validate_tls_releases_dir(root_path)
        _validate_reservations_dir(root_path)
        _validate_tls_dir_targets(root_path / TLS_DIR_NAME)
        if dry_run:
            _refuse_if_pending_tls_activation(root_path)
    report = {"mode": "auto-ca", "dry_run": bool(dry_run), "ca_dir": str(ca_dir)}
    if dry_run:
        ca_state = _validate_ca_dir_and_state(root_path) if os.path.lexists(root_path) else "absent"
        if ca_state == "absent":
            report["status"] = "would-initialize"
            return report
        remaining = _validate_existing_ca_crypto(ca_cert, ca_key, stderr=stderr)
        report["ca_remaining_days"] = remaining
        report["status"] = "validated"
        return report

    with _tls_operation_locks(
        root_path,
        install_lock=install_lock,
        in_install_lock=in_install_lock,
        install_lock_fd=install_lock_fd,
        blocking=True,
    ):
        return _ensure_auto_ca_unlocked(root_path, bind_str, domain_str, report=report, stderr=stderr)


# ---------------------------------------------------------------------------
# DL-53: the target `external` private CA continuation and a recoverable
# 397-day leaf generation. Additive on the DL-86 CA lifecycle: the published
# gateway state machine, the DL-30 probe and the CA publish-recovery paths are
# untouched.
# ---------------------------------------------------------------------------

TARGET_LEAF_DAYS = LEAF_DAYS
_TARGET_DNS_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
TARGET_CA_MIN_DAYS = CA_MIN_DAYS
_TARGET_CA_KEY_NAMES = frozenset({
    "ca.key", "private.key", "cert.key", "server.key", "key.pem.bak", "key.pem.old",
})


def target_ca_paths(ca_dir):
    ca = Path(ca_dir)
    return ca / CA_CERT_NAME, ca / CA_KEY_NAME


def _private_key_block_count(raw):
    """Count PEM private-key blocks, including encrypted and legacy labels."""
    if not isinstance(raw, (bytes, bytearray)):
        return 0
    count = 0
    labels = tuple(_SUPPORTED_PRIVATE_KEY_LABELS) + (b"ENCRYPTED PRIVATE KEY",)
    for label in labels:
        count += raw.count(b"-----BEGIN " + label + b"-----")
    return count


def _looks_like_key_filename(name):
    lowered = str(name).lower()
    if lowered == CA_KEY_NAME:
        return False
    if lowered in _TARGET_CA_KEY_NAMES or lowered.endswith(".key") or lowered.endswith("key.pem"):
        return True
    if lowered.endswith(".key.pem") or lowered in {"ca.key", "private_key", "ca-key.pem"}:
        return True
    return False


def target_ca_key_conflicts(ca_dir):
    """Return every second private key beside `ca/key.pem`, by content and by key filename.

    A certificate-only file such as `ca.pem` is not a key conflict. `key.pem`
    itself conflicts when it holds anything other than exactly one private key.
    """
    ca = Path(ca_dir)
    schema._assert_no_symlink_path(ca)
    info = os.lstat(ca)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise sm.Refusal("TLS_CA_INVALID", "expected a private ca directory")
    conflicts = []
    for path in sorted(ca.iterdir(), key=lambda item: item.name):
        name = path.name
        if path.is_symlink():
            conflicts.append(name)
            continue
        if not path.is_file():
            continue
        raw = path.read_bytes()
        blocks = _private_key_block_count(raw)
        if name == CA_KEY_NAME:
            if blocks != 1:
                conflicts.append(name)
            continue
        if blocks or _looks_like_key_filename(name):
            conflicts.append(name)
    return conflicts


def verify_target_external_ca(ca_dir):
    """Require a private 0700 CA directory whose 0600 key pairs with `ca.crt`.

    `_validate_existing_ca_crypto` carries the `>= CA_MIN_DAYS` (398-day)
    prerequisite and refuses a mismatched pair with `TLS_CA_KEY_MISMATCH` before
    any leaf byte is written.
    """
    if not str(ca_dir or "").strip():
        raise sm.Refusal("TLS_CA_INVALID")
    ca = Path(ca_dir)
    schema._assert_no_symlink_path(ca)
    if not os.path.lexists(ca):
        raise sm.Refusal("TLS_CA_INVALID")
    info = os.lstat(ca)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise sm.Refusal("TLS_CA_INVALID")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise sm.Refusal("TLS_CA_DIR_PERMISSIONS")
    cert, key = target_ca_paths(ca)
    for path in (cert, key):
        schema._assert_no_symlink_path(path)
        if not os.path.lexists(path):
            raise sm.Refusal("TLS_CA_INCOMPLETE")
        item = os.lstat(path)
        if stat.S_ISLNK(item.st_mode) or not stat.S_ISREG(item.st_mode):
            raise sm.Refusal("TLS_CA_INCOMPLETE")
    extras = target_ca_key_conflicts(ca)
    if extras:
        raise sm.Refusal("TLS_CA_KEY_CONFLICT", "target CA multi-key conflict: " + ", ".join(extras))
    _assert_ca_key_mode(key)
    remaining = _validate_existing_ca_crypto(cert, key)
    if "-check_ss_sig" in _openssl_verify_help():
        _openssl("TLS_CA_INVALID", "verify", "-check_ss_sig", "-CAfile", str(cert), str(cert))
    public = _openssl("TLS_CA_INVALID", "pkey", "-in", str(key), "-passin", "pass:", "-pubout")
    return {"ca_dir": str(ca), "cert": str(cert), "key": str(key),
            "public_key": public.decode("ascii"), "remaining_days": remaining}


def target_ca_preflight(ca_dir, *, now=None):
    """Refuse a multi-key conflict or a CA with fewer than 398 days before any leaf write."""
    state = verify_target_external_ca(ca_dir)
    remaining = certificate_remaining_days(state["cert"], now=now)
    if remaining < TARGET_CA_MIN_DAYS:
        raise sm.Refusal(
            "TLS_CA_RENEWAL_BLOCKED",
            "target CA has %.2f days remaining; renewal needs at least %d days"
            % (remaining, TARGET_CA_MIN_DAYS),
        )
    result = dict(state)
    result["remaining_days"] = remaining
    result["min_days"] = TARGET_CA_MIN_DAYS
    return result


def certificate_remaining_days(cert_path, *, now=None):
    """Whole-and-fractional days until a certificate expires."""
    expiry = ssl._ssl._test_decode_cert(str(cert_path))["notAfter"]
    seconds = ssl.cert_time_to_seconds(expiry) - (int(time.time()) if now is None else int(now))
    return seconds / 86400.0


def _validate_target_dns(value):
    if value is None or value == "":
        return None
    text = str(value)
    if not _TARGET_DNS_RE.fullmatch(text) or ".." in text or any(
            len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in text.split(".")):
        raise sm.Refusal("TLS_ARGUMENT_INVALID", "dns must be one hostname, not a SAN list")
    return text


def _target_leaf_paths(out):
    """Deterministic sibling paths for one leaf output directory."""
    out = Path(out)
    parent = out.parent
    digest = hashlib.sha256(os.fsencode(str(out.resolve()))).hexdigest()[:16]
    return {
        "parent": parent,
        "journal": parent / (".target-leaf-swap-%s.json" % digest),
        "backup": parent / (".target-leaf-previous-%s" % digest),
        "discard": parent / (".target-leaf-discard-%s" % digest),
        "lock": parent / (".target-leaf-%s.lock" % digest),
    }


@contextmanager
def _target_leaf_lock(out):
    paths = _target_leaf_paths(out)
    paths["parent"].mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(paths["lock"]), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _validate_target_leaf_destination(out_dir, ca_dir):
    """Refuse an output that aliases the signing key or carries unowned files."""
    out = Path(out_dir)
    ca = Path(ca_dir)
    if out.resolve() == ca.resolve():
        raise sm.Refusal("TLS_ARGUMENT_INVALID", "leaf output must not alias the CA directory")
    ca_inputs = target_ca_paths(ca)
    input_inodes = set()
    for source in ca_inputs:
        try:
            info = os.stat(source)
            input_inodes.add((info.st_dev, info.st_ino))
        except OSError:
            pass
    for published in (out / LEAF_KEY_NAME, out / LEAF_CERT_NAME):
        for source in ca_inputs:
            if os.path.realpath(published) == os.path.realpath(source):
                raise sm.Refusal("TLS_ARGUMENT_INVALID", "leaf output aliases a CA input")
        try:
            info = os.stat(published)
            if (info.st_dev, info.st_ino) in input_inodes:
                raise sm.Refusal("TLS_ARGUMENT_INVALID", "leaf output aliases a CA input inode")
        except FileNotFoundError:
            pass
    if os.path.lexists(out):
        info = os.lstat(out)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "leaf output must be a real directory")
        names = {path.name for path in out.iterdir()}
        if names - {LEAF_KEY_NAME, LEAF_CERT_NAME}:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "leaf output contains unowned files")
        if names == {LEAF_KEY_NAME, LEAF_CERT_NAME}:
            _verify_cert_key_pair(out / LEAF_CERT_NAME, out / LEAF_KEY_NAME)
        elif names:
            raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "leaf output contains an incomplete pair")


def _write_target_swap_journal(paths, out, stage):
    """Record the pending generation swap before any directory is renamed."""
    document = {"version": 1, "kind": "target-leaf-swap", "out": str(out),
                "stage": str(stage), "backup": str(paths["backup"])}
    handle, staged = tempfile.mkstemp(dir=str(paths["parent"]), prefix=".target-leaf-journal.",
                                      suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, 0o600)
        os.replace(staged, str(paths["journal"]))
    finally:
        if os.path.exists(staged):
            os.unlink(staged)
    return paths["journal"]


def _retire_target_leaf_journal(paths):
    if os.path.lexists(paths["journal"]):
        try:
            paths["journal"].unlink()
        except OSError:
            pass


def _reconcile_target_leaf_swap(out):
    """Settle an interrupted generation swap before issuing the next leaf.

    A crash between the two directory renames leaves the previous pair under the
    backup name: the next run puts it back before touching anything else, so the
    live directory is never empty across a restart.
    """
    paths = _target_leaf_paths(out)
    journal, backup, discard = paths["journal"], paths["backup"], paths["discard"]
    if not any(os.path.lexists(item) for item in (journal, backup, discard)):
        return False
    if os.path.lexists(discard):
        shutil.rmtree(discard, ignore_errors=True)
    if os.path.lexists(backup):
        if os.path.lexists(out):
            shutil.rmtree(backup, ignore_errors=True)
        else:
            os.replace(str(backup), str(out))
    if os.path.lexists(journal):
        try:
            document = json.loads(Path(journal).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            document = {}
        stage = str(document.get("stage") or "")
        parent = str(paths["parent"].resolve())
        if stage and os.path.lexists(stage) and str(Path(stage).parent.resolve()) == parent:
            shutil.rmtree(stage, ignore_errors=True)
        _retire_target_leaf_journal(paths)
    _fsync_path(paths["parent"])
    return True


def _rollback_target_leaf_publication(out, paths, backup):
    """Undo a publication whose parent `fsync` failed: the previous pair wins."""
    discard = paths["discard"]
    if os.path.lexists(discard):
        shutil.rmtree(discard, ignore_errors=True)
    if backup is not None and os.path.lexists(backup):
        if os.path.lexists(out):
            os.replace(str(out), str(discard))
        os.replace(str(backup), str(out))
        shutil.rmtree(discard, ignore_errors=True)
    elif os.path.lexists(out):
        shutil.rmtree(out, ignore_errors=True)


def issue_target_leaf_cert(ca_dir, *, out_dir, bind, dns=None, days=None):
    """Issue and publish one verified leaf generation without losing its predecessor."""
    if not str(out_dir or "").strip():
        raise sm.Refusal("TLS_ARGUMENT_INVALID", "issue-target-leaf needs --out-dir")
    if not str(bind or "").strip():
        raise sm.Refusal("TLS_ARGUMENT_INVALID", "issue-target-leaf needs --bind")
    state = target_ca_preflight(ca_dir)
    leaf_days = int(TARGET_LEAF_DAYS if days is None else days)
    if leaf_days <= 0 or leaf_days > int(TARGET_LEAF_DAYS):
        raise sm.Refusal("TLS_ARGUMENT_INVALID",
                         "a target leaf lifetime must be 1..%d days" % int(TARGET_LEAF_DAYS))
    hostname = _validate_target_dns(dns)
    san = "IP:" + str(ip_address(str(bind)))
    if hostname:
        san += ",DNS:" + hostname
    out = Path(out_dir)
    paths = _target_leaf_paths(out)
    parent = paths["parent"]
    stage = None
    backup = None
    remaining = None
    with _target_leaf_lock(out):
        _reconcile_target_leaf_swap(out)
        _validate_target_leaf_destination(out, ca_dir)
        try:
            stage = Path(tempfile.mkdtemp(prefix=".target-leaf-stage-", dir=str(parent)))
            os.chmod(stage, 0o700)
            cfg = stage / "leaf.cnf"
            _write_private_text(
                cfg,
                "[leaf]\nbasicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\nsubjectAltName=" + san + "\n"
                "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n",
            )
            key, cert = stage / LEAF_KEY_NAME, stage / LEAF_CERT_NAME
            csr = stage / "server.csr"
            _openssl("TLS_LEAF_CREATE_FAILED", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                     "-subj", "/CN=Mega gateway", "-keyout", str(key), "-out", str(csr))
            _openssl("TLS_LEAF_CREATE_FAILED", "x509", "-req", "-in", str(csr),
                     "-CA", state["cert"], "-CAkey", state["key"],
                     "-set_serial", "0x" + secrets.token_hex(16), "-days", str(leaf_days),
                     "-sha256", "-extfile", str(cfg), "-extensions", "leaf", "-out", str(cert))
            _openssl("TLS_LEAF_CREATE_FAILED", "verify", "-purpose", "sslserver",
                     "-CAfile", state["cert"], str(cert))
            if "-x509_strict" in _openssl_verify_help():
                _openssl("TLS_LEAF_CREATE_FAILED", "verify", "-x509_strict", "-purpose", "sslserver",
                         "-CAfile", state["cert"], str(cert))
            _verify_cert_key_pair(cert, key)
            os.chmod(key, 0o600)
            os.chmod(cert, 0o644)
            cfg.unlink()
            csr.unlink()
            _fsync_path(key)
            _fsync_path(cert)
            _fsync_path(stage)
            remaining = certificate_remaining_days(cert)
            if os.path.lexists(paths["backup"]):
                raise sm.Refusal("TLS_LEAF_CREATE_FAILED", "a previous leaf generation is still staged")
            _write_target_swap_journal(paths, out, stage)
            if os.path.lexists(out):
                os.replace(str(out), str(paths["backup"]))
                backup = paths["backup"]
            try:
                os.replace(str(stage), str(out))
                stage = None
            except BaseException:
                if backup is not None and os.path.lexists(backup) and not os.path.lexists(out):
                    os.replace(str(backup), str(out))
                    backup = None
                raise
            try:
                _fsync_path(parent)
            except OSError:
                _rollback_target_leaf_publication(out, paths, backup)
                backup = None
                raise
            if backup is not None and os.path.lexists(backup):
                shutil.rmtree(backup, ignore_errors=True)
                backup = None
            _retire_target_leaf_journal(paths)
        finally:
            if stage is not None and os.path.lexists(stage):
                shutil.rmtree(stage, ignore_errors=True)
            if backup is not None and os.path.lexists(backup):
                if not os.path.lexists(out):
                    os.replace(str(backup), str(out))
                else:
                    shutil.rmtree(backup, ignore_errors=True)
            if os.path.lexists(paths["journal"]) and os.path.lexists(out):
                _retire_target_leaf_journal(paths)
    return {
        "cert": str(out / LEAF_CERT_NAME),
        "key": str(out / LEAF_KEY_NAME),
        "days": leaf_days,
        "remaining_days": remaining,
        "san": san,
    }


# ---------------------------------------------------------------------------
# DL-150: the `ca.crt`-free system trust mode. The 398-day floor and the
# multi-key conflict live in `target_ca_preflight()`, which
# `issue_target_leaf_cert()` calls before the leaf directory is created.
# ---------------------------------------------------------------------------


def target_system_trust_verify_argv(cert, *, intermediates=None):
    """Gateway verification against the host trust store, with intermediates untrusted."""
    argv = ["verify", "-purpose", "sslserver"]
    if intermediates:
        argv.extend(["-untrusted", str(intermediates)])
    argv.append(str(cert))
    return argv


def _target_ca_directory_state(ca_dir):
    """Classify a caller CA path: missing, partial, or carrying `ca.crt`."""
    if ca_dir is None or ca_dir == "":
        return "absent"
    ca = Path(ca_dir)
    if not os.path.lexists(ca):
        return "absent"
    schema._assert_no_symlink_path(ca)
    info = os.lstat(ca)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise sm.Refusal("TLS_CA_INVALID", "expected a private ca directory")
    cert = ca / CA_CERT_NAME
    if cert.is_file() and not cert.is_symlink():
        return "private-ca"
    return "partial"


def target_external_tls_mode(*, ca_dir=None, cert_file=None, key_file=None, bind=None, dns=None, now=None):
    """Private CA continuation when `ca.crt` exists, else the host system trust root.

    A CA directory that exists without `ca.crt` is a partial private CA and
    refuses. A missing CA path with a certificate pair uses system trust.
    """
    state_name = _target_ca_directory_state(ca_dir)
    if state_name == "private-ca":
        state = target_ca_preflight(ca_dir, now=now)
        state["trust"] = "private-ca"
        return state
    if state_name == "partial":
        raise sm.Refusal("TLS_CA_INCOMPLETE", "incomplete target CA")
    if not cert_file or not key_file or bind is None:
        raise sm.Refusal("TLS_ARGUMENT_INVALID",
                         "an external target needs either a ca/ directory or a certificate pair")
    cert = _require_regular_file(cert_file, "TLS_FILE_UNREADABLE")
    key = _require_regular_file(key_file, "TLS_FILE_UNREADABLE")
    key_info = os.lstat(key)
    if stat.S_IMODE(key_info.st_mode) != 0o600:
        raise sm.Refusal("TLS_KEY_PERMISSIONS", "target key file must be 0600")
    cert_bytes = Path(cert).read_bytes()
    key_bytes = Path(key).read_bytes()
    with tempfile.TemporaryDirectory(prefix="dl150-trust-") as tmp:
        stage = Path(tmp)
        os.chmod(stage, 0o700)
        sans, chain, summary, _clean_cert, _clean_ca = _validate_staged_material(
            stage, cert_bytes, key_bytes, bind, domain=dns or None, ca_bytes=None,
        )
        leaf_path = stage / "leaf.pem"
        inter_path = stage / "intermediates.pem"
        argv = target_system_trust_verify_argv(
            leaf_path, intermediates=inter_path if inter_path.is_file() else None,
        )
    if chain != "system":
        raise sm.Refusal("TLS_CHAIN_INVALID", "target certificate is not trusted by the system trust root")
    return {
        "trust": "system",
        "cert": str(cert),
        "key": str(key),
        "verify_argv": argv,
        "sans": sans,
        "summary": summary,
    }


def _emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")


_COMMAND_SPECS = {
    "init-install-lock": {"value_flags": {"gateway-dir", "install-lock"}, "bool_flags": set()},
    "resolve-tls": {"value_flags": {"config"}, "bool_flags": set()},
    "issue-target-leaf": {"value_flags": {"ca-dir", "out-dir", "bind", "dns", "days"}, "bool_flags": set()},
    "custom-preflight": {"value_flags": {"cert", "key", "bind", "domain", "ca", "gateway-dir", "stage-parent"}, "bool_flags": set()},
    "check-auto-ca-conflict": {"value_flags": {"root"}, "bool_flags": set()},
    "auto-ca": {
        "value_flags": {"root", "bind", "domain", "install-lock", "install-lock-fd"},
        "bool_flags": {"dry-run", "in-install-lock"},
    },
    "prune-releases": {
        "value_flags": {"gateway-dir", "release", "overlay", "reservation-id", "install-lock", "install-lock-fd"},
        "bool_flags": {"in-install-lock"},
    },
    "release-reservation": {
        "value_flags": {"gateway-dir", "reservation-id", "install-lock", "install-lock-fd"},
        "bool_flags": {"in-install-lock"},
    },
    "recover-gateway": {"value_flags": {"gateway-dir", "install-lock", "install-lock-fd"}, "bool_flags": {"in-install-lock"}},
    "finalize-gateway": {"value_flags": {"gateway-dir", "overlay", "tx-id", "install-lock", "install-lock-fd"}, "bool_flags": {"in-install-lock"}},
    "restore-tls-backup": {
        "value_flags": {"gateway-dir", "action", "backup-dir", "install-lock", "install-lock-fd"},
        "bool_flags": {"in-install-lock"},
    },
    "custom-gateway": {
        "value_flags": {
            "config", "dest", "gateway-dir", "bind", "domain",
            "webport", "gitport", "objport", "sshport",
            "cert", "key", "ca", "expect-cert-sha256", "expect-key-sha256", "expect-ca-sha256",
            "durable-dest", "install-lock", "install-lock-fd",
        },
        "bool_flags": {"defer-finalize", "in-install-lock"},
    },
}


def _parse_command_flags(command, args):
    spec = _COMMAND_SPECS.get(command)
    if spec is None:
        raise sm.Refusal("TLS_COMMAND_UNKNOWN")
    options = {}
    seen = set()
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("--") or len(token) <= 2 or "=" in token:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        name = token[2:]
        if name in spec["bool_flags"]:
            if name in seen:
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
            seen.add(name)
            options[name] = True
            index += 1
        elif name in spec["value_flags"]:
            if name in seen or index + 1 >= len(args):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
            val = args[index + 1]
            if val.startswith("--"):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
            seen.add(name)
            options[name] = val
            index += 2
        else:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
    return options


def _parse_install_lock_args(options, flags=None):
    install_lock_arg = (
        _require_nonempty_path(options["install-lock"])
        if "install-lock" in options
        else None
    )
    in_install_lock = ("in-install-lock" in flags) if flags is not None else bool(options.get("in-install-lock"))
    install_lock_fd = None
    if "install-lock-fd" in options:
        raw_fd = options["install-lock-fd"]
        if not isinstance(raw_fd, str) or not re.fullmatch(r"[0-9]+", raw_fd.strip()):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        install_lock_fd = int(raw_fd.strip(), 10)
        if install_lock_fd < 3:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
    if in_install_lock:
        if install_lock_arg is None or install_lock_fd is None:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
    elif install_lock_fd is not None:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")
    return install_lock_arg, in_install_lock, install_lock_fd


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write(json.dumps({"error": {"code": "TLS_COMMAND_UNKNOWN"}}) + "\n")
        return 2
    command = args[0]
    try:
        options = _parse_command_flags(command, args[1:])
        if command == "init-install-lock":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg = _require_nonempty_path(options["install-lock"]) if "install-lock" in options else None
            _emit(init_install_lock(gateway_dir_arg, install_lock=install_lock_arg))
            return 0
        if command == "resolve-tls":
            resolved = resolve_tls_from_state(config_path=options.get("config") or None)
            _emit(resolved)
            return 0
        if command == "issue-target-leaf":
            days = int(options["days"]) if "days" in options else None
            _emit(issue_target_leaf_cert(
                options.get("ca-dir", ""), out_dir=options.get("out-dir", ""),
                bind=options.get("bind", ""), dns=options.get("dns") or None, days=days,
            ))
            return 0
        if command == "custom-preflight":
            stage_parent = options.get("gateway-dir") or options.get("stage-parent") or None
            result = custom_preflight(
                options.get("cert", ""),
                options.get("key", ""),
                options.get("bind", ""),
                options.get("domain") or None,
                options.get("ca") or None,
                stage_parent=stage_parent,
            )
            _emit(result)
            return 0
        if command == "check-auto-ca-conflict":
            _emit(check_auto_ca_conflict(options.get("root", "")))
            return 0
        if command == "auto-ca":
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            report = ensure_auto_ca(
                options.get("root", ""),
                options.get("bind") or None,
                options.get("domain") or None,
                bool(options.get("dry-run")),
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "prune-releases":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            overlay_arg = _require_nonempty_path(options.get("overlay"))
            active_release_arg = (
                _require_nonempty_path(options["release"]) if "release" in options else None
            )
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            report = prune_tls_releases(
                gateway_dir_arg,
                active_release_arg,
                overlay_arg,
                reservation_id=options.get("reservation-id") or None,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "release-reservation":
            gateway_dir_arg = options.get("gateway-dir", "")
            res_id_arg = options.get("reservation-id", "")
            if (
                not isinstance(gateway_dir_arg, str) or not gateway_dir_arg.strip()
                or not isinstance(res_id_arg, str) or not res_id_arg.strip()
            ):
                raise sm.Refusal("TLS_ARGUMENT_INVALID")
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            release_auto_ca_reservation(
                gateway_dir_arg,
                res_id_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit({"released": True, "reservation_id": res_id_arg})
            return 0
        if command == "recover-gateway":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            report = recover_pending_tls_activation(
                gateway_dir_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "finalize-gateway":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            overlay_arg = _require_nonempty_path(options["overlay"]) if "overlay" in options else None
            tx_id_arg = _require_nonempty_text(options["tx-id"]) if "tx-id" in options else None
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            report = finalize_tls_activation(
                gateway_dir_arg,
                overlay_arg,
                tx_id=tx_id_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "restore-tls-backup":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            report = restore_tls_backup(
                gateway_dir_arg,
                options["action"],
                backup_dir=options.get("backup-dir") or None,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "custom-gateway":
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            defer_finalize = bool(options.get("defer-finalize"))
            if defer_finalize:
                durable_dest_arg = _require_nonempty_path(options.get("durable-dest"))
            elif "durable-dest" in options:
                durable_dest_arg = _require_nonempty_path(options["durable-dest"])
            else:
                durable_dest_arg = None
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options)
            payload = custom_gateway_overlay(
                options["config"],
                options["dest"],
                gateway_dir_arg,
                options["bind"],
                options.get("domain", ""),
                options["webport"],
                options["gitport"],
                options["objport"],
                options.get("sshport", ""),
                cert_file=options.get("cert", ""),
                key_file=options.get("key", ""),
                ca_file=options.get("ca") or None,
                expected_cert_sha256=options["expect-cert-sha256"] if "expect-cert-sha256" in options else None,
                expected_key_sha256=options["expect-key-sha256"] if "expect-key-sha256" in options else None,
                expected_ca_sha256=options["expect-ca-sha256"] if "expect-ca-sha256" in options else None,
                defer_finalize=defer_finalize,
                durable_dest=durable_dest_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(payload)
            return 0
        sys.stderr.write(json.dumps({"error": {"code": "TLS_COMMAND_UNKNOWN"}}) + "\n")
        return 2
    except sm.Refusal as refusal:
        err_obj = {"code": refusal.code}
        if refusal.message:
            err_obj["message"] = refusal.message
        sys.stderr.write(json.dumps({"error": err_obj}, sort_keys=True) + "\n")
        return 2
    except schema.ConfigError as error:
        sys.stderr.write(json.dumps(error.as_dict(), sort_keys=True) + "\n")
        return 2
    except (KeyError, ValueError) as exc:
        sys.stderr.write(json.dumps({"error": {"code": "TLS_ARGUMENT_INVALID", "message": str(exc)}}, sort_keys=True) + "\n")
        return 2
    except OSError as exc:
        sys.stderr.write(json.dumps({"error": {"code": "TLS_LEAF_CREATE_FAILED", "message": str(exc)}}, sort_keys=True) + "\n")
        return 2


PROBE_TIMEOUT = 5.0
GATEWAY_HEALTH_PATH = "/_mega_gateway_health"
GATEWAY_INTERNAL_PATH = "/api/internal"
GATEWAY_WEB_PATH = "/api/health"
GATEWAY_WEB_ROOT = "/"
CERT_VERIFY_FAILED = "certificate-verify-failed"
HOSTNAME_MISMATCH = "hostname-mismatch"
HOST_PASSTHROUGH = "proxy_set_header Host $http_host;"


class ExternalProbeError(ValueError):
    """External probe refusal with a stable code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def strict_context(ca_file=None):
    """Client context: required peer certificate, strict SAN matching, no CN fallback."""
    context = ssl.create_default_context(cafile=ca_file or None)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if hasattr(context, "hostname_checks_common_name"):
        context.hostname_checks_common_name = False
    return context


def http_request_text(path, host_header, method="GET"):
    return method + " " + path + " HTTP/1.1\r\nHost: " + host_header + "\r\nConnection: close\r\n\r\n"


def parse_status(response_text):
    parts = str(response_text).split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def read_http_status(sock, timeout=PROBE_TIMEOUT, *, probe=None, observation=None):
    """Read one complete HTTP status line. A partial first read is not a status."""
    deadline = time.monotonic() + float(timeout)
    buf = b""
    delimiter = b"\r\n\r\n" if probe else b"\n"
    while delimiter not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "status-timeout"
        sock.settimeout(max(remaining, 0.001))
        try:
            chunk = sock.recv(256)
        except OSError as exc:
            return None, "io:" + exc.__class__.__name__
        if not chunk:
            break
        buf += chunk
        if len(buf) > 8192:
            return None, "status-too-long"
    if b"\n" not in buf:
        return None, "status-incomplete"
    line = buf.split(b"\n", 1)[0].rstrip(b"\r").decode("latin-1")
    status = parse_status(line)
    if status is None:
        return None, "status-invalid"
    if probe and delimiter in buf:
        headers = buf.split(delimiter, 1)[0].decode("latin-1").split("\r\n")[1:]
        values = [value.strip() for key, sep, value in (line.partition(":") for line in headers)
                  if sep and key.lower() == "x-mega-upstream"]
        if values in ([probe + ":0"], [probe + ":1"]):
            observation["upstream_plaintext_count"] = int(values[0][-1])
    return status, ""


def _verify_reason(exc):
    parts = []
    for item in (getattr(exc, "verify_message", None), getattr(exc, "reason", None), str(exc)):
        if item:
            parts.append(str(item))
    return " ".join(parts)


def _is_hostname_mismatch(reason):
    text = str(reason or "").lower()
    return "hostname mismatch" in text or "doesn't match" in text or "does not match" in text


def default_connector(host, port, options, timeout=PROBE_TIMEOUT):
    """One exchange against the external listener with the requested trust mode."""
    text = http_request_text(options["path"], options["host_header"])
    try:
        raw = socket.create_connection((host, int(port)), timeout=timeout)
    except OSError as exc:
        return {"verified": False, "status": None, "error": "connect:" + exc.__class__.__name__}
    try:
        if not options.get("tls", True):
            probe = secrets.token_hex(16)
            text = text[:-2] + "X-Mega-Probe: " + probe + "\r\n\r\n"
            raw.sendall(text.encode("utf-8"))
            result = {"verified": False, "host_header": options["host_header"]}
            result["status"], result["error"] = read_http_status(raw, timeout, probe=probe, observation=result)
            return result
        name = options.get("server_hostname") or host
        context = strict_context(options.get("ca_file"))
        with context.wrap_socket(raw, server_hostname=name) as tls_sock:
            tls_sock.sendall(text.encode("utf-8"))
            status, error = read_http_status(tls_sock, timeout)
        if error:
            return {"verified": True, "status": status, "error": error, "host_header": options["host_header"]}
        return {"verified": True, "status": status, "error": "", "host_header": options["host_header"]}
    except ssl.SSLCertVerificationError as exc:
        reason = _verify_reason(exc)
        error = HOSTNAME_MISMATCH if _is_hostname_mismatch(reason) else CERT_VERIFY_FAILED
        return {"verified": False, "status": None, "error": error, "verify_reason": reason}
    except ssl.SSLError as exc:
        reason = _verify_reason(exc)
        if _is_hostname_mismatch(reason):
            return {"verified": False, "status": None, "error": HOSTNAME_MISMATCH, "verify_reason": reason}
        return {"verified": False, "status": None, "error": "tls-error", "verify_reason": reason}
    except OSError as exc:
        return {"verified": False, "status": None, "error": "io:" + exc.__class__.__name__}
    finally:
        try:
            raw.close()
        except OSError:
            pass


def _port(value, label):
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ExternalProbeError("EXTERNAL_PORT_INVALID", label + " must be a TCP port") from exc
    if port < 1 or port > 65535:
        raise ExternalProbeError("EXTERNAL_PORT_INVALID", label + " must be a TCP port")
    return port


def _web_path(mode):
    return GATEWAY_HEALTH_PATH if mode == "storage-only" else GATEWAY_WEB_PATH


def external_probe(target_host, port, *, ca_file=None, sni=None, host_header=None, connector=None,
                   object_port=None, web_port=None, mode="megaui", gateway_config=None):
    """External TLS boundary matrix for one explicit connect host.

    Web checks use the Web port and `/api/health`. Object health uses the object
    port. In storage-only mode the Web listener is absent, so the TLS checks use
    the object port and the Web boundary request is omitted.
    """
    if mode not in ("megaui", "storage-only"):
        raise ExternalProbeError("EXTERNAL_ARGUMENT_INVALID", "mode must be megaui or storage-only")
    if not target_host:
        raise ExternalProbeError("GATEWAY_HOST_REQUIRED", "external probes need an explicit gateway host")
    send = connector or default_connector
    web = _port(web_port if web_port is not None else port, "web port")
    obj = _port(object_port if object_port is not None else port, "object port")
    name = sni or target_host
    header_host = host_header or name
    tls_port = obj if mode == "storage-only" else web
    web_header = header_host if ":" in header_host else header_host + ":" + str(tls_port)
    object_header = header_host if ":" in header_host else header_host + ":" + str(obj)
    path = _web_path(mode)
    common = {"host_header": web_header, "server_hostname": name, "tls": True, "ca_file": ca_file}
    results = {
        "system_trust": send(target_host, tls_port, dict(common, path=path, ca_file=None)),
        "private_ca": send(target_host, tls_port, dict(common, path=path)),
        "out_of_san": send(target_host, tls_port, dict(common, path=path,
                                                       host_header="unlisted.invalid", server_hostname="unlisted.invalid")),
        "wrong_host": send(target_host, tls_port, dict(common, path=path,
                                                      host_header="wrong-host.invalid")),
        "gateway_health": send(target_host, obj, dict(common, path=GATEWAY_HEALTH_PATH, host_header=object_header)),
        "plaintext": send(target_host, tls_port, {"path": path, "host_header": web_header, "tls": False}),
    }
    if mode != "storage-only":
        results["internal"] = send(target_host, web, dict(common, path=GATEWAY_INTERNAL_PATH))
        results["web_root"] = send(target_host, web, dict(common, path=GATEWAY_WEB_ROOT))
    return {
        "target": target_host,
        "port": tls_port,
        "web_port": web,
        "object_port": obj,
        "sni": name,
        "host": web_header,
        "object_host": object_header,
        "ca_file": ca_file,
        "mode": mode,
        "gateway_config": gateway_config,
        "results": results,
    }


def _handshake_ok(result):
    return isinstance(result, dict) and result.get("verified") is True and not result.get("error")


def _refused_verify(result):
    return isinstance(result, dict) and result.get("verified") is False and result.get("error") == CERT_VERIFY_FAILED


def _san_refused(result):
    if not isinstance(result, dict) or result.get("verified") is not False:
        return False
    if result.get("error") == HOSTNAME_MISMATCH:
        return True
    return _is_hostname_mismatch(result.get("verify_reason"))


def _server_blocks(text):
    blocks = []
    start = 0
    source = str(text or "")
    while True:
        idx = source.find("server {", start)
        if idx < 0:
            break
        depth = 0
        end = None
        for pos in range(idx, len(source)):
            char = source[pos]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        if end is None:
            break
        blocks.append(source[idx:end])
        start = end
    return blocks


def object_server_block(text):
    """Return the Nginx server block that owns `/_mega_gateway_health`."""
    for block in _server_blocks(text):
        if GATEWAY_HEALTH_PATH in block:
            return block
    return ""


def _location_block(server_text, marker):
    idx = server_text.find(marker)
    if idx < 0:
        return ""
    brace = server_text.find("{", idx)
    if brace < 0:
        return ""
    depth = 0
    for pos in range(brace, len(server_text)):
        char = server_text[pos]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return server_text[idx:pos + 1]
    return ""


def object_host_passthrough(text):
    """True only when the object health location inherits or sets Host $http_host."""
    block = object_server_block(text)
    if not block:
        return False
    location = _location_block(block, "location = " + GATEWAY_HEALTH_PATH)
    scoped = location or block
    if "proxy_set_header Host " in scoped:
        return HOST_PASSTHROUGH in scoped
    return HOST_PASSTHROUGH in block


def host_evidence_verdict(result, expected, config_text=None):
    """Share Host evidence between the runner and the Stage 2 probe.

    Observed upstream Host and rendered object-location Host must agree when
    both are present. Missing evidence is unavailable, not a pass.
    """
    observed = None
    if isinstance(result, dict) and "upstream_host" in result:
        observed = result.get("upstream_host")
    config_ok = None
    if config_text:
        config_ok = object_host_passthrough(config_text)
    if observed is not None and config_ok is not None:
        if observed != expected or not config_ok:
            return False, "HOST_EVIDENCE_CONFLICT"
        return True, "verified"
    if observed is not None:
        if observed != expected:
            return False, "object gateway lost the Host header"
        return True, "verified"
    if config_ok is True:
        return True, "verified"
    if config_ok is False:
        return False, "rendered object location does not pass Host"
    return False, "HOST_EVIDENCE_MISSING"


def plaintext_upstream_verdict(result):
    """Distinguish a verified zero upstream count from unavailable evidence."""
    if not isinstance(result, dict) or "upstream_plaintext_count" not in result:
        return None, "unavailable"
    count = result["upstream_plaintext_count"]
    if type(count) is not int or count < 0:
        return None, "invalid"
    if count == 0:
        return True, "verified-zero"
    return False, "upstream-delivered"


def check_external_probe(probe):
    """Boolean verdicts shared with the read-only runner."""
    results = probe["results"]
    if probe.get("ca_file"):
        trust_ok = _handshake_ok(results["private_ca"])
        system_refused = _refused_verify(results["system_trust"])
        system_accepted = _handshake_ok(results["system_trust"])
        # A private CA must be refused by the system roots. A publicly trusted
        # ca_file may still be accepted by those roots.
        system_control_ok = system_refused or system_accepted
    else:
        trust_ok = _handshake_ok(results["system_trust"])
        system_refused = False
        system_control_ok = True
    health = results["gateway_health"]
    host_ok, host_reason = host_evidence_verdict(
        health, probe.get("object_host"),
        Path(probe["gateway_config"]).read_text(encoding="utf-8")
        if probe.get("gateway_config") and Path(str(probe.get("gateway_config"))).is_file()
        else None,
    )
    plain_ok, plain_reason = plaintext_upstream_verdict(results["plaintext"])
    verdict = {
        "trust_ok": trust_ok,
        "system_trust_refused": system_refused,
        "system_trust_control_ok": system_control_ok,
        "private_ca_accepted": _handshake_ok(results["private_ca"]),
        "out_of_san_refused": _san_refused(results["out_of_san"]),
        "wrong_host_421": results["wrong_host"].get("verified") is True and results["wrong_host"].get("status") == 421,
        "gateway_health_200": health.get("verified") is True and health.get("status") == 200,
        "host_passthrough_ok": host_ok,
        "host_evidence": host_reason,
        "plaintext_400": results["plaintext"].get("status") == 400,
        "plaintext_upstream_ok": plain_ok is True,
        "plaintext_upstream": plain_reason,
    }
    if "internal" in results:
        verdict["internal_404"] = results["internal"].get("verified") is True and results["internal"].get("status") == 404
    if "web_root" in results:
        root = results["web_root"]
        verdict["web_root_redirect_or_ok"] = _handshake_ok(root) and root.get("status") in (200, 302)
    return verdict


def _parse_external_args(args):
    if len(args) < 2:
        raise ExternalProbeError(
            "EXTERNAL_ARGUMENT_INVALID",
            "usage: --external-probe HOST PORT [CA] [--sni NAME] [--host-header NAME] [--object-port PORT] [--web-port PORT] [--mode MODE] [--gateway-config PATH]",
        )
    host = args[0]
    port = _port(args[1], "port")
    ca_file = None
    sni = None
    host_header = None
    object_port = None
    web_port = None
    mode = "megaui"
    gateway_config = None
    rest = list(args[2:])
    if rest and not rest[0].startswith("--"):
        ca_file = rest.pop(0)
    while rest:
        flag = rest.pop(0)
        if not rest:
            raise ExternalProbeError("EXTERNAL_ARGUMENT_INVALID", flag + " needs a value")
        value = rest.pop(0)
        if flag == "--sni":
            sni = value
        elif flag == "--host-header":
            host_header = value
        elif flag == "--object-port":
            object_port = value
        elif flag == "--web-port":
            web_port = value
        elif flag == "--mode":
            if value not in ("megaui", "storage-only"):
                raise ExternalProbeError("EXTERNAL_ARGUMENT_INVALID", "mode must be megaui or storage-only")
            mode = value
        elif flag == "--gateway-config":
            gateway_config = value
        else:
            raise ExternalProbeError("EXTERNAL_ARGUMENT_INVALID", "unknown probe flag " + flag)
    return host, port, ca_file, sni, host_header, object_port, web_port, mode, gateway_config


def dispatch(args):
    """External probe entry. Returns a process status instead of always succeeding."""
    args = list(args)
    if args and args[0] == "--external-probe":
        try:
            host, port, ca_file, sni, host_header, object_port, web_port, mode, gateway_config = _parse_external_args(args[1:])
            probe = external_probe(
                host, port, ca_file=ca_file, sni=sni, host_header=host_header,
                object_port=object_port, web_port=web_port, mode=mode, gateway_config=gateway_config,
            )
            verdict = check_external_probe(probe)
            print(json.dumps({"probe": probe, "verdict": verdict}, sort_keys=True))
            required = [
                "trust_ok", "out_of_san_refused", "wrong_host_421", "gateway_health_200",
                "plaintext_400", "host_passthrough_ok", "plaintext_upstream_ok",
            ]
            if probe.get("ca_file"):
                required.append("system_trust_control_ok")
            if "internal_404" in verdict:
                required.append("internal_404")
            return 0 if all(verdict[name] for name in required) else 1
        except ExternalProbeError as exc:
            print(json.dumps({"error": {"code": exc.code, "message": exc.message}}, sort_keys=True))
            return 2
    return main(args)


if __name__ == "__main__":
    raise SystemExit(dispatch(sys.argv[1:]))
