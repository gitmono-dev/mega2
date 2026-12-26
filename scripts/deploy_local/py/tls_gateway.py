"""TLS gateway preflight, atomic custom material publication and custom overlay rendering."""

from __future__ import annotations

import atexit
import base64
from contextlib import ExitStack, contextmanager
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
import stat
import subprocess
import sys
import tempfile
import threading

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema
from deploy_local.py import secrets_mgr as sm


_TARGETS = {"cert_file": "server.crt", "key_file": "key.pem", "ca_file": "ca.crt"}
_PENDING_ACTIVATION_NAME = ".tls-activation.pending.json"
_PENDING_ACTIVATION_VERSION = 1
_COMMITTED_STATE_NAME = ".tls-committed.json"
_GATEWAY_LOCK_NAME = ".tls-gateway.lock"
_STAGING_MARKER_NAME = ".tls-staging.json"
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
    if str(absp) in ("/", "//"):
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


def _overlay_source_paths(dest_path, *, strict=False):
    """Collect resolved host bind paths from an overlay relative to the overlay directory."""
    dest_path = Path(dest_path)
    found = set()
    if not os.path.lexists(dest_path):
        return found
    if not dest_path.is_file() or dest_path.is_symlink():
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        return found
    try:
        overlay_dir = Path(schema._safe_abspath(str(dest_path))).parent
        document = json.loads(dest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, schema.ConfigError):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED") from None
        return found
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        if strict:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
        return found
    for service in services.values():
        if not isinstance(service, dict):
            if strict:
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            continue
        svc_volumes = service.get("volumes")
        if svc_volumes is None:
            continue
        if not isinstance(svc_volumes, list):
            if strict:
                raise sm.Refusal("TLS_RECOVERY_FAILED")
            continue
        for volume in svc_volumes:
            is_bind, src_path, _is_ro, invalid = _parse_overlay_bind_entry(volume, overlay_dir)
            if invalid or (is_bind and src_path is None):
                if strict:
                    raise sm.Refusal("TLS_RECOVERY_FAILED")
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
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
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


