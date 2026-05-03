"""
main.py — Vera Message Engine API
===================================
FastAPI server that implements the magicpin AI Challenge bot contract.

Endpoints:
  GET  /v1/healthz    — liveness probe
  GET  /v1/metadata   — bot identity
  POST /v1/context    — receive context push (category/merchant/trigger/customer)
  POST /v1/tick       — periodic wake-up; produce proactive messages
  POST /v1/reply      — handle merchant/customer reply in an ongoing conversation

All state is in-memory (no DB). Designed to survive a 60-min judge test window.
"""

import time
import uuid
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from engine import compose, handle_reply, classify_reply

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("vera")

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Vera Message Engine",
    description="magicpin AI Challenge — merchant engagement bot by Roshan",
    version="1.0.0",
)

START_TIME = time.time()

# ---------------------------------------------------------------------------
# In-memory state
# ---------------------------------------------------------------------------

# (scope, context_id) → { version: int, payload: dict, stored_at: str }
contexts: dict[tuple[str, str], dict] = {}

# conversation_id → { merchant_id, customer_id, history: list[dict], sent_bodies: set }
conversations: dict[str, dict] = {}

# suppression_key → True  (prevents duplicate sends)
sent_suppressions: set[str] = set()

VALID_SCOPES = {"category", "merchant", "trigger", "customer"}

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class ContextBody(BaseModel):
    scope: str
    context_id: str
    version: int
    payload: dict[str, Any]
    delivered_at: Optional[str] = None


class TickBody(BaseModel):
    now: Optional[str] = None
    context_id: Optional[str] = None           # simple form (challenge-brief style)
    available_triggers: list[str] = Field(default_factory=list)


class ReplyBody(BaseModel):
    conversation_id: str
    merchant_id: Optional[str] = None
    customer_id: Optional[str] = None
    from_role: Optional[str] = "merchant"
    message: str
    received_at: Optional[str] = None
    turn_number: Optional[int] = None
    reply: Optional[str] = None                # simple form used in challenge spec


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _context_counts() -> dict:
    counts = {"category": 0, "merchant": 0, "customer": 0, "trigger": 0}
    for (scope, _) in contexts:
        if scope in counts:
            counts[scope] += 1
    return counts


def _get_payload(scope: str, context_id: str) -> dict | None:
    entry = contexts.get((scope, context_id))
    return entry["payload"] if entry else None


def _find_merchant_for_trigger(trigger_payload: dict) -> tuple[str | None, dict | None]:
    """Return (merchant_id, merchant_payload) for a trigger."""
    mid = trigger_payload.get("merchant_id")
    if mid:
        p = _get_payload("merchant", mid)
        if p:
            return mid, p
    # Search all merchants if no explicit merchant_id
    for (scope, cid), entry in contexts.items():
        if scope == "merchant":
            return cid, entry["payload"]
    return None, None


def _find_category_for_merchant(merchant_payload: dict) -> dict:
    slug = (
        merchant_payload.get("category_slug")
        or merchant_payload.get("category")
        or merchant_payload.get("identity", {}).get("category")
        or ""
    )
    if slug:
        cat = _get_payload("category", slug)
        if cat:
            return cat
    # Return first available category
    for (scope, _), entry in contexts.items():
        if scope == "category":
            return entry["payload"]
    return {}


def _build_compose_payload(trigger_id: str, trigger_payload: dict) -> dict | None:
    """Assemble the full 4-context dict for the engine."""
    merchant_id, merchant = _find_merchant_for_trigger(trigger_payload)
    if not merchant:
        # Try linking via trigger's context_id pattern
        for (scope, cid), entry in contexts.items():
            if scope == "merchant":
                merchant_id, merchant = cid, entry["payload"]
                break
    if not merchant:
        log.warning(f"No merchant found for trigger {trigger_id}")
        return None

    category = _find_category_for_merchant(merchant)

    # Customer (optional — for customer-scoped triggers)
    customer = None
    customer_id = trigger_payload.get("customer_id")
    if customer_id:
        customer = _get_payload("customer", customer_id)

    return {
        "trigger": {**trigger_payload, "id": trigger_id},
        "merchant": merchant,
        "category": category,
        "customer": customer,
        "merchant_id": merchant_id,
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/v1/healthz")
async def healthz():
    """Liveness probe — returns status + context inventory."""
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - START_TIME),
        "contexts_loaded": _context_counts(),
    }


