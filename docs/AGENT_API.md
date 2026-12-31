# SvgBot: Agent API (MPP / x402)

Instructions for autonomous agents paying **$0.01 - $0.03 USD per image conversion** by default and retrieving fontless SVG output.

## Discovery

| Resource | URL |
|----------|-----|
| Agent instructions (JSON) | `GET /.well-known/agent-api` |
| MPP / x402 discovery | `GET /.well-known/mpp-discovery` |
| Health and payment readiness | `GET /health` |

Replace `https://your-host` with your deployed API base URL (e.g. `http://127.0.0.1:8000` in development).

## Pricing

- **Base price: $0.01 USD** (`PRICE_PER_CONVERSION_USD=0.01`), scaling up dynamically with file complexity when `X402_DYNAMIC_PRICING=true` (capped at `X402_MAX_PRICE_USD=0.03` for both x402 and MPP):
  - `simple` (score `< 0.25`, e.g. clean flat logos): **1.0x** (`$0.01`)
  - `standard` (score `0.25 to < 0.50`, e.g. detailed multi-color logos): **1.5x** (`$0.015`)
  - `complex` (score `0.50 to < 0.75`, e.g. gradient illustrations / high-res art): **2.0x** (`$0.02`)
  - `ultra` (score `>= 0.75`, e.g. dense high-res photos / ultra-detailed art): **3.0x** (`$0.03`)
- Complexity is scored deterministically from image kind (`logo` / `illustration` / `photo`), resolution, color/gradient richness, edge density, encoded file size, and requested `quality` tier.
- `quality=high` adds 0.14 to the score. Ultra is a billing tier, not a `quality` option. URL-only requests use a fallback score of 0.15 before the quality adjustment.
- Call **`POST /api/estimate`** (free) with the same `file` and `quality` fields to preview the exact tier, score breakdown, and USD price before signing.
- Every `POST /api/vectorize` response (both `402` challenges and `200` paid responses) also includes `X-SvgBot-Complexity-Tier`, `X-SvgBot-Complexity-Score`, and `X-SvgBot-Price-USD` headers.
- Poll and download endpoints are **free** after the job is created.
- Invalid requests (such as 400 missing file, 413 oversized photo, or 503 worker queue full) are not settled.

## Enable payments (server operator)

```env
PAYMENTS_ENABLED=true
PRICE_PER_CONVERSION_USD=0.01

# x402 (EVM USDC exact scheme, dynamic complexity pricing)
X402_ENABLED=true
X402_EVM_ADDRESS=0x...
# Base Sepolia testnet (supported by https://x402.org/facilitator):
X402_NETWORK=eip155:84532
X402_FACILITATOR_URL=https://x402.org/facilitator
# Optional Bearer token if using an authenticated facilitator:
X402_FACILITATOR_API_KEY=
# Optional Coinbase CDP mainnet facilitator (install cdp-sdk; auto-switches URL):
X402_CDP_API_KEY_ID=
X402_CDP_API_KEY_SECRET=
X402_DYNAMIC_PRICING=true
X402_MAX_PRICE_USD=0.03

# MPP (Tempo charge intent; can run alongside x402 on the same endpoint)
MPP_SECRET_KEY=your_64_char_hex_secret
MPP_TEMPO_RECIPIENT=0x...
MPP_TEMPO_CURRENCY=0x20c0000000000000000000000000000000000000
MPP_TEMPO_CHAIN_ID=4217
MPP_TEMPO_RPC_URL=
MPP_REALM=svg.bot

# Optional: keep browser web UI free (rate-limited per IP) while agents pay
PAYMENTS_FREE_WEB_UI=false
WEB_UI_ALLOWED_ORIGINS=https://svg.bot
WEB_UI_FREE_RATE_LIMIT_PER_HOUR=3

# Dedicated multi-thread + multi-process worker pool
WORKER_MAX_WORKERS=0
WORKER_MAX_QUEUE_SIZE=64
WORKER_EXECUTION_MODE=process
```

Both `x402[fastapi,evm]` and `pympp>=0.35.0` are included in `backend/requirements.txt` and `backend/Dockerfile` out of the box (for Coinbase CDP mainnet JWT auth, also install `cdp-sdk`).

Confirm readiness via `GET /health`: verify `"payments": true`, `"payment_protocols"` includes `"x402"`, and `"x402.configured"` is `true`. Note that `https://x402.org/facilitator` supports Base Sepolia (`eip155:84532`); for Base mainnet (`eip155:8453`), point `X402_FACILITATOR_URL` at a mainnet facilitator.

## Workflow (all agents)

1. **Discover**: `GET /.well-known/agent-api` for pricing, protocols, and step-by-step payment notes.
2. **Pay** (if `payment.enabled`): attach x402 or MPP credentials to the vectorize request (see below).
3. **Vectorize**: `POST /api/vectorize` (multipart).
4. **Poll**: `GET /api/jobs/{job_id}` until `status` is `completed` or `failed`.
5. **Download**: `GET /api/jobs/{job_id}/svg` or use `result.svg` from the job payload.

