"""Mandate integrity: Ed25519-signed delegated policies.

The policy is a signed mandate (AP2 Intent-Mandate analog): signed once at
creation, verified before every use. These tests pin the security contract:

- a valid signature authorizes;
- ANY tampering with a signed field after the fact fails with
  `mandate_signature_invalid`, BEFORE any other rule runs;
- malformed/missing key material returns False without raising -- this
  function feeds the policy engine, it must never throw past it;
- with a valid signature, every pre-existing rule still fires unchanged.
"""

import base64
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import AuditEventModel, DelegatedPolicyModel
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import mandate_signing, policy_engine, razorpay_client
from app.services.transaction_controller import execute

MERCHANT = "m-techbazaar"
VARIANT = "V-LP-TB-01-BASE"  # LP-TB-01 base config: 12 seeded units


def make_policy(**overrides) -> DelegatedPolicy:
    defaults = dict(
        id="delegation-mandate",
        max_transaction_amount=60000.0,
        allowed_categories=["laptops"],
        allowed_merchant_verified_only=True,
        max_transactions=1,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return mandate_signing.self_signed(DelegatedPolicy(**(defaults | overrides)))


def make_action(**overrides) -> ProposedAction:
    defaults = dict(
        variant_id=VARIANT,
        product_id="LP-TB-01",
        amount=52990.0,
        category="laptops",
        merchant_id=MERCHANT,
        merchant_verified=True,
    )
    return ProposedAction(**(defaults | overrides))


# --- signing primitives ---------------------------------------------------------


def test_sign_then_verify_roundtrip() -> None:
    policy = make_policy()
    assert policy.public_key is not None and len(base64.b64decode(policy.public_key)) == 32
    assert policy.signature is not None and len(base64.b64decode(policy.signature)) == 64
    assert mandate_signing.verify_mandate(policy) is True


def test_canonical_bytes_are_deterministic_across_representations() -> None:
    """Same logical policy, different construction order / tz spelling /
    category order -> identical canonical bytes -> signature still verifies."""
    a = make_policy()
    b = mandate_signing.self_signed(
        DelegatedPolicy(
            expires_at=a.expires_at,
            max_transactions=1,
            allowed_merchant_verified_only=True,
            allowed_categories=["laptops"],  # single-element: order irrelevant
            max_transaction_amount=60000.0,
            id="delegation-mandate",
        )
    )
    assert mandate_signing.canonical_policy_bytes(a) == mandate_signing.canonical_policy_bytes(b)
    assert mandate_signing.verify_mandate(a) is True
    assert mandate_signing.verify_mandate(b) is True


def test_canonical_bytes_cover_only_mandate_scoped_fields() -> None:
    """The policy `id` is addressing, not a scoped constraint: changing it
    alone does not invalidate the mandate."""
    a = make_policy()
    renamed = a.model_copy(update={"id": "delegation-elsewhere"})
    assert mandate_signing.verify_mandate(renamed) is True


# --- tamper evidence ------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_transaction_amount", 999_999.0),  # the headline demo: self-granted raise
        ("allowed_categories", ["anything"]),  # allowlist widened
        ("allowed_merchant_verified_only", False),  # verification dropped
        ("max_transactions", 100),  # cap raised
        ("expires_at", datetime.now(UTC) + timedelta(days=365)),  # lifetime extended
    ],
)
def test_tampering_any_scoped_field_breaks_verification(field: str, value: object) -> None:
    policy = make_policy()
    tampered = policy.model_copy(update={field: value})
    assert mandate_signing.verify_mandate(tampered) is False


def test_authorize_rejects_tampered_mandate_before_any_other_rule() -> None:
    """The live-demo moment: an agent bumping its own spend ceiling after the
    fact. Even though the tampered policy would ALSO be expired, the integrity
    failure short-circuits first."""
    policy = make_policy(max_transaction_amount=2000.0)
    tampered = policy.model_copy(
        update={"max_transaction_amount": 60000.0, "expires_at": datetime.now(UTC) - timedelta(hours=1)}
    )
    result = policy_engine.authorize(make_action(), tampered)
    assert result.authorized is False
    assert result.failed_rule == "mandate_signature_invalid"
    assert "integrity check" in result.reason


def test_wrong_public_key_fails() -> None:
    policy = make_policy()
    _, other_public = mandate_signing.generate_keypair()
    assert mandate_signing.verify_mandate(policy, public_key=mandate_signing.public_key_bytes(other_public)) is False


