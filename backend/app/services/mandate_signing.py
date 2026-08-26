"""Ed25519 signing for delegated policies: the mandate-integrity mechanism.

A `DelegatedPolicy` functions as a signed mandate (conceptually aligned with
AP2's Intent Mandate: signed authorization scoping what an agent may spend,
set once, verified before every use). The private key exists only for the
instant of signing -- at policy-creation time, server-side, in the same
request -- and is NEVER persisted. Only the public key and the signature are
stored, so any later mutation of the stored constraints (e.g. an agent
bumping its own spend ceiling) breaks verification.

Key material crosses the schema layer as base64 strings (Pydantic renders
them in JSON mode); this module accepts base64 str or raw bytes everywhere.

This is a scoped, honest demonstration of mandate integrity -- a signed,
tamper-evident authorization envelope. It is NOT OAuth2 delegation, NOT W3C
Verifiable Credentials, and NOT a claim of AP2 compliance.
"""

import json
from base64 import b64decode, standard_b64encode
from datetime import UTC, datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.schemas.transaction import DelegatedPolicy


def generate_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    """Fresh Ed25519 keypair. The private key must never touch the database."""
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def public_key_bytes(public_key: Ed25519PublicKey) -> bytes:
    """Raw 32-byte encoding used in the DB (LargeBinary) and under the base64 wire form."""
    return public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)


def canonical_policy_bytes(policy: DelegatedPolicy) -> bytes:
    """Deterministic byte string over exactly the fields the mandate scopes.

    Sorted keys, compact separators, UTC-normalized timestamp -- so the same
    logical policy always produces the same bytes regardless of field order or
    tz representation, making verification reproducible.
    """
    expires: datetime = policy.expires_at
    if expires.tzinfo is None:  # naive means UTC, same convention as policy_engine
        expires = expires.replace(tzinfo=UTC)
    payload = {
        "allowed_categories": sorted(policy.allowed_categories),
        "allowed_merchant_verified_only": bool(policy.allowed_merchant_verified_only),
        "expires_at": expires.astimezone(UTC).isoformat(),
        "max_transaction_amount": float(policy.max_transaction_amount),
        "max_transactions": int(policy.max_transactions),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def sign_mandate(policy: DelegatedPolicy, private_key: Ed25519PrivateKey) -> bytes:
    """Sign the canonical mandate bytes."""
    return private_key.sign(canonical_policy_bytes(policy))


def verify_mandate(
    policy: DelegatedPolicy,
    signature: bytes | str | None = None,
    public_key: bytes | str | None = None,
) -> bool:
    """Re-canonicalize and verify. SECURITY FEED: returns False on ANY
    malformed input, tampered field, wrong key, or absent material -- it must
    never raise past the policy engine.

    Defaults to the key/signature carried on the policy itself; explicit
    arguments override (used to test mismatched keys).
    """
    try:
        sig = signature if signature is not None else policy.signature
        key = public_key if public_key is not None else policy.public_key
        if isinstance(sig, str):
            sig = b64decode(sig, validate=True)
        if isinstance(key, str):
            key = b64decode(key, validate=True)
        if not isinstance(sig, bytes | bytearray) or not isinstance(key, bytes | bytearray):
            return False
        verify_key = Ed25519PublicKey.from_public_bytes(bytes(key))
        verify_key.verify(bytes(sig), canonical_policy_bytes(policy))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def self_signed(policy: DelegatedPolicy) -> DelegatedPolicy:
    """Generate a keypair, sign the policy, attach public key + signature.

    Server-side creation convenience for the demo path (and tests): models
    the delegator setting their own limits once; the private key is dropped
    on return and only the public material persists.
    """
    private_key, public_key = generate_keypair()
    signature = sign_mandate(policy, private_key)
    return policy.model_copy(
        update={
            "public_key": standard_b64encode(public_key_bytes(public_key)).decode(),
            "signature": standard_b64encode(signature).decode(),
        }
    )