def init_install_lock(gateway_dir, install_lock=None):
    """Create the canonical project gateway directory and 0600 install.lock safely."""
    root = _require_real_gateway_dir(gateway_dir, create=True, chmod_dir=True)
    lock_p = (
        _resolve_gateway_member_path(
            _require_nonempty_path(install_lock), gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
        if install_lock is not None
        else (root / "install.lock")
    )
    fd = _open_safe_install_lock_rw(lock_p, gateway_root=root)
    os.close(fd)
    return {"gateway_dir": str(root), "install_lock": str(lock_p)}


@contextmanager
def _tls_operation_locks(gateway_dir, *, install_lock=None, in_install_lock=False, install_lock_fd=None):
    """Acquire install.lock (non-blocking) before .tls-gateway.lock in fixed lock order."""
    root = _require_real_gateway_dir(gateway_dir, create=False)
    explicit_lock = (
        _resolve_gateway_member_path(
            _require_nonempty_path(install_lock), gateway_root=root, invalid_code="TLS_FILE_UNREADABLE"
        )
        if install_lock is not None
        else None
    )
    verified_real = None
    if in_install_lock:
        if install_lock_fd is None:
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        verified_real = _verify_inherited_install_lock_fd(root, install_lock_fd, explicit_lock=explicit_lock)
    elif install_lock_fd is not None:
        raise sm.Refusal("TLS_ARGUMENT_INVALID")

    root = _require_real_gateway_dir(root, create=True, chmod_dir=True)

    with ExitStack() as stack:
        held_realpaths = set()
        while True:
            stack.close()
            held_realpaths = {verified_real} if verified_real is not None else set()
            candidates = []
            if explicit_lock is not None:
                candidates.append((explicit_lock, True))
            recorded = _peek_pending_install_lock(root)
            if recorded is not None:
                candidates.append((recorded, False))
            candidates.append((root / "install.lock", True))
            candidates.append((root.parent / "install.lock", False))

            for cand, create_if_missing in candidates:
                cand = _resolve_gateway_member_path(cand, gateway_root=root, invalid_code="TLS_FILE_UNREADABLE")
                if cand.is_symlink():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                if not cand.exists():
                    if not create_if_missing:
                        continue
                elif not cand.is_file():
                    raise sm.Refusal("TLS_FILE_UNREADABLE")
                real = os.path.realpath(cand) if cand.exists() else None
                if real is not None and real in held_realpaths:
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
                real = os.path.realpath(cand)
                if real in held_realpaths:
                    handle.close()
                    continue
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    handle.close()
                    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise sm.Refusal("TLS_GATEWAY_BUSY") from None
                    raise
                stack.enter_context(handle)
                held_realpaths.add(real)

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
    if set(data.keys()) != {"current", "previous", "replaced_sources"}:
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    current = data["current"]
    previous = data["previous"]
    replaced = data["replaced_sources"]
    if current is not None and (not isinstance(current, str) or not current.strip()):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if previous is not None and (not isinstance(previous, str) or not previous.strip()):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if not isinstance(replaced, list) or not all(isinstance(item, str) and bool(item.strip()) for item in replaced):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
    if current is None and (previous is not None or not replaced):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")

    releases_dir = Path(root) / "tls-releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir() or not _is_within_dir(releases_dir, root):
        raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")

    def _validate_release_ref(raw_ref):
        ref_path = Path(raw_ref)
        if not ref_path.is_absolute() or ref_path.is_symlink():
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        verified = _verified_release_dir_candidate(releases_dir, ref_path)
        if verified is None:
            raise sm.Refusal("TLS_COMMITTED_STATE_INVALID")
        return str(verified)

    return {
        "current": _validate_release_ref(current) if current is not None else None,
        "previous": _validate_release_ref(previous) if previous is not None else None,
        "replaced_sources": [_validate_release_ref(item) for item in replaced],
    }


def _release_dirs_from_paths(releases_dir, paths):
    releases_path = Path(releases_dir)
    if releases_path.is_symlink() or not releases_path.is_dir():
        return []
    releases_resolved = releases_path.resolve()
    found = []
    for raw in paths:
        try:
            raw_path = Path(raw)
            if raw_path.is_symlink() or not _is_within_dir(raw_path, releases_path):
                continue
            candidate = raw_path.resolve()
        except OSError:
            continue
        try:
            rel = candidate.relative_to(releases_resolved)
        except ValueError:
            continue
        if rel.parts:
            rel_candidate = releases_path / rel.parts[0]
            if rel_candidate.is_symlink():
                continue
            top = str(rel_candidate.resolve())
            if top not in found:
                found.append(top)
    return found


def _overlay_release_dirs(gateway_dir, overlay_path):
    root = Path(gateway_dir)
    if root.is_symlink() or not root.is_dir():
        return []
    releases_dir = root / "tls-releases"
    if releases_dir.is_symlink() or not releases_dir.is_dir() or not _is_within_dir(releases_dir, root):
        return []
    return _release_dirs_from_paths(releases_dir, _overlay_source_paths(overlay_path))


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


def _is_within_dir(candidate, parent):
    try:
        cand_path = Path(candidate)
        parent_path = Path(parent)
        if parent_path.is_symlink() or cand_path.is_symlink():
            return False
        parent_checked = _resolve_gateway_member_path(parent_path, allow_home_symlink=True)
        cand_checked = _resolve_gateway_member_path(cand_path, gateway_root=parent_checked, allow_home_symlink=True)
        cand_res = cand_checked.resolve()
        parent_res = parent_checked.resolve()
    except (OSError, sm.Refusal, schema.ConfigError):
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
            if not isinstance(k, str) or "/" in k or not _validate_sha256_hex(v):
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


def _release_files_verified(directory, expected_digests):
    directory = Path(directory)
    if _dir_digests(directory) != expected_digests:
        return False
    key_path = directory / "key.pem"
    if not key_path.is_file() or key_path.is_symlink():
        return False
    return stat.S_IMODE(key_path.lstat().st_mode) == 0o600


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
        try:
            referenced = _overlay_source_paths(root / "deploy-local.compose.yml", strict=True)
        except sm.Refusal:
            referenced = None
        if referenced is not None:
            for rel_child in list(releases_dir.iterdir()):
                if rel_child.is_symlink() or not rel_child.is_dir() or rel_child.name.startswith("prev-"):
                    continue
                _sweep_disposable_candidate_under_lock(rel_child, skip_referenced=referenced)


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
    live = _digests_without_staging_marker(directory)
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
    live = _digests_without_staging_marker(directory)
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
        _sweep_stale_staging_dirs_unlocked(root)
        return {"recovered": False}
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
            and _release_files_verified(release_dir, v["expected_tls"])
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
            and _release_files_verified(release_dir, v["expected_tls"])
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
    _sweep_stale_staging_dirs_unlocked(root)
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
        if not _release_files_verified(v["release_dir"], v["expected_tls"]):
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
        )


