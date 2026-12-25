"""AI buyer orchestration: intent -> catalog -> filter -> score -> upsell.

Produces ProposedAction requests (no authority to move money). This module
must NEVER import any payment module or call it directly or indirectly --
the only path to money-moving is:

    ProposedAction -> policy_engine.authorize()
                    -> transaction_controller.execute()

(AGENTS.md hard architectural rule: "the AI can't move money because it's not
even in its import graph".)

The route layer (app/api/demo.py) owns the transaction execution; this module
owns everything upstream of the gate.
"""

import logging

from app.schemas.transaction import ProposedAction
from app.services import audit_trail, commerce_tools, optimizer
from app.services.intent_extraction import IntentExtractionError, extract_intent
from app.services.upsell import suggest_upsell

logger = logging.getLogger("grabitai.ai_buyer")


class AiBuyerResult:
    """Outcome of one AI-buyer pass: recommendation + purchase request."""

    def __init__(
        self,
        *,
        intent,
        considered: int,
        recommendation,
        upsell,
        proposed_action: ProposedAction | None,
    ):
        self.intent = intent
        self.considered = considered
        self.recommendation = recommendation
        self.upsell = upsell
        self.proposed_action = proposed_action


async def run_ai_buyer(
    message: str,
    *,
    session,
    session_id: str = "default",
) -> AiBuyerResult:
    """Run the full AI-buyer chain and return a purchase request.

    Steps: extract intent -> search catalog -> hard-constraint filter ->
    weighted-rubric score -> upsell offer -> build ProposedAction for the winner.

    Never touches Razorpay. Returns a result carrying the intent,
    recommendation, upsell offer, and the ProposedAction (ready for
    policy_engine.authorize() + transaction_controller.execute()).
    """
    # 1. intent (single LLM call; the only LLM call in the AI buyer path)
    try:
        intent = await extract_intent(message, session_id=session_id)
    except IntentExtractionError:
        raise

    # 2. catalog search + hard constraints (category, budget, in-stock only)
    max_price = intent.hard_constraints.get("max_price")
    products = await commerce_tools.search_products(
        intent.category,
        float(max_price) if isinstance(max_price, int | float) and not isinstance(max_price, bool) else None,
        session=session,
    )
    in_stock = await commerce_tools.in_stock_product_ids(session=session)
    candidates = optimizer.filter_candidates(products, intent, available_product_ids=in_stock)
    await audit_trail.log_event(
        session_id,
        "candidates_filtered",
        {"category": intent.category, "searched": len(products), "survivors": len(candidates)},
        message=f"Hard constraints kept {len(candidates)} of {len(products)} "
        f"{intent.category or 'product(s)'} in stock.",
        db=session,
    )

    recommendation = None
    upsell = None
    proposed_action = None

    if candidates:
        # 3. weighted-rubric scoring with full merchant comparison context
        merchants = await commerce_tools.get_merchants(session=session)
        policies = await commerce_tools.get_policies_bulk(
            [p.id for p in candidates], session=session
        )
        scored = await optimizer.score_candidates(
            candidates, intent, merchants=merchants, policies=policies, session_id=session_id
        )
        recommendation = scored[0]

        # 4. upsell offer (display-only; joins the order only on acceptance)
        upsell = await suggest_upsell(
            recommendation.product, recommendation.product.merchant_id, session=session, session_id=session_id
        )

        # 5. build the purchase request for the winner
        variant = await commerce_tools.get_first_variant(recommendation.product.id, session=session)
        merchant = merchants.get(recommendation.product.merchant_id)
        amount = await commerce_tools.get_price(variant.id, session=session)
        proposed_action = ProposedAction(
            variant_id=variant.id,
            product_id=recommendation.product.id,
            amount=amount,
            category=recommendation.product.category,
            merchant_id=recommendation.product.merchant_id,
            merchant_verified=bool(merchant and merchant.verified),
        )

    return AiBuyerResult(
        intent=intent,
        considered=len(products),
        recommendation=recommendation,
        upsell=upsell,
        proposed_action=proposed_action,
    )
