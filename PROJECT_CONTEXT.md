# grabitAI — Project Context

## 0. Buildathon Track

**Track 01 — AI Growth & Agentic Commerce** (Razorpay)

> Grow the merchant's revenue, and make them sellable to AI buyers. Build an agent that grows revenue for a merchant on Razorpay test-mode APIs, or that makes a merchant transactable by an AI buyer end to end.

Why now: NPCI's UAP and the global protocol race (ACP, AP2, x402) make agent-to-agent commerce the open problem of the year, and Razorpay's in-app pilots are already live.

**THE BAR (judging criteria):** Every money action must be explainable, bounded, and gated. Must show the audit trail. Must show one failure handled gracefully.

grabitAI targets the "agent-readable catalog" example direction, but is scoped to also demonstrate revenue growth (see Layer 2.5 below) rather than infrastructure alone — the track title rewards both halves, not just "transactable end to end."

Two things follow from this for how the rest of this doc should be read:

1. Everything under "THE BAR" is a hard demo requirement, not a nice-to-have. The audit trail, the bounded/gated spend check, and the graceful failure must all be **visibly demoable**, not just implemented in code.
2. Scope in this doc is intentionally broader than what gets built for the buildathon. Section 18 ("Buildathon Scope Cut") defines what's actually in versus what's a talking point.

## 1. What Are We Building?

**grabitAI** is an AI-native commerce layer that allows ordinary merchants to become **discoverable, understandable, and transactable by AI buyers**.

Today, most e-commerce systems are designed around a human browsing a website or app:

```text
Human
  ↓
Website / App
  ↓
Product page
  ↓
Cart
  ↓
Checkout
  ↓
Payment
```

We are building a different model:

```text
Human
  ↓
AI Buyer
  ↓
grabitAI
  ↓
Merchant Catalog / Inventory / Policies
  ↓
Order
  ↓
Razorpay
  ↓
Verified Purchase
```

The goal is not to build another AI shopping chatbot. The goal is to build the **commerce infrastructure that allows AI agents to actually participate in commerce**.

---

## 2. The Problem

AI assistants can increasingly understand what users want, but ordinary merchant systems are not designed to be consumed by autonomous agents.

A traditional product catalog might contain:

- Product name
- Description
- Price
- Stock
- Images
- Basic policies

An AI buyer needs much more structured information:

- What can actually be purchased?
- What variants exist?
- Is it available right now?
- What are the purchase constraints?
- What is the complete price?
- What are the return, refund, and cancellation rules?
- What fulfillment options exist?
- How reliable is the merchant?
- Can the product be reserved?
- Can the transaction be completed programmatically?
- Under what conditions is an AI allowed to spend money?

At the same time, an AI cannot simply be given unrestricted access to a merchant's database or payment system.

Therefore, there are two missing pieces:

1. **A machine-readable commerce interface for merchants.**
2. **A safe decision and transaction layer for AI buyers.**

grabitAI is designed to provide both.

---

## 3. Core Product Concept

grabitAI has three major layers.

### Layer 1 — Dynamic Agent Commerce Schema

Convert ordinary merchant data into an AI-readable commerce representation.

The system represents:

```text
Product
Pricing
Inventory
Variants
Availability
Policies
Fulfillment
Merchant information
Purchase constraints
Payment capabilities
```

The schema is **general-purpose** rather than domain-specific.

It should work for:

```text
Electronics
Fashion
Grocery
Beauty
Food
Services
Travel
Vehicle rental
and other merchant categories
```

Domain-specific information is handled through extensions rather than hard-coding the platform around one industry.

---

### Layer 2 — Intent-Aware Purchase Optimization

The AI buyer does not simply search for the cheapest product.

It first understands the user's intent and separates it into:

**Hard constraints**

Conditions that must be satisfied.

Examples:

```text
Budget ≤ ₹60,000
Category = laptop
Delivery required by Friday
```

**Soft preferences**

Factors that determine which valid option is best.

Examples:

```text
Battery life is important
Prefer reliable merchant
Easy returns preferred
Brand is not important
```

The system then evaluates multiple candidates based on the user's actual intent.

For example:

```text
Laptop A
₹52,000
Good gaming performance
7h battery
Poor return policy

Laptop B
₹57,000
Average gaming performance
11h battery
Excellent return policy
```

A generic price-based shopping agent would choose A.

grabitAI may choose B because it better satisfies the user's stated priorities.

**The scoring must be a transparent, inspectable weighted rubric — not a black-box model.** The AI derives weights from the stated intent, then shows the arithmetic:

```text
Derived weights (from intent: "battery matters more than gaming"):
  battery:    0.4
  price:      0.3
  reliability:0.3

Laptop A: (7/11 * 0.4) + (0.9 * 0.3) + (0.6 * 0.3) = 0.71
Laptop B: (11/11 * 0.4) + (0.8 * 0.3) + (0.9 * 0.3) = 0.91

Selected: Laptop B
```

