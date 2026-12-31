"""Pure Python RFC 8032 Ed25519 for the cutover grant receipt (DL-110).

The installer must sign and verify cutover grants on hosts whose `openssl`
build has no `ed25519` subcommand (macOS LibreSSL 3.3.6 ships one without it).
This module is a dependency-free RFC 8032 implementation: key derivation from
a 32-byte seed, deterministic signing and verification. Field arithmetic runs
on the twisted Edwards curve 25519 with big integers only.
"""
from __future__ import annotations

import base64
import hashlib
import os

FIELD_P = 2 ** 255 - 19
GROUP_L = 2 ** 252 + 27742317777372353535851937790883648493
SEED_BYTES = 32
PUBLIC_KEY_BYTES = 32
SIGNATURE_BYTES = 64
SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


def _sha512(data):
    return hashlib.sha512(data).digest()


def _modp_inv(value):
    return pow(value % FIELD_P, FIELD_P - 2, FIELD_P)


_D = (-121665 * _modp_inv(121666)) % FIELD_P
_I = pow(2, (FIELD_P - 1) // 4, FIELD_P)


def _xrecover(y):
    xx = (y * y - 1) * _modp_inv(_D * y * y + 1)
    x = pow(xx % FIELD_P, (FIELD_P + 3) // 8, FIELD_P)
    if (x * x - xx) % FIELD_P != 0:
        x = (x * _I) % FIELD_P
    if x % 2 != 0:
        x = FIELD_P - x
    return x


_BY = (4 * _modp_inv(5)) % FIELD_P
_BX = _xrecover(_BY)
BASE_POINT = (_BX % FIELD_P, _BY, 1, (_BX * _BY) % FIELD_P)
IDENTITY = (0, 1, 1, 0)


def _extended(point):
    """Lift an affine ``(x, y)`` pair into extended coordinates."""
    x, y = point
    return (x % FIELD_P, y % FIELD_P, 1, (x * y) % FIELD_P)


def point_add(first, second):
    """Add two points in extended coordinates on the twisted Edwards curve."""
    x1, y1, z1, t1 = first
    x2, y2, z2, t2 = second
    a_value = ((y1 - x1) * (y2 - x2)) % FIELD_P
    b_value = ((y1 + x1) * (y2 + x2)) % FIELD_P
    c_value = (t1 * 2 * _D * t2) % FIELD_P
    d_value = (z1 * 2 * z2) % FIELD_P
    e_value = (b_value - a_value) % FIELD_P
    f_value = (d_value - c_value) % FIELD_P
    g_value = (d_value + c_value) % FIELD_P
    h_value = (b_value + a_value) % FIELD_P
    return (
        (e_value * f_value) % FIELD_P,
        (g_value * h_value) % FIELD_P,
        (f_value * g_value) % FIELD_P,
        (e_value * h_value) % FIELD_P,
    )


def point_double(point):
    x1, y1, z1, _t1 = point
    a_value = (x1 * x1) % FIELD_P
    b_value = (y1 * y1) % FIELD_P
    c_value = (2 * z1 * z1) % FIELD_P
    h_value = (a_value + b_value) % FIELD_P
    e_value = (h_value - ((x1 + y1) * (x1 + y1))) % FIELD_P
    g_value = (a_value - b_value) % FIELD_P
    f_value = (c_value + g_value) % FIELD_P
    return (
        (e_value * f_value) % FIELD_P,
        (g_value * h_value) % FIELD_P,
        (f_value * g_value) % FIELD_P,
        (e_value * h_value) % FIELD_P,
    )


def scalar_mult(point, scalar):
    """Double-and-add scalar multiplication in extended coordinates."""
    result = IDENTITY
    addend = point if len(point) == 4 else _extended(point)
    value = int(scalar)
    while value > 0:
        if value & 1:
            result = point_add(result, addend)
        addend = point_double(addend)
        value >>= 1
    return result


def to_affine(point):
    x_value, y_value, z_value, _t_value = point
    if z_value == 0:
        raise ValueError("ED25519_POINT_ZERO")
    z_inv = _modp_inv(z_value)
    return ((x_value * z_inv) % FIELD_P, (y_value * z_inv) % FIELD_P)


def encode_point(point):
    x, y = to_affine(point) if len(point) == 4 else point
    bits = y | ((x & 1) << 255)
    return bits.to_bytes(32, "little")


def _on_curve(point):
    x, y = point
    left = (-x * x + y * y) % FIELD_P
    right = (1 + _D * x * x * y * y) % FIELD_P
    return left == right


def is_small_order(point):
    """True when the point has order dividing the cofactor 8."""
    lifted = point if len(point) == 4 else _extended(point)
    try:
        affine = to_affine(scalar_mult(lifted, 8))
    except ValueError:
        return True
    return affine == (0, 1)


def decode_point(data):
    if len(data) != 32:
        raise ValueError("ED25519_POINT_LENGTH")
    bits = int.from_bytes(data, "little")
    sign = (bits >> 255) & 1
    y = bits & ((1 << 255) - 1)
    if y >= FIELD_P:
        raise ValueError("ED25519_POINT_RANGE")
    x = _xrecover(y)
    if x == 0 and sign == 1:
        raise ValueError("ED25519_POINT_SIGN")
    if (x & 1) != sign:
        x = FIELD_P - x
    point = (x, y)
    if not _on_curve(point):
        raise ValueError("ED25519_POINT_CURVE")
    if encode_point(point) != bytes(data):
        raise ValueError("ED25519_POINT_CANONICAL")
    return point


def _secret_scalar(seed):
    if len(seed) != SEED_BYTES:
        raise ValueError("ED25519_SEED_LENGTH")
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def _sha512_mod_l(data):
    return int.from_bytes(_sha512(data), "little") % GROUP_L


def public_key_from_seed(seed):
    """Derive the 32-byte public key from a 32-byte seed."""
    scalar, _prefix = _secret_scalar(seed)
    return encode_point(scalar_mult(BASE_POINT, scalar))


def generate_seed():
    """A fresh 32-byte private seed from the operating system entropy pool."""
    return os.urandom(SEED_BYTES)


def sign(seed, message):
    """RFC 8032 deterministic signature (64 bytes) over ``message``."""
    scalar, prefix = _secret_scalar(seed)
    public_key = encode_point(scalar_mult(BASE_POINT, scalar))
    nonce = _sha512_mod_l(prefix + bytes(message))
    r_point = encode_point(scalar_mult(BASE_POINT, nonce))
    challenge = _sha512_mod_l(r_point + public_key + bytes(message))
    s_value = (nonce + challenge * scalar) % GROUP_L
    return r_point + s_value.to_bytes(32, "little")


def verify(public_key, message, signature):
    """True when ``signature`` is a valid RFC 8032 signature under ``public_key``."""
    if len(public_key) != PUBLIC_KEY_BYTES or len(signature) != SIGNATURE_BYTES:
        return False
    try:
        point_a = decode_point(public_key)
        point_r = decode_point(signature[:32])
    except ValueError:
        return False
    s_value = int.from_bytes(signature[32:], "little")
    if s_value >= GROUP_L:
        return False
    if is_small_order(point_a) or is_small_order(point_r):
        return False
    challenge = _sha512_mod_l(signature[:32] + public_key + bytes(message))
    left = scalar_mult(BASE_POINT, s_value)
    right = point_add(_extended(point_r), scalar_mult(point_a, challenge))
    return to_affine(left) == to_affine(right)


def encode_public_key_pem(public_key):
    """SubjectPublicKeyInfo PEM block for the raw 32-byte public key."""
    if len(public_key) != PUBLIC_KEY_BYTES:
        raise ValueError("ED25519_PUBLIC_KEY_LENGTH")
    body = base64.b64encode(SPKI_PREFIX + public_key).decode("ascii")
    return "-----BEGIN PUBLIC KEY-----\n%s\n-----END PUBLIC KEY-----\n" % body


def decode_public_key_pem(pem):
    """Recover the raw 32-byte public key from a SubjectPublicKeyInfo PEM."""
    lines = [line.strip() for line in str(pem).splitlines()
             if line.strip() and not line.startswith("-----")]
    raw = base64.b64decode("".join(lines))
    if len(raw) != len(SPKI_PREFIX) + PUBLIC_KEY_BYTES or not raw.startswith(SPKI_PREFIX):
        raise ValueError("ED25519_PUBLIC_KEY_ALGORITHM")
    return raw[len(SPKI_PREFIX):]


def public_key_fingerprint(public_key):
    """`source_grant_key_sha256`: SHA-256 of the raw 32-byte public key."""
    if isinstance(public_key, str):
        public_key = decode_public_key_pem(public_key)
    if len(public_key) != PUBLIC_KEY_BYTES:
        raise ValueError("ED25519_PUBLIC_KEY_LENGTH")
    return hashlib.sha256(public_key).hexdigest()