@app.get("/v1/metadata")
async def metadata():
    """Bot identity — returned to the judge."""
    return {
        "bot_name": "Vera Message Intelligence Engine",
        "version": "1.0.0",
        "author": "Roshan S",
        "model": "deterministic rules engine",
        "team_members": ["Roshan S"],
        "contact_email": "your-email@gmail.com",
    }


@app.post("/v1/context")
async def push_context(body: ContextBody):
    """
    Receive a context push from the judge.
    Idempotent by (scope, context_id, version).
    Higher version replaces lower version atomically.
    """
    scope = body.scope.lower()
    if scope not in VALID_SCOPES:
        return JSONResponse(
            status_code=400,
            content={
                "accepted": False,
                "reason": "invalid_scope",
                "details": f"scope must be one of {sorted(VALID_SCOPES)}, got '{body.scope}'",
            },
        )

    key = (scope, body.context_id)
    existing = contexts.get(key)

    if existing:
        if existing["version"] > body.version:
            # We have a newer version — reject stale push
            return JSONResponse(
                status_code=409,
                content={
                    "accepted": False,
                    "reason": "stale_version",
                    "current_version": existing["version"],
                },
            )
        if existing["version"] == body.version:
            # Idempotent — same version, no-op but still ack
            return {
                "accepted": True,
                "ack_id": f"ack_{body.context_id}_v{body.version}_noop",
                "stored_at": existing["stored_at"],
            }

    stored_at = _now_iso()
    contexts[key] = {
        "version": body.version,
        "payload": body.payload,
        "stored_at": stored_at,
    }
    log.info(f"Context stored: scope={scope} id={body.context_id} v={body.version}")

    return {
        "accepted": True,
        "ack_id": f"ack_{body.context_id}_v{body.version}",
        "stored_at": stored_at,
    }


@app.post("/v1/tick")
async def tick(body: TickBody):
    """
    Periodic wake-up. Bot inspects available triggers and emits proactive actions.
    Picks the highest priority trigger if multiple are available.
    """
    actions = []

    # Support simple context_id form (challenge-brief style)
    trigger_ids = body.available_triggers or []
    if body.context_id and body.context_id not in trigger_ids:
        trigger_ids = [body.context_id] + trigger_ids

    # 1. Resolve all triggers and assign priority
    resolved_triggers = []
    priorities = {
        "search_spike": 10, "conversion_drop": 9, "repeat_drop": 8,
        "competitor_offer": 8, "festival": 7, "inactivity": 5
    }
    
    for trigger_id in trigger_ids:
        trigger_entry = contexts.get(("trigger", trigger_id))
        if not trigger_entry:
            continue
        
        payload = trigger_entry["payload"]
        kind = payload.get("kind", payload.get("type", "")).lower()
        score = priorities.get(kind, 1)
        resolved_triggers.append((score, trigger_id, trigger_entry))

    # 2. Pick highest priority trigger
    if resolved_triggers:
        resolved_triggers.sort(key=lambda x: x[0], reverse=True)
        # Select ONLY the highest priority trigger
        trigger_ids = [resolved_triggers[0][1]]
    else:
        trigger_ids = []

    for trigger_id in trigger_ids:
        trigger_entry = contexts.get(("trigger", trigger_id))
        if not trigger_entry:
            log.debug(f"Tick: trigger {trigger_id} not in context store — skipping")
            continue

        trigger_payload = trigger_entry["payload"]

        # Check suppression key
        suppression_key = trigger_payload.get("suppression_key", trigger_id)
        if suppression_key in sent_suppressions:
            log.debug(f"Tick: {trigger_id} suppressed (key={suppression_key})")
            continue

        # Check expiry
        expires_at = trigger_payload.get("expires_at")
        if expires_at:
            try:
                exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) > exp:
                    log.info(f"Tick: trigger {trigger_id} expired at {expires_at}")
                    continue
            except Exception:
                pass  # malformed expiry — proceed anyway

        # Build compose payload
        compose_input = _build_compose_payload(trigger_id, trigger_payload)
        if not compose_input:
            continue

        # Run rules engine
        try:
            result = compose(compose_input)
        except Exception as e:
            log.error(f"Compose error for {trigger_id}: {e}")
            continue

        message_body = result["message"]
        if not message_body:
            continue

        merchant_id = compose_input.get("merchant_id") or "unknown"
        customer_id = trigger_payload.get("customer_id")
        conv_id = f"conv_{merchant_id}_{trigger_id}"

        # Determine send_as
        trigger_scope = trigger_payload.get("scope", "merchant")
        send_as = "merchant_on_behalf" if trigger_scope == "customer" else "vera"

        # Build template params from message (first 3 meaningful tokens)
        words = message_body.split()
        template_params = [words[0] if words else merchant_id, result["trigger_kind"], result["suppression_key"]]

        action = {
            "conversation_id": conv_id,
            "merchant_id": merchant_id,
            "customer_id": customer_id,
            "send_as": send_as,
            "trigger_id": trigger_id,
            "template_name": f"vera_{result['trigger_kind']}_v1",
            "template_params": template_params,
            "body": message_body,
            "cta": result["cta"],
            "suppression_key": suppression_key,
            "rationale": result["rationale"],
        }
        actions.append(action)

        # Mark suppressed so we don't re-send this tick
        sent_suppressions.add(suppression_key)

        # Record conversation start
        if conv_id not in conversations:
            conversations[conv_id] = {
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "history": [],
                "sent_bodies": set(),
            }
        conversations[conv_id]["history"].append({
            "role": "vera",
            "body": message_body,
            "at": _now_iso(),
        })
        conversations[conv_id]["sent_bodies"].add(message_body)

        log.info(f"Tick: action generated conv={conv_id} trigger={trigger_id}")

    log.info(f"Tick complete: {len(actions)} action(s) for {len(trigger_ids)} trigger(s)")
    return {"actions": actions}


