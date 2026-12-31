# SvgBot: Agent API (MPP / x402)

Instructions for autonomous agents paying **$0.50 USD per image conversion** and retrieving fontless SVG output.

## Discovery

| Resource | URL |
|----------|-----|
| Agent instructions (JSON) | `GET /.well-known/agent-api` |
| MPP / x402 discovery | `GET /.well-known/mpp-discovery` |
| Health and payment readiness | `GET /health` |

Replace `https://your-host` with your deployed API base URL (e.g. `http://127.0.0.1:8000` in development).

## Pricing

- **Base price: $0.50 USD** (`PRICE_PER_CONVERSION_USD=0.50`), scaling up dynamically with file complexity when `X402_DYNAMIC_PRICING=true` (capped at `X402_MAX_PRICE_USD=2.00`):
  - `simple` (score `< 0.25`, e.g. clean flat logos): **1.0x** (`$0.50`)
  - `standard` (score `0.25-0.49`, e.g. detailed multi-color logos / high quality): **1.5x** (`$0.75`)
  - `complex` (score `0.50-0.74`, e.g. gradient illustrations / high-res art): **2.0x** (`$1.00`)
  - `ultra` (score `>= 0.75`, e.g. dense high-res photos / ultra-detailed art): **3.0x** (`$1.50`)
- Complexity is scored deterministically from image kind (`logo` / `illustration` / `photo`), resolution, color/gradient richness, edge density, encoded file size, and requested `quality` tier.
- Call **`POST /api/estimate`** (free) with the same `file` and `quality` fields to preview the exact tier, score breakdown, and USD price before signing.
- Every `POST /api/vectorize` response (both `402` challenges and `200` paid responses) also includes `X-SvgBot-Complexity-Tier`, `X-SvgBot-Complexity-Score`, and `X-SvgBot-Price-USD` headers.
- Poll and download endpoints are **free** after the job is created.
- Invalid requests (such as 400 missing file, 413 oversized photo, or 503 worker queue full) are not settled.

## Enable payments (server operator)

```env
PAYMENTS_ENABLED=true
PRICE_PER_CONVERSION_USD=0.50

# x402 (EVM USDC exact scheme, dynamic complexity pricing)
X402_ENABLED=true
X402_EVM_ADDRESS=0x...
# Base Sepolia testnet (supported by https://x402.org/facilitator):
X402_NETWORK=eip155:84532
X402_FACILITATOR_URL=https://x402.org/facilitator
# Optional Bearer token if using an authenticated facilitator (e.g. mainnet):
X402_FACILITATOR_API_KEY=
X402_DYNAMIC_PRICING=true
X402_MAX_PRICE_USD=2.00

# Dedicated multi-thread + multi-process worker pool
WORKER_MAX_WORKERS=0
WORKER_MAX_QUEUE_SIZE=64
WORKER_EXECUTION_MODE=process

# MPP (Tempo), optional
MPP_SECRET_KEY=sk_...
MPP_TEMPO_RECIPIENT=0x...
MPP_TEMPO_CURRENCY=0x20c0000000000000000000000000000000000000
```

`x402[fastapi,evm]` is included in `backend/requirements.txt` (and `backend/requirements-payments.txt` also adds `pympp` for MPP):

```bash
pip install -r backend/requirements-payments.txt
```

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

When `PAYMENTS_ENABLED=true` and `X402_ENABLED=true`, **x402 middleware** protects `POST /api/vectorize` at **$0.50** (exact USDC scheme on the configured EVM network).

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

SvgBot also supports **MPP Tempo charge** for one-shot API payments. When MPP is configured and the request was not already paid via x402, the server calls `mpp.charge(request, amount="0.50")` on `POST /api/vectorize`.

### Agent steps

1. Read `GET /.well-known/mpp-discovery` to confirm `price_per_conversion_usd` and `payment_protocols`.
2. Use the [MPP client SDK](https://mpp.dev/guides/one-time-payments) (`pympp`) or a Tempo-capable wallet to fund a **$0.50** charge intent.
3. Send the same multipart `POST /api/vectorize` with MPP payment headers/credentials required by your client.
4. If payment is missing or invalid, the API returns **402 Payment Required**.

References: [MPP one-time payments](https://mpp.dev/guides/one-time-payments), [Tempo charge](https://mpp.dev/payment-methods/tempo/charge).

---

## Unpaid mode (development)

When `PAYMENTS_ENABLED=false`, agents can call `POST /api/vectorize` without payment. Discovery lists `price_usd: "0"` and `payment_protocols: []`.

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