def _verified_release_dir_candidate(releases_dir, candidate):
    try:
        releases_path = Path(releases_dir)
        if releases_path.is_symlink() or not releases_path.is_dir():
            return None
        releases_res = releases_path.resolve()
        cand_path = Path(candidate)
        if cand_path.is_symlink() or not _is_within_dir(cand_path, releases_path):
            return None
        cand_res = cand_path.resolve()
        rel = cand_res.relative_to(releases_res)
    except OSError:
        return None
    except ValueError:
        return None
    if len(rel.parts) != 1 or rel.parts[0].startswith("prev-") or rel.parts[0].startswith("."):
        return None
    if not cand_res.is_dir() or cand_res.is_symlink():
        return None
    marker_path = cand_res / _STAGING_MARKER_NAME
    if marker_path.exists() or marker_path.is_symlink():
        return None
    cert_path = cand_res / "server.crt"
    key_path = cand_res / "key.pem"
    if (
        not cert_path.is_file()
        or cert_path.is_symlink()
        or not key_path.is_file()
        or key_path.is_symlink()
        or stat.S_IMODE(key_path.lstat().st_mode) != 0o600
    ):
        return None
    return cand_res


def _verified_overlay_release_dir(root, overlay_path):
    """Extract an unambiguous release dir from both `:ro` cert/key mounts in `overlay_path`."""
    overlay = Path(overlay_path)
    if not overlay.is_file() or overlay.is_symlink():
        return None
    try:
        overlay_dir = Path(schema._safe_abspath(str(overlay))).parent
        document = json.loads(overlay.read_text(encoding="utf-8"))
    except (OSError, ValueError, schema.ConfigError):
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
    if releases_path.is_symlink() or not releases_path.is_dir() or not _is_within_dir(releases_path, root):
        return None
    releases_dir = releases_path.resolve()
    expected_targets = {
        "/etc/mega-tls/server.crt": "server.crt",
        "/etc/mega-tls/key.pem": "key.pem",
    }
    matched_releases = {}
    for volume in volumes:
        norm_target, invalid = _extract_volume_target_norm(volume)
        if invalid:
            return None
        if _is_target_within_prefix(norm_target, "/etc/mega-tls"):
            if norm_target not in expected_targets or not isinstance(volume, dict):
                return None
            target = norm_target
        else:
            continue
        if volume.get("type") != "bind" or volume.get("read_only") is not True or target in matched_releases:
            return None
        src_path = _resolve_overlay_bind_source(volume.get("source"), overlay_dir)
        if src_path is None:
            return None
        try:
            if src_path.is_symlink() or not _is_within_dir(src_path, releases_path):
                return None
            src_res = src_path.resolve()
            rel = src_res.relative_to(releases_dir)
        except (OSError, ValueError):
            return None
        if len(rel.parts) != 2 or rel.parts[1] != expected_targets[target]:
            return None
        rel_dir = _verified_release_dir_candidate(releases_path, releases_path / rel.parts[0])
        if rel_dir is None:
            return None
        matched_releases[target] = rel_dir
    if set(matched_releases) != set(expected_targets):
        return None
    unique_releases = set(matched_releases.values())
    if len(unique_releases) != 1:
        return None
    release_dir = next(iter(unique_releases))
    if not _overlay_tls_mounts_all_readonly(root, overlay, document, release_id=release_dir.name):
        return None
    return release_dir


def _is_prunable_release_entry(releases_dir, candidate):
    """Return True only for installer-generated release dirs or verified disposable staging dirs."""
    if candidate.is_symlink() or not candidate.is_dir():
        return False
    if _is_disposable_staging_dir(candidate):
        return True
    if not _RELEASE_DIR_NAME_RE.fullmatch(candidate.name):
        return False
    if candidate.name not in _load_release_ownership(releases_dir):
        # No positive ownership evidence: an unknown 32-hex directory is never
        # recursively deleted, even with server.crt and a 0600 key.pem inside.
        return False
    if _verified_release_dir_candidate(releases_dir, candidate) is None:
        return False
    try:
        entries = list(candidate.iterdir())
    except OSError:
        return False
    allowed = {"server.crt", "key.pem", "ca.crt"}
    names = set()
    for item in entries:
        if item.is_symlink() or not item.is_file() or item.name not in allowed:
            return False
        names.add(item.name)
    return "server.crt" in names and "key.pem" in names


