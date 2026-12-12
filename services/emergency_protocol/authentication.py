"""Standard-library HMAC for EM1 frame authentication."""

import hashlib
import hmac

from .constants import AUTH_DOMAIN, TAG_SIZE


class AuthenticationError(ValueError):
    """No usable key, wrong device binding, or invalid authentication tag."""


def hmac_sha256(key: bytes, message: bytes) -> bytes:
    """RFC 2104 HMAC-SHA-256 via the Python standard library."""
    if not isinstance(key, bytes) or not isinstance(message, bytes):
        raise TypeError("HMAC key and message must be bytes")
    return hmac.new(key, message, hashlib.sha256).digest()


def authentication_tag(key: bytes, frame_without_tag: bytes) -> bytes:
    if not isinstance(key, bytes) or len(key) != 32:
        raise AuthenticationError("A 32-byte radio key is required")
    return hmac_sha256(key, AUTH_DOMAIN + frame_without_tag)[:TAG_SIZE]


def verify_authentication_tag(key: bytes, frame_without_tag: bytes, tag: bytes) -> None:
    expected = authentication_tag(key, frame_without_tag)
    if not hmac.compare_digest(expected, tag):
        raise AuthenticationError("Invalid EM1 authentication tag")
