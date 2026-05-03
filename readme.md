# Vera Message Bot — magicpin AI Challenge Submission

**Author**: Roshan  
**Version**: 1.0.0  
**Stack**: Python 3.11 · FastAPI · Deterministic Rules Engine  
**Deploy target**: Render.com  

---

## What this is

A production-ready FastAPI server that acts as the message engine behind **Vera** — magicpin's merchant AI assistant. The bot receives merchant, category, trigger, and customer contexts, stores them in memory, and generates high-signal, grounded engagement messages for merchants on WhatsApp.

This is **not a generic chatbot**. Every message is rooted in real metrics from the payload — no invented numbers, no hallucinated data.

---

## Approach

## Architecture Flow
The bot follows a linear, predictable execution path for every tick:
**Context Ingestion** → **Trigger Analysis** → **Priority Scoring** → **Message Composition** → **Reply Handling**

### The 4-Context Model

Every message is composed from four input layers:

| Context | What it contributes |
|---|---|
| **CategoryContext** | Voice profile (tone/taboos), peer benchmarks, offer catalog, digest items |
| **MerchantContext** | Performance metrics, active offers, customer aggregate, signals |
| **TriggerContext** | The specific event prompting this message (spike, drop, festival, digest, etc.) |
| **CustomerContext** | (Optional) Patient identity, visit history, lapse state, preferences |

### Deterministic Rules Engine (`engine.py`)

The engine uses a dispatch table of **17 trigger-kind strategies**. Each strategy:

1. Extracts real numbers from the payload (searches, drop %, offer titles, festival names, etc.)
2. Fills a template that enforces the rules:
   - One clear CTA per message
   - No fake claims — only payload-sourced data
   - Category voice enforced (clinical/peer tone for dentists/doctors; energetic for salons/gyms)
   - Service+price offer format preferred over generic discounts

```python
compose(payload) → { message, cta, suppression_key, rationale, trigger_kind, payload_hash }
```

**Same input → same output.** Determinism is guaranteed because the rules engine contains no randomness or LLM calls. The `payload_hash` field lets evaluators audit and replay any message.

### Trigger Prioritization
When multiple triggers are available during a `/v1/tick`, they are assigned a priority score and only the highest priority trigger is executed.
- `search_spike`: 10
- `conversion_drop`: 9
- `repeat_drop` / `competitor_offer`: 8
- `festival`: 7
- `inactivity`: 5

### Category-Aware Messaging
Messages automatically adapt their vocabulary based on the `category_slug`:
- **Dentists/Doctors**: "patients", "book a checkup", "hygiene"
- **Restaurants**: "diners", "capture walk-ins", "dinner demand"
- **Gyms**: "members", "drive renewals", "trial sessions"
- **Pharmacies**: "patients", "drive refill reminders", "medicine demand"
- **Salons**: "clients", "book appointments", "grooming"

### Supported Trigger Kinds

| Trigger Kind | Message Strategy |
|---|---|
| `search_spike` | "{N} people nearby searched for {category}. Want to send them {offer}?" |
| `repeat_drop` | "Repeat visits down {drop}%. Send a comeback offer?" |
| `conversion_drop` | "Conversions dropped {drop}% this week. Launch {offer} to recover?" |
| `competitor_offer` | "Nearby competitors running offers. Push {offer} today?" |
| `inactivity` | "No recent activity. Re-engage with {offer}?" |
| `festival` / `festival_upcoming` | "{festival} demand rising. Launch {offer} for walk-ins?" |
| `weather_change` / `weather_heatwave` | Weather-adaptive traffic nudge |
| `research_digest` / `research_digest_release` | Clinical/research framing with source citation |
| `perf_spike` | Convert elevated visibility into bookings |
| `perf_dip` | Recover declining call volume |
| `competitor_opened` | Defensive loyalty offer |
| `milestone_reached` | Celebratory offer nudge |
| `recall_due` | Patient recall reminder (customer-facing, on-behalf-of-merchant) |
| `review_theme_emerged` | Reputation management offer |
| `dormant_with_vera` | Win-back re-engagement |
| Fallback | Broad "customers exploring {category}" nudge |

### Reply Handler

Inbound replies are classified by regex intent detection:

| Intent | Detected pattern | Bot action |
|---|---|---|
| `accept` | yes / sure / go ahead / haan / bilkul | `send` — confirm and close loop |
| `later` | later / kal / remind / baad mein | `wait` 3600s |
| `reject` | no / nahi / stop / don't | `end` |
| `hostile` | spam / block / useless / bakwaas | `end` |
| `auto_reply` | "Thank you for contacting…" (WhatsApp Business canned) | `wait` 300s — skip turn |
| `unknown` | Anything else | `send` — ask for single YES clarification |

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/healthz` | Liveness probe |
| `GET` | `/v1/metadata` | Bot identity |
| `POST` | `/v1/context` | Receive context push (idempotent by version) |
| `POST` | `/v1/tick` | Periodic wake-up; emit proactive messages |
| `POST` | `/v1/reply` | Handle inbound merchant/customer reply |
| `POST` | `/v1/teardown` | Wipe all state (end of test) |

### POST /v1/context

```json
{
  "scope": "merchant",
  "context_id": "m_001",
  "version": 1,
  "payload": { ... }
}
```

Response: `{ "accepted": true, "ack_id": "ack_m_001_v1", "stored_at": "..." }`  
Version conflict (409): `{ "accepted": false, "reason": "stale_version", "current_version": 5 }`

### POST /v1/tick

```json
{
  "now": "2026-05-03T10:00:00Z",
  "available_triggers": ["trg_search_spike_001", "trg_recall_priya"]
}
```

Response:
```json
{
  "actions": [
    {
      "conversation_id": "conv_m_001_trg_search_spike_001",
      "merchant_id": "m_001",
      "send_as": "vera",
      "trigger_id": "trg_search_spike_001",
      "body": "Dr. Meera, 247 people nearby searched for dentists...",
      "cta": "binary_yes",
      "rationale": "..."
    }
  ]
}
```

### POST /v1/reply

```json
{
  "conversation_id": "conv_001",
  "merchant_id": "m_001",
  "message": "yes go ahead",
  "turn_number": 2
}
```

Response:
```json
{ "action": "send", "body": "Done ✅ — sending now...", "cta": "open_ended", "rationale": "..." }
```

---

## Project Structure

```
magicpin-vera/
├── main.py          — FastAPI server (all 6 endpoints)
├── engine.py        — Deterministic rules engine (compose + reply handler)
├── requirements.txt — Dependencies
└── README.md        — This file
```

---

## Deployment on Render.com

1. **Create a new Web Service** on Render
2. **Connect your GitHub repo** (push this folder as a repo)
3. **Settings**:
   - Build command: `pip install -r requirements.txt`
   - Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
   - Environment: Python 3.11
4. **Deploy** → Render gives you a public HTTPS URL

Your bot URL will be: `https://your-app-name.onrender.com`

### Local testing

```bash
# Install dependencies
pip install -r requirements.txt

# Run server
uvicorn main:app --host 0.0.0.0 --port 8080 --reload

# Test health check
curl http://localhost:8080/v1/healthz

# Push a context
curl -X POST http://localhost:8080/v1/context \
  -H "Content-Type: application/json" \
  -d '{
    "scope": "merchant",
    "context_id": "m_001",
    "version": 1,
    "payload": {
      "merchant_id": "m_001",
      "identity": { "name": "Dr. Meera Dental" },
      "category_slug": "dentists",
      "performance": { "views": 2410, "ctr": 0.021 },
      "offers": [{ "title": "Dental Cleaning @ ₹299", "status": "active" }],
      "customer_aggregate": { "lapsed_count": 78 }
    }
  }'

# Push a trigger and tick
curl -X POST http://localhost:8080/v1/context \
  -H "Content-Type: application/json" \
  -d '{
    "scope": "trigger",
    "context_id": "trg_001",
    "version": 1,
    "payload": {
      "kind": "search_spike",
      "merchant_id": "m_001",
      "searches": 247,
      "suppression_key": "search_spike:m_001:2026-W18"
    }
  }'

curl -X POST http://localhost:8080/v1/tick \
  -H "Content-Type: application/json" \
  -d '{ "now": "2026-05-03T10:00:00Z", "available_triggers": ["trg_001"] }'

# Run judge simulator (from challenge kit)
export BOT_URL=http://localhost:8080
python judge_simulator.py
```

---

## Design Decisions

### Why deterministic rules instead of pure LLM?

1. **Speed**: Rules execute in <5ms vs 3-10s for an LLM call. Judge timeout is 30s.
2. **No hallucination**: Rules only insert values from the payload. An LLM might invent "42% improvement" when the real number is 28%.
3. **Auditability**: Every message has a `payload_hash` and `trigger_kind` — you can replay any past send and get the exact same output.
4. **Reliability**: No API dependency during the test window. No rate limits, no outage risk.

### Why no database?

The testing brief explicitly says in-memory is fine, and the test window is 60 minutes. Using Redis or SQLite would add deployment complexity with no benefit.

### Anti-repetition

The bot tracks `sent_bodies` per conversation. If a reply response would duplicate a previously sent body, it appends a follow-up clause. The judge penalizes verbatim repeats.

### Auto-reply detection

WhatsApp Business canned responses are detected by regex (`"Thank you for contacting"`, `"automated response"`, etc.) and routed to `wait` instead of consuming a conversation turn — addressing one of Vera's documented production pain points.

---

## Scoring Checklist

| Rubric dimension | How this submission addresses it |
|---|---|
| **Specificity** | All numbers pulled from payload (searches, drop%, CTR, lapsed count, offer price) |
| **Category fit** | Clinical/peer voice for dentists/doctors; taboos respected; service+price format |
| **Merchant fit** | Uses merchant name, specific offer titles, customer aggregate stats |
| **Decision quality** | Suppression prevents duplicates; urgency-based trigger selection; graceful exits |
| **Engagement compulsion** | Loss aversion, social proof, curiosity, low-friction single binary CTA |