_PREV_LEDGER_NAME = ".prev-ownership.json"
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
        if not (isinstance(name, str) and _RELEASE_DIR_NAME_RE.fullmatch(name) and _validate_sha256_hex(key_sha)):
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
    entry so a later prune can retry.
    """
    live = _dir_digests(directory)
    if live is None:
        return False
    recorded = entry.get("files")
    if isinstance(recorded, dict):
        return live != recorded
    key_sha = live.get("key.pem")
    if key_sha != entry.get("key_sha256"):
        return True
    return bool(set(live) - {"server.crt", "key.pem", "ca.crt"})


def _record_release_ownership(releases_dir, release_dir):
    """Persist positive ownership evidence when a release is published."""
    releases_dir = Path(releases_dir)
    release_dir = Path(release_dir)
    if not _RELEASE_DIR_NAME_RE.fullmatch(release_dir.name):
        return
    files = _dir_digests(release_dir)
    if isinstance(files, dict) and _STAGING_MARKER_NAME in files:
        files = {name: digest for name, digest in files.items() if name != _STAGING_MARKER_NAME}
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


def _prune_tls_releases_unlocked(gateway_dir, active_release=None, overlay_path=None, *, commit=True):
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
    active = _verified_overlay_release_dir(root, overlay_path)
    if active is None:
        raise sm.Refusal("TLS_RECOVERY_FAILED")
    if active_release is not None:
        explicit_active = _verified_release_dir_candidate(releases, active_release)
        if explicit_active is None or explicit_active != active:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
    durable_overlay = root / "deploy-local.compose.yml"
    if os.path.lexists(durable_overlay):
        durable_active = _verified_overlay_release_dir(root, durable_overlay)
        if durable_active is None or durable_active != active:
            raise sm.Refusal("TLS_RECOVERY_FAILED")
    referenced = _overlay_source_paths(overlay_path, strict=True)
    if os.path.lexists(durable_overlay):
        referenced |= _overlay_source_paths(durable_overlay, strict=True)

    committed = _load_committed_state(root)
    committed_cur = committed.get("current")
    committed_prev = committed.get("previous")
    replaced_sources = committed.get("replaced_sources") or []
    active_str = str(active) if active is not None else None

    keep = set()
    if active is not None:
        keep.add(active)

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
        _write_json_atomic(
            root / _COMMITTED_STATE_NAME,
            {"current": active_str, "previous": new_prev, "replaced_sources": []},
        )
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

    prune_errors = False
    stale_release_names = []
    retired_release_names = []
    ownership_by_name = {entry["name"]: entry for entry in _load_release_ownership_entries(releases)}
    for child in list(releases.iterdir()):
        entry = ownership_by_name.get(child.name)
        if entry is not None and child.is_dir() and not child.is_symlink():
            try:
                resolved_child = child.resolve()
            except OSError:
                resolved_child = child
            if resolved_child not in keep and _release_ownership_mismatch(child, entry):
                stale_release_names.append(child.name)
                continue
        if not _is_prunable_release_entry(releases, child):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            resolved = child
        if resolved in keep or _path_is_referenced(child, referenced):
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
            if name not in present_names and name not in stale_release_names and name not in retired_release_names:
                retired_release_names.append(name)
    retire_names = []
    for name in stale_release_names + retired_release_names:
        if name not in retire_names:
            retire_names.append(name)
    if retire_names:
        _retire_release_ownership_names(releases, retire_names)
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
        if tls_dir.exists():
            _verify_owned_active_tls_dir(tls_dir)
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
        and _release_files_verified(release_dir, v["expected_tls_digests"])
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
                expected_cleanup = None
                if pending_record is not None:
                    expected_cleanup = pending_record.get("expected_tls_digests")
                if expected_cleanup is None:
                    expected_cleanup = published.get("digests")
                _remove_candidate_if_unchanged(published["release_dir"], expected_cleanup, referenced)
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

    def secret(name):
        file = root / name
        if not file.exists():
            fd, tmp = tempfile.mkstemp(dir=root)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(secrets.token_hex(32) + "\n")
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
    env("mega2", MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3key)
    if web:
        admin_token = secret("admin-token")
        env("mega2", MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=admin_token)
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
        services["mega2"]["volumes"] = [
            _gateway_bind_mount(profile, "/etc/mega2/config.gateway.toml"),
            _gateway_bind_mount(root / "push-token", "/run/secrets/mega2-push-token"),
        ]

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
    _write_gateway_file(conf, "\n".join(blocks))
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
            prior_tls = _tls_snapshot(root / "tls")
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
                services = build_gateway_overlay_services(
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

                overlay_bytes = (json.dumps({"services": services}, indent=2) + "\n").encode("utf-8")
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
    }
    if preflight.get("ca_fingerprint_sha256"):
        result["ca_fingerprint_sha256"] = preflight["ca_fingerprint_sha256"]
    return result


def _emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")


def _parse_flags(args, *, bool_flags=()):
    options = {}
    flags = set()
    bool_set = set(bool_flags)
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("--"):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        name = token[2:]
        if name in bool_set:
            flags.add(name)
            index += 1
            continue
        if index + 1 >= len(args):
            raise sm.Refusal("TLS_ARGUMENT_INVALID")
        options[name] = args[index + 1]
        index += 2
    return (options, flags) if bool_flags else options


def _parse_install_lock_args(options, flags):
    install_lock_arg = (
        _require_nonempty_path(options["install-lock"])
        if "install-lock" in options
        else None
    )
    in_install_lock = "in-install-lock" in flags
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
        if command == "init-install-lock":
            options = _parse_flags(args[1:])
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg = _require_nonempty_path(options["install-lock"]) if "install-lock" in options else None
            _emit(init_install_lock(gateway_dir_arg, install_lock=install_lock_arg))
            return 0
        if command == "resolve-tls":
            options = _parse_flags(args[1:])
            resolved = resolve_tls_from_state(config_path=options.get("config") or None)
            _emit(resolved)
            return 0
        if command == "custom-preflight":
            options = _parse_flags(args[1:])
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
        if command == "prune-releases":
            options, flags = _parse_flags(args[1:], bool_flags=("in-install-lock",))
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            overlay_arg = _require_nonempty_path(options.get("overlay"))
            active_release_arg = (
                _require_nonempty_path(options["release"]) if "release" in options else None
            )
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options, flags)
            report = prune_tls_releases(
                gateway_dir_arg,
                active_release_arg,
                overlay_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "recover-gateway":
            options, flags = _parse_flags(args[1:], bool_flags=("in-install-lock",))
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options, flags)
            report = recover_pending_tls_activation(
                gateway_dir_arg,
                install_lock=install_lock_arg,
                in_install_lock=in_install_lock,
                install_lock_fd=install_lock_fd,
            )
            _emit(report)
            return 0
        if command == "finalize-gateway":
            options, flags = _parse_flags(args[1:], bool_flags=("in-install-lock",))
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            overlay_arg = _require_nonempty_path(options["overlay"]) if "overlay" in options else None
            tx_id_arg = _require_nonempty_text(options["tx-id"]) if "tx-id" in options else None
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options, flags)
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
            options, flags = _parse_flags(args[1:], bool_flags=("in-install-lock",))
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options, flags)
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
            options, flags = _parse_flags(args[1:], bool_flags=("defer-finalize", "in-install-lock"))
            gateway_dir_arg = _require_nonempty_path(options.get("gateway-dir"))
            defer_finalize = "defer-finalize" in flags
            if defer_finalize:
                durable_dest_arg = _require_nonempty_path(options.get("durable-dest"))
            elif "durable-dest" in options:
                durable_dest_arg = _require_nonempty_path(options["durable-dest"])
            else:
                durable_dest_arg = None
            install_lock_arg, in_install_lock, install_lock_fd = _parse_install_lock_args(options, flags)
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
        sys.stderr.write(json.dumps({"error": {"code": refusal.code}}, sort_keys=True) + "\n")
        return 2
    except schema.ConfigError as error:
        sys.stderr.write(json.dumps(error.as_dict(), sort_keys=True) + "\n")
        return 2
    except (KeyError, ValueError) as exc:
        sys.stderr.write(json.dumps({"error": {"code": "TLS_ARGUMENT_INVALID", "message": str(exc)}}, sort_keys=True) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
