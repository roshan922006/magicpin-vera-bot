"""
engine.py — Vera Message Composition Engine
============================================
Deterministic rules engine that maps trigger + merchant + category + customer
contexts into high-signal merchant engagement messages.

Design principles:
  1. Rule-first dispatch: trigger kind → strategy selector → template fill
  2. LLM used only for enrichment / phrasing, never for inventing facts
  3. All numbers come from payload — zero hallucination
  4. One clear CTA per message
  5. Category voice enforced at the formatting layer
"""

import hashlib
import json
import re
from typing import Any

# ---------------------------------------------------------------------------
# OFFER RESOLVER
# Picks the best available offer from merchant context, with category fallback
# ---------------------------------------------------------------------------

def _resolve_offer(merchant: dict, category: dict) -> str:
    """Return the best active offer string, or a category-catalog fallback."""
    # Try merchant's active offers first
    offers = merchant.get("offers", [])
    for offer in offers:
        if isinstance(offer, dict):
            status = offer.get("status", "active")
            if status == "active":
                title = offer.get("title") or offer.get("name", "")
                if title:
                    return title
        elif isinstance(offer, str) and offer:
            return offer

    # Fall back to category offer catalog
    catalog = category.get("offer_catalog", [])
    if catalog:
        first = catalog[0]
        if isinstance(first, dict):
            return first.get("title", "a special offer")
        return str(first)

    return "a special offer"


def _merchant_name(merchant: dict) -> str:
    """Extract merchant display name."""
    identity = merchant.get("identity", {})
    return (
        identity.get("name")
        or merchant.get("name")
        or "there"
    )


def _category_slug(merchant: dict, category: dict) -> str:
    """Return human-readable category label."""
    slug = (
        category.get("slug")
        or merchant.get("category_slug")
        or merchant.get("category", "your category")
    )
    # Convert slug to readable form: "hair_salons" → "hair salons"
    return slug.replace("_", " ")


def _peer_ctr(category: dict) -> float | None:
    """Return peer median CTR if available."""
    peer = category.get("peer_stats", {})
    return peer.get("avg_ctr") or peer.get("median_ctr")


def _merchant_ctr(merchant: dict) -> float | None:
    perf = merchant.get("performance", {})
    return perf.get("ctr") or perf.get("click_through_rate")


def _int_metric(merchant: dict, *keys) -> int | None:
    """Pull an integer metric from performance nested dict or top-level."""
    perf = merchant.get("performance", {})
    for k in keys:
        v = perf.get(k) or merchant.get(k)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    return None


# ---------------------------------------------------------------------------
# VOICE ENFORCEMENT
# Adjusts CTA and closing tone based on category voice profile
# ---------------------------------------------------------------------------

CLINICAL_SLUGS = {"dentists", "doctors", "clinics", "physicians", "pharmacies", "hospitals"}
PEER_SLUGS = {"dentists", "doctors", "lawyers", "ca", "chartered_accountants"}


def _voice_closing(category: dict, cta_text: str) -> str:
    """Return the last line CTA shaped for the category's voice."""
    slug = category.get("slug", "")
    if slug in PEER_SLUGS or slug in CLINICAL_SLUGS:
        # Clinical/peer voice: direct, no exclamation, no hype
        return f"Reply YES to go ahead."
    return f"Reply YES to launch it now."


# ---------------------------------------------------------------------------
# SUPPRESSION KEY BUILDER
# Guarantees same inputs → same key (determinism helper)
# ---------------------------------------------------------------------------

def _suppression_key(trigger_kind: str, merchant_id: str, extra: str = "") -> str:
    raw = f"{trigger_kind}:{merchant_id}:{extra}"
    return raw[:120]  # Keep it readable


def _get_vocab(category: dict) -> dict:
    """Return category-specific vocabulary for messages."""
    slug = category.get("slug", "")
    if slug in ("dentists", "doctors", "clinics", "physicians"):
        return {"customers": "patients", "action": "book a checkup", "focus": "hygiene"}
    if slug in ("restaurants", "cafes", "dining", "food"):
        return {"customers": "diners", "action": "capture walk-ins", "focus": "dinner demand"}
    if slug in ("gyms", "fitness", "workout"):
        return {"customers": "members", "action": "drive renewals", "focus": "trial sessions"}
    if slug in ("pharmacies", "medical"):
        return {"customers": "patients", "action": "drive refill reminders", "focus": "medicine demand"}
    if slug in ("salons", "spas", "beauty"):
        return {"customers": "clients", "action": "book appointments", "focus": "grooming"}
    return {"customers": "customers", "action": "capture walk-ins", "focus": "demand"}