This is deliberately simpler than a learned ranking model. It is easier to build, harder to get wrong live, and directly defensible if a judge asks "how do you know it's not just vibes."

---

### Layer 2.5 — Revenue-Growth Upsell Pass

Before finalizing a decision, the AI buyer runs one additional pass against the merchant's catalog: does a bundle, accessory, or complement exist that materially serves the same intent the user already expressed?

Example:

```text
User buys: Laptop B (battery-priority, college use)
Merchant catalog also has: laptop sleeve, wireless mouse
Upsell check: "80% of buyers of this laptop also buy a sleeve"
Offer surfaced to user: optional add-on, single tap to include
```

Rules:

- The upsell is **offered**, never auto-added. The user (or the delegated policy) must confirm it.
- The upsell still passes through the same bounded/gated transaction check as the primary purchase (Layer 3) — it does not get a separate, looser path.
- The upsell pass is logged in the audit trail as its own decision step, with its own explanation ("suggested because X").
- This pass is deterministic — a DB lookup against accessory_for_categories
(and optionally co-purchase stats), never an LLM call. Keeping it
algorithmic keeps the "explainable and bounded" story consistent across
every money-adjacent decision, not just the transaction controller.

This is what lets the demo satisfy both halves of the track ("grow revenue" and "make the merchant transactable"), instead of only the second.

---

### Layer 3 — Bounded Agentic Transaction

Once the AI decides what to buy, it must be able to complete the transaction safely.

The AI should **propose** actions, but deterministic backend systems should **authorize and execute** money-moving operations.

The flow is:

```text
AI decision
    ↓
Structured action
    ↓
Policy validation
    ↓
Inventory / order validation
    ↓
Payment authorization
    ↓
Razorpay
    ↓
Server-side verification
    ↓
Order confirmation
```

The AI should never have unrestricted authority to spend money.

---

## 4. The AI Buyer

The AI buyer is the user-facing agent that turns a natural-language request into a commerce transaction.

Example:

> "Find me a good laptop for college under ₹60,000. Battery life matters more than gaming."

The AI buyer should:

1. Understand the request.
2. Extract hard constraints.
3. Extract preferences.
4. Search available merchant catalogs.
5. Compare relevant products.
6. Select the best candidate according to the user's intent.
7. Explain the decision.
8. Create or reserve the order.
9. Check transaction permissions.
10. Initiate the Razorpay transaction.
11. Verify payment.
12. Confirm the order.

---

## 5. The Agent-Readable Merchant

The merchant should not need to build an AI product from scratch.

grabitAI acts as a translation layer between an ordinary merchant system and AI buyers.

```text
Merchant's Existing Data
        ↓
Normalization
        ↓
Commerce Schema
        ↓
Semantic Enrichment
        ↓
Agent-Readable Merchant Interface
```

The merchant's existing catalog may be incomplete or inconsistent.

grabitAI can normalize and enrich it while clearly distinguishing between:

```text
Merchant-provided facts
```

and

```text
AI-inferred information
```

This distinction is important because AI-inferred information should never silently become a trusted business fact.

---

## 6. General E-Commerce by Design

The project is **not a rental platform** and should not be architected around vehicles.

Rental is useful as one of the test domains because it introduces difficult commerce problems such as:

- Time-based availability
- Reservations
- Inventory locking
- Cancellation
- Dynamic availability

But the core product must work for ordinary commerce as well.

For the buildathon, the system should ideally demonstrate at least three merchant domains, for example:

```text
Electronics
    ↓
Laptops / Phones / Headphones

Fashion
    ↓
Shoes / Bags / Jackets

Rental
    ↓
Scooters / Bikes / Cars
```

The same AI buyer and the same commerce protocol should work across all three.

---

## 7. Merchant-Agnostic Commerce Model

The universal model should represent common commerce primitives:

```text
Merchant
Product
Variant
Price
Inventory
Availability
Fulfillment
Policies
Order
Payment
```

Domain-specific properties should be extensions.

For example:

```text
Universal:
price
availability
inventory
return policy
fulfillment

Fashion extension:
size
color
material

Electronics extension:
RAM
storage
battery

Rental extension:
start time
end time
duration
```

This allows the same platform to support very different businesses without turning the codebase into a collection of domain-specific hacks.

---

## 8. How the Commerce Interaction Works

The AI should interact with merchants through controlled commerce capabilities rather than direct database access.

Conceptually, the AI can call tools such as:

```text
search_merchants()
search_products()
get_product()
check_inventory()
get_price()
get_policies()
get_fulfillment_options()
calculate_total()
create_cart()
reserve_inventory()
create_order()
create_payment_intent()
get_payment_status()
get_order()
cancel_order()
```