@app.post("/v1/reply")
async def reply(body: ReplyBody):
    """
    Handle an inbound reply from the simulated merchant or customer.
    Returns: { action: send|wait|end, body?, wait_seconds?, rationale }
    """
    # Support simple `reply` field (challenge-brief §5 style)
    inbound = body.message or body.reply or ""
    conv_id = body.conversation_id
    merchant_id = body.merchant_id

    # Look up conversation state
    conv = conversations.get(conv_id, {})
    history = conv.get("history", [])
    sent_bodies = conv.get("sent_bodies", set())

    # Record inbound turn
    turn = {
        "role": body.from_role or "merchant",
        "body": inbound,
        "at": body.received_at or _now_iso(),
    }
    if conv_id in conversations:
        conversations[conv_id]["history"].append(turn)
    else:
        conversations[conv_id] = {
            "merchant_id": merchant_id,
            "customer_id": body.customer_id,
            "history": [turn],
            "sent_bodies": set(),
        }

    # Delegate to engine reply handler
    response = handle_reply(inbound, history)

    # Anti-repetition guard — if we're about to send something we sent before, rephrase
    if response.get("action") == "send":
        outbound = response.get("body", "")
        if outbound in sent_bodies:
            outbound = outbound + " Let me know if there's anything else I can help with."
            response["body"] = outbound
        sent_bodies.add(outbound)
        conversations[conv_id]["sent_bodies"] = sent_bodies
        conversations[conv_id]["history"].append({
            "role": "vera",
            "body": outbound,
            "at": _now_iso(),
        })

    log.info(f"Reply: conv={conv_id} intent={classify_reply(inbound)} action={response['action']}")
    return response


# ---------------------------------------------------------------------------
# Optional teardown endpoint (per testing brief §11)
# ---------------------------------------------------------------------------

@app.post("/v1/teardown")
async def teardown():
    """Wipe all in-memory state at end of test."""
    contexts.clear()
    conversations.clear()
    sent_suppressions.clear()
    log.info("Teardown: all state wiped.")
    return {"status": "wiped"}


# ---------------------------------------------------------------------------
# Global error handler — always return valid JSON
# ---------------------------------------------------------------------------

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_server_error", "detail": str(exc)},
    )