# --- malformed input: False, never raise -----------------------------------------


@pytest.mark.parametrize(
    "sig",
    [
        b"",
        b"not-a-signature",
        b"\x00" * 64,  # right length, wrong bytes
        b"\xff" * 10,  # wrong length
        "not-base64-!!!",  # undecodable base64 str
    ],
)
def test_malformed_signatures_return_false_without_raising(sig: object) -> None:
    policy = make_policy()
    assert mandate_signing.verify_mandate(policy, signature=sig) is False


def test_missing_or_malformed_public_key_returns_false_without_raising() -> None:
    unsigned = make_policy().model_copy(update={"public_key": None, "signature": None})
    assert mandate_signing.verify_mandate(unsigned) is False
    assert mandate_signing.verify_mandate(unsigned, signature=b"\x00" * 64, public_key=b"short") is False
    assert mandate_signing.verify_mandate(make_policy(), public_key=b"\x00" * 31) is False  # wrong length


# --- full authorize() chain with a valid signature --------------------------------


def test_valid_signature_all_existing_rules_still_fire() -> None:
    soon = datetime.now(UTC) + timedelta(hours=1)

    expired = make_policy(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    assert policy_engine.authorize(make_action(), expired).failed_rule == "expired"

    wrong_category = make_policy(allowed_categories=["accessories"], expires_at=soon)
    assert policy_engine.authorize(make_action(), wrong_category).failed_rule == "category_not_allowed"

    unverified = make_policy(expires_at=soon)
    action = make_action(merchant_verified=False)
    assert policy_engine.authorize(action, unverified).failed_rule == "merchant_not_verified"
    over_cap = make_policy(max_transaction_amount=100.0, expires_at=soon)
    assert policy_engine.authorize(make_action(), over_cap).failed_rule == "amount_exceeds_limit"

    at_limit = make_policy(max_transactions=1, expires_at=soon)
    assert (
        policy_engine.authorize(make_action(), at_limit, transactions_used=1).failed_rule
        == "transaction_limit_reached"
    )

    within = make_policy(expires_at=soon)
    result = policy_engine.authorize(make_action(), within)
    assert result.authorized is True and result.failed_rule is None


# --- end-to-end: the gate verifies the PERSISTED row, not the request -------------


@pytest.fixture
def fake_create_order(monkeypatch: pytest.MonkeyPatch):
    async def _fake(amount, currency="INR", receipt_id="", session_id="default"):
        return {"id": f"order_fake_{receipt_id[-12:]}", "status": "created", "amount": int(amount * 100)}

    monkeypatch.setattr(razorpay_client, "create_order", _fake)


async def insert_policy(session: AsyncSession, policy: DelegatedPolicy) -> None:
    session.add(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=base64.b64decode(policy.public_key) if policy.public_key else None,
            signature=base64.b64decode(policy.signature) if policy.signature else None,
        )
    )
    await session.flush()


async def audit_steps(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(AuditEventModel.step).order_by(AuditEventModel.sequence_number, AuditEventModel.id)
    )
    return list(rows)


async def test_execute_with_tampered_row_blocks_and_audits_mandate_invalid(
    db_session: AsyncSession,
) -> None:
    """The agent edits its persisted spend ceiling out-of-band after signing;
    the gate re-verifies the row's mandate and refuses."""
    policy = make_policy(max_transaction_amount=1000.0)
    await insert_policy(db_session, policy)

    row = await db_session.get(DelegatedPolicyModel, policy.id)
    assert row is not None
    row.max_transaction_amount = 60000.0  # tamper WITHOUT re-signing
    await db_session.flush()

    result = await execute(make_action(), policy, session=db_session)
    await db_session.flush()

    assert result.status == "blocked"
    assert result.authorization.failed_rule == "mandate_signature_invalid"
    steps = await audit_steps(db_session)
    assert steps.count("mandate_invalid") == 1
    assert steps.index("mandate_invalid") < steps.index("policy_check")


async def test_execute_happy_path_logs_mandate_verified_before_policy_check(
    db_session: AsyncSession, fake_create_order: None
) -> None:
    policy = make_policy()
    await insert_policy(db_session, policy)

    result = await execute(make_action(), policy, session=db_session)
    await db_session.flush()

    assert result.status == "awaiting_payment"
    steps = await audit_steps(db_session)
    assert "mandate_verified" in steps
    assert steps.index("mandate_verified") < steps.index("policy_check")