This gives us a clean boundary:

```text
AI Agent
   ↕
Commerce Tools / Protocol
   ↕
Merchant Systems
```

The AI never receives raw database access.

---

## 9. Intent-Aware Shopping

A central idea of grabitAI is that **the best product is not universally defined**.

The best product depends on the buyer's intent.

Example 1:

> "I want the cheapest phone."

The optimizer should heavily weight price.

Example 2:

> "I want a phone with the best camera under ₹50,000."

Camera quality becomes a major preference.

Example 3:

> "I don't want any hassle. Easy returns are important."

Return policy, merchant reliability, and fulfillment become much more important.

Therefore, the optimization function should adapt to the request instead of using a single hard-coded ranking formula.

---

## 10. Why This Is More Than Product Recommendation

A recommendation system typically stops here:

```text
User intent
   ↓
Product ranking
   ↓
Recommendation
```

grabitAI continues:

```text
User intent
   ↓
Product ranking
   ↓
Explain decision
   ↓
Verify inventory
   ↓
Create order
   ↓
Validate authorization
   ↓
Pay
   ↓
Verify payment
   ↓
Confirm order
```

The system is therefore concerned with the **entire commerce transaction**, not only recommendation.

---

## 11. Bounded AI Commerce

Autonomous commerce needs constraints.

A buyer can be given a delegated transaction policy such as:

```text
Maximum transaction: ₹2,000
Allowed categories: Electronics, Fashion
Allowed merchant type: Verified merchants
Maximum transactions: 1
Expires: 8 PM
```

If the AI tries to purchase a ₹4,999 product:

```text
Requested amount: ₹4,999
Allowed amount: ₹2,000

TRANSACTION BLOCKED

No money moved.
```

The policy engine, not the LLM, makes the final authorization decision.

And the delegation itself is tamper-evident: the policy is an **Ed25519-signed
mandate** (conceptually aligned with AP2's Intent Mandate — signed
authorization scoping what an agent may spend, set once, verified before
every use). The signature covers exactly the spend constraints above; only
the public key and signature are stored, and the signing key is dropped the
moment the mandate is created. If anything edits the stored ceiling after the
fact — say the agent bumps ₹2,000 to ₹60,000 — verification fails before any
other rule and the gate refuses: `mandate_signature_invalid`. The audit trail
shows the attempt as its own red `mandate_invalid` line. Honest scope: this
demonstrates mandate *integrity* (signed, tamper-evident authorization), not
user-held keys, OAuth2 delegation, or W3C Verifiable Credentials.

---

## 12. Explainability and Auditability

Every important agent decision should produce a trace.

Example:

```text
19:21:04  Intent received
19:21:05  Catalog searched
19:21:05  14 candidates found
19:21:06  5 candidates satisfied hard constraints
19:21:07  Candidate B selected
19:21:08  Inventory confirmed
19:21:09  Purchase policy passed
19:21:10  Razorpay payment initiated
19:21:13  Payment verified
19:21:13  Order confirmed
```

The UI should allow a judge to inspect why the agent acted.

**This must be a first-class screen, not console/terminal logs.** A live timeline view that updates in real time as the agent acts, with each step's explanation attached, and any blocked or failed step visually distinguished (e.g. highlighted red) from successful ones. Judges reward *seeing* the bar met live, not being told afterward that it was met.

---

## 13. Failure Handling

The system should not only demonstrate the happy path.

At least one failure should be intentionally demonstrated.

### Example: Inventory changed

```text
AI selects Product A
       ↓
Inventory check / reservation fails
       ↓
Agent detects conflict
       ↓
Searches alternatives
       ↓
Re-evaluates candidates
       ↓
Selects Product B
```

### Example: Policy violation

```text
AI requests ₹4,999 payment
       ↓
Policy limit = ₹2,000
       ↓
Payment blocked
       ↓
No money moved
```

### Example: Payment failure

```text
Payment attempted
       ↓
Payment fails
       ↓
Backend verifies actual status
       ↓
Retry / recovery / escalation
       ↓
Order state remains consistent
```

---

## 14. Example End-to-End Scenario

A user says:

> "Find me a laptop for college under ₹60,000. Battery life matters more than gaming."

### Step 1 — Intent extraction

```text
Category: laptop
Maximum price: ₹60,000
Use case: college
Priority: battery > gaming
```

### Step 2 — Catalog discovery

The AI searches multiple participating merchants.

### Step 3 — Candidate evaluation

It compares:

```text
Price
Battery
Performance
Merchant reliability
Return policy
Availability
Delivery
```

### Step 4 — Decision explanation