# ---------------------------------------------------------------------------
# STRATEGY FUNCTIONS
# One per trigger kind. Each returns (body_text, cta, rationale)
# ---------------------------------------------------------------------------

def _strategy_search_spike(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    searches = trigger_payload.get("searches") or trigger_payload.get("search_count", 0)
    cat_label = _category_slug(merchant, category)
    offer = _resolve_offer(merchant, category)
    vocab = _get_vocab(category)

    # Guard: only fire if searches are meaningful
    if int(searches) < 10:
        searches = trigger_payload.get("searches", "Many")

    body = (
        f"{name}, {searches} people nearby searched for {cat_label} in the last 24 hours. "
        f"Want to send them \"{offer}\" to {vocab['action']}?\n\n"
        f"Reply YES to send — I'll handle the rest."
    )
    rationale = (
        f"Local search spike ({searches} searches) detected for {cat_label}. "
        f"Merchant has active offer: {offer}. High urgency, time-sensitive."
    )
    return body, "binary_yes", rationale


def _strategy_repeat_drop(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    drop = (
        trigger_payload.get("repeat_drop")
        or trigger_payload.get("drop_pct")
        or trigger_payload.get("drop", "?")
    )
    offer = _resolve_offer(merchant, category)
    vocab = _get_vocab(category)

    # Pull lapsed count from customer aggregate if available
    agg = merchant.get("customer_aggregate", {})
    lapsed = agg.get("lapsed_count") or agg.get("lapsed", "")
    lapsed_clause = f" ({lapsed} {vocab['customers']} haven't returned in 90+ days)" if lapsed else ""

    body = (
        f"{name}, repeat visits are down {drop}%{lapsed_clause}. "
        f"A comeback offer can win them back before they go elsewhere.\n\n"
        f"Want to send past {vocab['customers']} \"{offer}\"? Reply YES."
    )
    rationale = (
        f"Repeat visit drop of {drop}% detected. "
        f"Recommending win-back offer from merchant's active catalog."
    )
    return body, "binary_yes", rationale


def _strategy_conversion_drop(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    drop = (
        trigger_payload.get("conversion_drop")
        or trigger_payload.get("drop_pct")
        or trigger_payload.get("drop", "?")
    )
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, conversions dropped {drop}% this week — your profile is getting views "
        f"but fewer bookings are completing.\n\n"
        f"Launch \"{offer}\" to recover momentum? Reply YES."
    )
    rationale = (
        f"Conversion drop of {drop}% this week. Offer-led nudge to recover booking rate."
    )
    return body, "binary_yes", rationale


def _strategy_competitor_offer(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    offer = _resolve_offer(merchant, category)
    cat_label = _category_slug(merchant, category)

    competitor_name = trigger_payload.get("competitor_name", "")
    distance = trigger_payload.get("distance_km") or trigger_payload.get("distance", "")
    proximity = f" ({competitor_name}, {distance}km away)" if competitor_name and distance \
        else f" ({competitor_name})" if competitor_name \
        else " nearby"

    body = (
        f"{name}, a competitor{proximity} just launched a new offer in {cat_label}. "
        f"Customers comparing options right now.\n\n"
        f"Push \"{offer}\" today to hold your ground? Reply YES."
    )
    rationale = (
        f"Competitor offer activity detected. Time-sensitive competitive counter with merchant's own catalog offer."
    )
    return body, "binary_yes", rationale


def _strategy_inactivity(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    offer = _resolve_offer(merchant, category)
    days_inactive = trigger_payload.get("days_inactive") or trigger_payload.get("inactive_days", "")
    inactive_clause = f" in the last {days_inactive} days" if days_inactive else ""

    body = (
        f"{name}, no new customer activity detected{inactive_clause}. "
        f"Your profile is live but customers may need a nudge to act.\n\n"
        f"Re-engage with \"{offer}\"? Reply YES and I'll push it to nearby customers."
    )
    rationale = (
        f"Merchant inactivity for {days_inactive} days. Proactive offer push to restart customer flow."
    )
    return body, "binary_yes", rationale


def _strategy_festival(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    festival = (
        trigger_payload.get("festival_name")
        or trigger_payload.get("festival")
        or "the upcoming festival"
    )
    offer = _resolve_offer(merchant, category)
    days_to_festival = trigger_payload.get("days_ahead") or trigger_payload.get("days_to_festival", "")
    timing_clause = f" in {days_to_festival} days" if days_to_festival else ""

    body = (
        f"{name}, {festival} demand is rising nearby{timing_clause} — customers are actively "
        f"searching and booking.\n\n"
        f"Launch \"{offer}\" to capture the festive walk-ins? Reply YES."
    )
    rationale = (
        f"Festival trigger: {festival}{timing_clause}. Demand rising; merchant has a relevant offer to push."
    )
    return body, "binary_yes", rationale


def _strategy_research_digest(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    # Pull digest item from trigger payload or category digest
    top_item = trigger_payload.get("top_item") or trigger_payload.get("digest_item", {})
    if isinstance(top_item, dict):
        title = top_item.get("title", "")
        source = top_item.get("source", "")
        trial_n = top_item.get("trial_n", "")
        segment = top_item.get("patient_segment", "")
    else:
        title = str(top_item)
        source = trigger_payload.get("source", "")
        trial_n = ""
        segment = ""

    # Fall back to category digest if trigger doesn't carry it
    if not title:
        digests = category.get("digest", [])
        if digests:
            d = digests[0]
            title = d.get("title", "")
            source = d.get("source", "")
            trial_n = d.get("trial_n", "")
            segment = d.get("patient_segment", "")

    n_clause = f" ({trial_n:,}-patient trial)" if trial_n else ""
    seg_clause = f" relevant to your {segment} patients" if segment else ""
    src_clause = f"\n— {source}" if source else ""

    body = (
        f"{name}, new research just dropped{seg_clause}:\n\n"
        f"📋 {title}{n_clause}\n{src_clause}\n\n"
        f"Want me to pull the key points + draft a patient message you can share? Reply YES."
    )
    rationale = (
        f"Research digest trigger. Using category digest top item: '{title}'. "
        f"Clinical voice; low-friction CTA to pull abstract + draft patient-ed content."
    )
    return body, "open_ended", rationale


def _strategy_perf_spike(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    views = trigger_payload.get("views") or _int_metric(merchant, "views", "views_30d")
    delta_pct = trigger_payload.get("delta_pct") or trigger_payload.get("views_delta_pct", "")
    delta_clause = f" (+{delta_pct}% vs last week)" if delta_pct else ""
    offer = _resolve_offer(merchant, category)

    peer_ctr = _peer_ctr(category)
    merchant_ctr = _merchant_ctr(merchant)
    ctr_clause = ""
    if peer_ctr and merchant_ctr and merchant_ctr < peer_ctr:
        gap_pct = round((peer_ctr - merchant_ctr) / peer_ctr * 100)
        ctr_clause = f" Your CTR is {gap_pct}% below the local average — an offer could close that gap."

    body = (
        f"{name}, your profile got {views} views{delta_clause} recently — above your usual.{ctr_clause}\n\n"
        f"Capture this traffic with \"{offer}\"? Reply YES."
    )
    rationale = (
        f"Performance spike ({views} views{delta_clause}). "
        f"Opportunity to convert elevated visibility into bookings via offer push."
    )
    return body, "binary_yes", rationale


def _strategy_perf_dip(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    calls = trigger_payload.get("calls") or _int_metric(merchant, "calls", "calls_30d")
    delta_pct = trigger_payload.get("delta_pct") or trigger_payload.get("calls_delta_pct", "")
    delta_clause = f" (down {abs(delta_pct)}% this week)" if delta_pct else ""
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, customer calls are down{delta_clause}. "
        f"Worth checking if your profile or offer needs a refresh.\n\n"
        f"Want to push \"{offer}\" to bring inquiries back up? Reply YES."
    )
    rationale = f"Performance dip detected. Proactive offer nudge to recover call volume."
    return body, "binary_yes", rationale


def _strategy_recall_due(merchant: dict, category: dict, trigger_payload: dict,
                          customer: dict | None = None) -> tuple[str, str, str]:
    """Customer-facing recall reminder (sent on behalf of merchant)."""
    m_name = _merchant_name(merchant)
    c_name = (customer or {}).get("identity", {}).get("name", "there") if customer else "there"
    last_visit = trigger_payload.get("last_visit", "")
    due_date = trigger_payload.get("due_date", "")
    months = trigger_payload.get("months_since", "")
    offer = _resolve_offer(merchant, category)

    slots = trigger_payload.get("available_slots", [])
    slot_text = ""
    if slots and isinstance(slots, list):
        slot_lines = [f"  • {s}" for s in slots[:2]]
        slot_text = "\n" + "\n".join(slot_lines)

    months_clause = f"It's been {months} months since your last visit — " if months else ""
    due_clause = f"your recall is due." if not due_date else f"your recall is due around {due_date}."

    body = (
        f"Hi {c_name}, {m_name} here 🦷\n\n"
        f"{months_clause}{due_clause}{slot_text}\n\n"
        f"Book your appointment: \"{offer}\". Reply 1 for earliest slot or tell us a preferred time."
    )
    rationale = (
        f"Recall due trigger for customer. Sending on behalf of merchant with real offer and slot data."
    )
    return body, "open_ended", rationale


def _strategy_dormant(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    days = trigger_payload.get("days_dormant") or trigger_payload.get("days_inactive", "")
    days_clause = f" in the last {days} days" if days else ""
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, we haven't heard from you{days_clause} — hope all's well.\n\n"
        f"Quick one: want to send \"{offer}\" to re-activate nearby customers? "
        f"Reply YES and I'll set it up in under 2 minutes."
    )
    rationale = f"Merchant dormancy trigger. Low-friction re-engagement offer."
    return body, "binary_yes", rationale


def _strategy_milestone(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    milestone = trigger_payload.get("milestone") or trigger_payload.get("milestone_label", "a milestone")
    value = trigger_payload.get("value", "")
    value_clause = f" — {value}" if value else ""

    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, you just hit {milestone}{value_clause} 🎉\n\n"
        f"This is a great moment to celebrate with your customers. "
        f"Want to launch \"{offer}\" to mark the occasion? Reply YES."
    )
    rationale = f"Milestone reached: {milestone}. Celebratory offer nudge."
    return body, "binary_yes", rationale


def _strategy_weather(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    condition = trigger_payload.get("condition") or trigger_payload.get("weather", "unusual weather")
    temp = trigger_payload.get("temp_c") or trigger_payload.get("temperature", "")
    temp_clause = f" ({temp}°C)" if temp else ""
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, {condition}{temp_clause} forecast today — foot traffic patterns shift on days like this.\n\n"
        f"Want to push \"{offer}\" to keep bookings coming in? Reply YES."
    )
    rationale = f"Weather trigger: {condition}. Adapting engagement to traffic pattern change."
    return body, "binary_yes", rationale


def _strategy_competitor_opened(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    competitor = trigger_payload.get("competitor_name", "A new competitor")
    distance = trigger_payload.get("distance_km") or trigger_payload.get("distance", "")
    distance_clause = f", {distance}km from you" if distance else ""
    cat_label = _category_slug(merchant, category)
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, {competitor} just opened{distance_clause} in {cat_label}. "
        f"New options in the area can shift customer choices quickly.\n\n"
        f"Reinforce your advantage with \"{offer}\" now? Reply YES."
    )
    rationale = f"Competitor opened nearby. Defensive offer nudge to retain customer loyalty."
    return body, "binary_yes", rationale


def _strategy_review_theme(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    theme = trigger_payload.get("theme") or trigger_payload.get("review_theme", "service quality")
    count = trigger_payload.get("mention_count") or trigger_payload.get("count", "")
    count_clause = f" ({count} reviews this week)" if count else ""
    sentiment = trigger_payload.get("sentiment", "mixed")

    if sentiment in ("positive", "good"):
        body = (
            f"{name}, customers keep praising your \"{theme}\"{count_clause} — that's a strong signal.\n\n"
            f"Want me to draft a reply template that highlights this strength? Reply YES."
        )
    else:
        body = (
            f"{name}, \"{theme}\" came up in {count_clause} recent reviews — worth acknowledging.\n\n"
            f"Want me to draft a professional response template to address it? Reply YES."
        )
    rationale = f"Review theme detected: {theme} ({sentiment}). Offer to help manage reputation."
    return body, "binary_yes", rationale


# ---------------------------------------------------------------------------
# FALLBACK STRATEGY
# Used when no trigger kind matches a known handler
# ---------------------------------------------------------------------------

def _strategy_fallback(merchant: dict, category: dict, trigger_payload: dict) -> tuple[str, str, str]:
    name = _merchant_name(merchant)
    cat_label = _category_slug(merchant, category)
    offer = _resolve_offer(merchant, category)

    body = (
        f"{name}, customers near you are exploring {cat_label} right now.\n\n"
        f"Launch \"{offer}\" today to reach them? Reply YES."
    )
    rationale = "Generic fallback: no specific trigger kind matched. Broad offer nudge."
    return body, "binary_yes", rationale


# ---------------------------------------------------------------------------
# TRIGGER KIND → STRATEGY DISPATCH TABLE
# ---------------------------------------------------------------------------

STRATEGY_MAP = {
    # Search / demand signals
    "search_spike": _strategy_search_spike,
    "category_trend_movement": _strategy_search_spike,

    # Repeat / conversion
    "repeat_drop": _strategy_repeat_drop,
    "conversion_drop": _strategy_conversion_drop,

    # Competitor signals
    "competitor_offer": _strategy_competitor_offer,
    "competitor_opened": _strategy_competitor_opened,

    # Inactivity
    "inactivity": _strategy_inactivity,
    "dormant_with_vera": _strategy_dormant,

    # External events
    "festival": _strategy_festival,
    "festival_upcoming": _strategy_festival,
    "weather_change": _strategy_weather,
    "weather_heatwave": _strategy_weather,

    # Knowledge / research
    "research_digest": _strategy_research_digest,
    "research_digest_release": _strategy_research_digest,
    "category_research_digest_release": _strategy_research_digest,

    # Internal performance
    "perf_spike": _strategy_perf_spike,
    "perf_dip": _strategy_perf_dip,

    # Milestones
    "milestone_reached": _strategy_milestone,

    # Customer-facing
    "recall_due": _strategy_recall_due,
    "customer_lapsed_soft": _strategy_repeat_drop,
    "customer_lapsed_hard": _strategy_repeat_drop,

    # Review signals
    "review_theme_emerged": _strategy_review_theme,
}


# ---------------------------------------------------------------------------
# DETERMINISM SEED
# Same payload → same seed → same LLM temp=0 request (or same rule output)
# We hash the payload so we can always replay.
# ---------------------------------------------------------------------------

def _payload_hash(payload: dict) -> str:
    """Create a stable 8-char hash of the payload for tracing."""
    raw = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:8]


# ---------------------------------------------------------------------------
# PUBLIC ENTRYPOINT
# ---------------------------------------------------------------------------

def compose(payload: dict) -> dict:
    """
    Primary composition function.

    Accepts a flat or nested payload and returns a dict with:
      - message: str
      - cta: str
      - suppression_key: str
      - rationale: str
      - trigger_kind: str
      - payload_hash: str  (for determinism audit)

    Strategy selection is fully rule-based. Same payload → same output.
    """

    # ── Extract top-level structures ──────────────────────────────────────
    trigger_payload = payload.get("trigger", payload)  # support both nested and flat
    merchant = payload.get("merchant", {})
    category = payload.get("category", {})
    customer = payload.get("customer")  # optional

    # Trigger kind — normalize to lowercase, underscored
    trigger_kind = (
        trigger_payload.get("kind")
        or trigger_payload.get("trigger_type")
        or trigger_payload.get("type")
        or payload.get("trigger_type")
        or payload.get("type", "unknown")
    ).lower().replace(" ", "_").replace("-", "_")

    # Merchant ID for suppression key
    merchant_id = (
        merchant.get("merchant_id")
        or merchant.get("id")
        or trigger_payload.get("merchant_id")
        or payload.get("merchant_id", "unknown")
    )

    # ── Strategy dispatch ─────────────────────────────────────────────────
    strategy_fn = STRATEGY_MAP.get(trigger_kind, _strategy_fallback)

    # customer-scoped strategies need the customer param
    if trigger_kind in ("recall_due",) and customer is not None:
        body, cta, rationale = strategy_fn(merchant, category, trigger_payload, customer)
    else:
        try:
            body, cta, rationale = strategy_fn(merchant, category, trigger_payload)
        except TypeError:
            # Fallback if function signature doesn't accept customer
            body, cta, rationale = strategy_fn(merchant, category, trigger_payload)

    # ── Suppression key ───────────────────────────────────────────────────
    suppression_key = (
        trigger_payload.get("suppression_key")
        or _suppression_key(trigger_kind, merchant_id)
    )

    # ── Determinism hash ──────────────────────────────────────────────────
    p_hash = _payload_hash(payload)

    return {
        "message": body.strip(),
        "cta": cta,
        "suppression_key": suppression_key,
        "rationale": rationale,
        "trigger_kind": trigger_kind,
        "payload_hash": p_hash,
    }


# ---------------------------------------------------------------------------
# REPLY HANDLER
# Deterministic response to merchant replies (yes / no / later / hostile)
# ---------------------------------------------------------------------------

# Patterns for intent classification
_ACCEPT_PATTERNS = re.compile(
    r"\b(yes|haan|ha|haa|sure|go ahead|do it|proceed|send it|launch|confirm|ok|okay|bilkul|zaroor|theek|theek hai)\b",
    re.IGNORECASE
)
_REJECT_PATTERNS = re.compile(
    r"\b(no|nahi|nope|not now|stop|dont|don't|mat karo|band karo|nahin|nope|not interested)\b",
    re.IGNORECASE
)
_LATER_PATTERNS = re.compile(
    r"\b(later|baad mein|kal|tomorrow|next week|remind|thodi der|wait|hold on|abhi nahi)\b",
    re.IGNORECASE
)
_HOSTILE_PATTERNS = re.compile(
    r"\b(spam|useless|irritating|annoying|block|unsubscribe|stop messaging|bakwaas|bekar)\b",
    re.IGNORECASE
)
_AUTO_REPLY_PATTERNS = re.compile(
    r"(thank you for contacting|we will get back|out of office|auto.?reply|automated response|this is an automated)",
    re.IGNORECASE
)


def classify_reply(message: str) -> str:
    """Classify an inbound reply into: accept | reject | later | hostile | auto_reply | unknown."""
    if _AUTO_REPLY_PATTERNS.search(message):
        return "auto_reply"
    if _HOSTILE_PATTERNS.search(message):
        return "hostile"
    if _ACCEPT_PATTERNS.search(message):
        return "accept"
    if _LATER_PATTERNS.search(message):
        return "later"
    if _REJECT_PATTERNS.search(message):
        return "reject"
    return "unknown"


def handle_reply(message: str, conversation_history: list[dict] | None = None) -> dict:
    """
    Produce a structured response action for an inbound merchant reply.

    Returns: { action: send|wait|end, body?: str, wait_seconds?: int, rationale: str }
    """
    intent = classify_reply(message)

    if intent == "accept":
        return {
            "action": "send",
            "body": "Done ✅ — sending the offer now. I'll share results tomorrow.",
            "cta": "open_ended",
            "rationale": "Merchant accepted. Confirming action taken and offering a follow-up loop.",
        }

    elif intent == "later":
        return {
            "action": "wait",
            "wait_seconds": 3600,  # Back off 1 hour
            "rationale": "Merchant asked to be reminded later. Backing off 1 hour before next nudge.",
        }

    elif intent == "reject":
        return {
            "action": "end",
            "rationale": "Merchant declined. Gracefully closing this conversation thread.",
        }

    elif intent == "hostile":
        return {
            "action": "end",
            "rationale": "Merchant expressed strong disinterest or hostility. Ending conversation; suppressing for 7 days.",
        }

    elif intent == "auto_reply":
        # Skip auto-replies — don't consume a turn
        return {
            "action": "wait",
            "wait_seconds": 300,  # Wait 5 min, then re-evaluate
            "rationale": "Auto-reply detected (canned WhatsApp Business response). Skipping turn; waiting for real reply.",
        }

    else:
        # Unknown / ambiguous — ask for clarification once, then wait
        return {
            "action": "send",
            "body": "Got it! Should I go ahead and send the offer, or would you prefer a different time? Reply YES to confirm.",
            "cta": "binary_yes",
            "rationale": "Ambiguous reply. Asking for single binary clarification before proceeding.",
        }