### POST /api/vectorize

**Content-Type:** `multipart/form-data`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file` | file | required (or `image_url`) | PNG, JPEG, WebP, etc. (max 20 MB) |
| `image_url` | string | optional | Direct public URL to an image when not uploading `file` |
| `quality` | string | `standard` | `standard` or `high` |
| `engine` | string | `auto` | `auto` (default), `vtracer_smooth`, `vtracer_mono`, `vtracer` |
| `fontless` | string | `true` | Strip text elements from SVG |

**Response (200):**

```json
{ "job_id": "abc123..." }
```

**Job status (200):**

```json
{
  "job_id": "abc123",
  "status": "completed",
  "progress": "Done",
  "result": {
    "svg": "<svg ...>",
    "width": 512,
    "height": 512,
    "metrics": {
      "dino_score": 0.97,
      "lpips": 0.98,
      "engine": "vtracer_smooth",
      "ms": 1200
    }
  }
}
```

---

## x402 (HTTP 402 Payment Required)

When `PAYMENTS_ENABLED=true` and `X402_ENABLED=true`, **x402 middleware** protects `POST /api/vectorize` starting at **$0.01** up to **$0.03** by default (exact USDC scheme on the configured EVM network).

### Agent steps

1. `POST /api/vectorize` **without** payment -> **402** with `PAYMENT-REQUIRED` header (Base64 JSON: scheme, amount in atomic USDC units, `payTo`, network, asset).
2. Sign the payment payload (USDC **exact** scheme) for the advertised chain and recipient.
3. **Retry** the identical multipart request with header **`PAYMENT-SIGNATURE`** (Base64 signed payload).
4. On success: **200** + `{ "job_id": "..." }` and **`PAYMENT-RESPONSE`** header with settlement info.
5. Poll job endpoints as usual (no extra payment).

References: [x402 docs](https://docs.x402.org), [HTTP 402 concept](https://docs.x402.org/core-concepts/http-402).

### Example (curl outline)

```bash
BASE=https://your-host

# Unpaid request -> learn payment requirements
curl -i -X POST "$BASE/api/vectorize" \
  -F "file=@logo.png" \
  -F "quality=standard" \
  -F "fontless=true"
# -> 402, read PAYMENT-REQUIRED

# Paid retry (signature from your x402 client wallet)
curl -i -X POST "$BASE/api/vectorize" \
  -H "PAYMENT-SIGNATURE: <base64-payload>" \
  -F "file=@logo.png" \
  -F "quality=standard" \
  -F "fontless=true"
# -> 200 {"job_id":"..."} + PAYMENT-RESPONSE header
```

Use an [x402 client library](https://docs.x402.org) for your stack rather than hand-rolling signatures.

---

## MPP (Machine Payments Protocol)

SvgBot supports **MPP Tempo charge** (`pympp>=0.35.0`) standalone or **simultaneously alongside x402** on `POST /api/vectorize`, using the exact same dynamic complexity-based pricing tiers.

### Agent steps

1. (Optional) Call `POST /api/estimate` with your file to preview the complexity tier and USD price.
2. `POST /api/vectorize` without payment -> **402** with `WWW-Authenticate: Payment ...` challenge (when x402 is also enabled, the same `402` response advertises both `PAYMENT-REQUIRED` and `WWW-Authenticate`).
3. Use [pympp](https://mpp.dev/guides/one-time-payments) or a Tempo-capable wallet to sign the Tempo charge credential for the advertised challenge amount.
4. Retry the same multipart `POST /api/vectorize` with `Authorization: Payment ...`.
5. On success: **200** + `{ "job_id": "..." }` and **`Payment-Receipt`** header.

References: [MPP one-time payments](https://mpp.dev/guides/one-time-payments), [Tempo charge](https://mpp.dev/payment-methods/tempo/charge).

---

## Unpaid mode and optional free web UI

- When `PAYMENTS_ENABLED=false`, agents can call `POST /api/vectorize` without payment. Discovery lists `price_usd: "0"` and `payment_protocols: []`.
- When `PAYMENTS_ENABLED=true`, you can optionally set `PAYMENTS_FREE_WEB_UI=true` (plus `WEB_UI_ALLOWED_ORIGINS` and `WEB_UI_FREE_RATE_LIMIT_PER_HOUR`, default `3`) so human visitors on the official browser UI get a rate-limited free quota while automated agents still receive `402 Payment Required` (and once a browser IP exhausts its hourly quota, it also falls back to `402`).

---

## Errors

| Code | Meaning |
|------|---------|
| 402 | Payment required, invalid signature, or settlement failed |
| 503 | Payments enabled with no active processor, or worker queue is full (check `Retry-After`) |
| 413 | File too large or photo exceeds dimension limit |
| 409 | SVG not ready (job still running) |
| 404 | Unknown job_id |

---

## Human UI

The React UI at `/` uses the same API without agent payment headers when payments are disabled. Agents should always use the discovery endpoints above when integrating programmatically.