> "I selected Laptop B because it has better battery life and a more flexible return policy. It costs ₹5,000 more but better matches your stated priorities."

### Step 5 — Transaction

The system:

```text
Checks availability
     ↓
Creates order
     ↓
Calculates total
     ↓
Validates spending policy
     ↓
Creates Razorpay payment
     ↓
Verifies payment
     ↓
Confirms order
```

### Step 6 — Audit

The complete transaction becomes inspectable through the audit trail.

---

## 15. What We Are Actually Building

The finished project should be thought of as four connected systems:

```text
+---------------------------+
| 1. Agent Commerce Schema  |
| Merchant -> AI readable   |
+-------------+-------------+
              |
              v
+---------------------------+
| 2. AI Buyer               |
| Understands user intent   |
+-------------+-------------+
              |
              v
+---------------------------+
| 3. Purchase Optimizer     |
| Chooses best transaction   |
+-------------+-------------+
              |
              v
+---------------------------+
| 4. Transaction Controller |
| Safe order + Razorpay     |
+---------------------------+
```

Together, these create an **AI-native commerce loop**:

```text
DISCOVER
   ↓
UNDERSTAND
   ↓
COMPARE
   ↓
DECIDE
   ↓
RESERVE
   ↓
AUTHORIZE
   ↓
PAY
   ↓
VERIFY
   ↓
CONFIRM
```

---

## 16. Buildathon Demonstration Goal

The demo should prove three things clearly:

### A. AI can understand a merchant

Show an ordinary catalog becoming agent-readable.

### B. AI can make a meaningful purchasing decision

Show why the selected product is better for the user's stated intent, not simply cheaper.

### C. AI can transact safely

Show a Razorpay test transaction and at least one blocked or failed transaction handled correctly.

The final system should demonstrate that **AI can move from understanding commerce to performing commerce**.

---

## 17. Long-Term Vision

The buildathon version is a prototype, but the broader product direction is an infrastructure layer for AI-native commerce.

### Merchant side

```text
Connect existing store
        ↓
Normalize catalog
        ↓
Become AI-readable
        ↓
Expose inventory / policies / checkout
        ↓
Accept AI buyers
```

### Buyer side

```text
Express intent once
        ↓
Search many merchants
        ↓
Compare total value
        ↓
Apply personal preferences
        ↓
Use delegated payment policy
        ↓
Complete purchase
```

The long-term vision is a commerce ecosystem where merchants do not need to predict which AI assistant a customer will use. They simply expose standardized commerce capabilities, and AI buyers can discover and transact with them.

---

## 18. Buildathon Scope Cut

The full vision in this document (Sections 1-19) is the product direction. The buildathon build is narrower, on purpose, because a judge spending a few minutes on the project gets more signal from one flawless flow than three thin ones.

**Actually built:**

```text
One merchant domain, fully working (electronics recommended —
laptop example already scripted in Section 14)
Agent-readable schema for that domain
AI buyer with 2-3 scripted, reliably-working example intents
Transparent weighted-rubric optimizer (Section 9)
Layer 2.5 upsell pass, at least one working example
Bounded/gated transaction check against a delegated policy
Live audit trail UI (Section 12), not logs
One deliberately triggered, gracefully handled failure
  (policy-block demo is the safest choice — see Section 13)
Real Razorpay test-mode transaction, start to finish
```

**Talking points only (design decision, mentioned in pitch, not built):**

```text
Second and third merchant domains — show the schema/extension
  JSON working across categories in slides/docs, don't build
  full catalogs or UIs for them
Merchant-provided vs AI-inferred fact distinction (Section 5) —
  explain verbally, don't surface in the UI
General-purpose intent NLU — the AI buyer only needs to reliably
  handle the scripted demo queries, not arbitrary free text
Protocol alignment (ACP / AP2 / x402 / NPCI UAP) — one slide
  showing how the schema could map to or interoperate with an
  emerging standard, signals awareness of the "why now" framing
  without requiring actual interoperability code
```

If time allows after the core flow above is solid, the next priority (in order) is: a second scripted intent example, then a second domain shown at schema-level only, then the protocol-alignment slide.

---

## 19. Final Product Statement

> **grabitAI is a merchant-to-AI commerce layer that transforms ordinary catalogs into dynamic, machine-readable commerce interfaces and enables AI buyers to make intent-aware purchasing decisions and execute safe, bounded Razorpay transactions end to end.**

### The key idea

**Traditional e-commerce is designed for humans to browse. grabitAI is designed for AI to understand, decide, and transact.**

---

## 20. What the Build Should Feel Like

The final demo should not feel like:

> "Here is an LLM that can search products."

It should feel like:

> **"Here is an AI buyer interacting with a new commerce infrastructure that was built specifically for machines to understand and transact with merchants."**

That distinction is the core identity of the project.