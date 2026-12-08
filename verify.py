"""
HMAC-SHA256 signature verification for incoming webhooks.

Two properties matter here and are easy to get subtly wrong:

1. We must hash the RAW request bytes, not a re-parsed/re-serialized JSON
   object. The sender computed their signature over the exact bytes they
   put on the wire. If we json.loads() the body and later json.dumps() it
   again before hashing, whitespace, key ordering, float formatting, or
   unicode escaping can change even though the JSON is "semantically" the
   same -- and that changes the hash. A perfectly legitimate request would
   then look tampered with. So signature verification must happen against
   request.get_data() (raw bytes) BEFORE any JSON parsing.

2. We must compare digests in constant time. A naive `==` string comparison
   short-circuits at the first differing character, so the comparison time
   is proportional to how many leading characters are correct. An attacker
   who can measure response latency precisely enough could exploit that to
   recover a valid signature one byte at a time (a timing attack).
   hmac.compare_digest() runs in an amount of time that depends only on the
   length of the inputs, not on where they first differ, so it leaks no
   timing information.
"""
from __future__ import annotations

import hmac
import hashlib
from typing import Optional


class InvalidSignatureError(Exception):
    """Raised when a webhook signature is missing or structurally malformed.

    This is distinct from "the signature didn't match" (which is a normal,
    expected outcome for a spoofed or tampered request and is returned as a
    boolean False). InvalidSignatureError means there was nothing valid to
    even compare -- e.g. the header was absent entirely.
    """


def compute_signature(raw_body: bytes, secret: str) -> str:
    """Compute the hex-encoded HMAC-SHA256 digest of raw_body using secret."""
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify_signature(raw_body: bytes, signature_header: Optional[str], secret: str) -> bool:
    """
    Verify an incoming webhook's HMAC-SHA256 signature.

    Args:
        raw_body: The exact, unparsed request body bytes.
        signature_header: The value of the signature header, expected in
            the common "sha256=<hex>" format (a bare hex digest is also
            accepted).
        secret: The shared secret used to sign the payload.

    Returns:
        True if the signature matches.
        False if a well-formed signature was present but did not match
        (this is the "tampered payload" / "wrong secret" case).

    Raises:
        InvalidSignatureError: if the header is missing, or is not a
            64-character hex string, since there's nothing meaningful to
            compare in that case.
    """
    if not signature_header:
        raise InvalidSignatureError("Missing signature header")

    if "=" in signature_header:
        algo, _, provided_hex = signature_header.partition("=")
        if algo != "sha256":
            raise InvalidSignatureError(f"Unsupported signature algorithm: {algo!r}")
    else:
        provided_hex = signature_header

    if len(provided_hex) != 64:
        raise InvalidSignatureError("Malformed signature: expected 64 hex characters")

    try:
        bytes.fromhex(provided_hex)
    except ValueError:
        raise InvalidSignatureError("Malformed signature: not valid hex")

    expected_hex = compute_signature(raw_body, secret)

    # hmac.compare_digest, NOT ==, to avoid leaking timing information.
    return hmac.compare_digest(expected_hex, provided_hex)
