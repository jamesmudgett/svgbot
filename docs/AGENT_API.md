# SvgBot: Agent API (AWS Billing, USDC and MPP)

Instructions for autonomous agents paying **$0.01 - $0.03 USD per image conversion** by default and retrieving fontless SVG output.

## Discovery

| Resource | URL |
|----------|-----|
| OpenAPI 3.1 with Tempo offers when MPP is configured | `GET /openapi.json` |
| Agent instructions (JSON) | `GET /.well-known/agent-api` |
| MPP / x402 discovery | `GET /.well-known/mpp-discovery` |
| AWS Marketplace quote-signing public key (when configured) | `GET /.well-known/jwks.json` |
| Health and payment readiness | `GET /health` |

Replace `https://your-host` with your deployed API base URL (e.g. `http://127.0.0.1:8000` in development).

## How Auto chooses a trace

With `engine=auto`, SvgBot looks at the image's palette, edge density and transparency. It tries several VTracer settings and renders each candidate SVG back to pixels to compare it with the source. For example, a two-color logo can also get a monochrome trace that isolates its solid colors before tracing the outlines. Photos skip the smooth-curve and monochrome passes.

For logos, the ranking balances how closely the colors and contours match, then subtracts a penalty for extra paths and jagged segments. A clean curve can beat a staircase of tiny lines even if their colors match equally well. Illustrations and photos rank by color fidelity across several resolutions. After selection, SvgBot can refine areas that still differ from the original.

The completed job's `result.metrics` includes `engine`, `candidate_scores` and `decision`. For logos, the displayed `mean` is before the path penalty, so the highest mean need not win. The conversion quote covers all the trials for that job.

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
- EVM payments do not settle on HTTP errors. AWS Marketplace charges when it issues a payment token, before the paid retry. See [AWS Billing](#aws-billing) for retry behavior.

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
# Optional Coinbase CDP facilitator (auto-switches the default URL, not the network):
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

The default backend image installs `x402[fastapi,evm,extensions]`, `cdp-sdk` for Coinbase JWT authentication, and `pympp` from `backend/requirements.txt`.

For EVM, confirm readiness via `GET /health`: verify `"payments": true`, `"payment_protocols"` includes `"x402"`, and `"x402.configured"` is `true`. Note that `https://x402.org/facilitator` supports Base Sepolia (`eip155:84532`); for Base mainnet (`eip155:8453`), point `X402_FACILITATOR_URL` at a mainnet facilitator.

### Coinbase Bazaar listing

With EVM x402 configured, the `PAYMENT-REQUIRED` header on `POST /api/vectorize` includes `extensions.bazaar` with multipart inputs, a public example and the JSON job response schema. The example uses `https://svg.bot/assets/fox.png`, not a buyer's image. The price in `accepts` is the quote for the current request.

1. Deploy the backend with the updated requirements. For a Base mainnet listing, use `X402_NETWORK=eip155:8453` and the Coinbase CDP facilitator with the existing CDP key pair. No additional discovery key is needed.
2. Check the public POST route with the [Agentic Market validator](https://agentic.market/validate) or the API below. Look for `valid: true` and `simulation.outcome: "accepted"`. Validation does not spend funds or publish a listing.

```bash
curl -sS https://api.cdp.coinbase.com/platform/v2/x402/validate \
  -H 'Content-Type: application/json' \
  -d '{"resource":"https://api.svg.bot/api/vectorize","method":"POST"}'
```

3. Complete one authorized paid conversion with a funded Base USDC buyer using an x402 v2 client that echoes `resource` and `extensions.bazaar` in its payment payload. The example URL at standard quality costs $0.01 with default settings. MPP, AWS Billing and free browser conversions do not trigger CDP indexing.
4. Allow up to 15 minutes after settlement, then search [Agentic Market](https://agentic.market) for SvgBot. Indexing is subject to [Coinbase metadata screening](https://docs.cdp.coinbase.com/x402/seller/get-discovered).

## AWS Billing

Agents can pay per conversion on their AWS bill using [AgentCore payments](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/payments-process-payment.html). This is an x402 v2 **fiat** option (`aws:base`, `iso4217:USD`), independent of the EVM `X402_ENABLED` switch. No wallet, AWS access keys or metering calls are needed on the SvgBot server.

### Seller setup on DigitalOcean

1. Register as an AWS Marketplace seller and create a [SaaS API-based agent tool product with Agentic Commerce access](https://docs.aws.amazon.com/marketplace/latest/userguide/agentic-commerce-products.html). Keep visibility limited for testing. Copy the `prod-...` product ID.
2. Generate a dedicated P-384 signing key in a secure environment, for example `openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:secp384r1 -out /secure/path/quote.pem`. Store the PEM as an encrypted App Platform runtime secret. Never commit it. All replicas must use the same key and key ID.
3. Use a persistent, shared Redis or Valkey instance with TLS and `noeviction`. Set its `rediss://` connection URL as a runtime secret. Allow `PING`, `SET` and `DEL` for `svgbot:aws:*`. Losing replay records can allow a paid request to run twice. Do not flush the store during deployments.
4. Configure the API component (see [.do/app.api.yaml](../.do/app.api.yaml)). The two payment switches must both be true. `PAYMENTS_ENABLED` also affects the browser UI, so configure the optional free tier first if needed.

```env
PAYMENTS_ENABLED=true
AWS_BILLING_ENABLED=true
AWS_BILLING_ENDPOINT=https://api.svg.bot/api/vectorize
AWS_BILLING_PRODUCT_ID=prod-example123
AWS_BILLING_KEY_ID=svgbot-1
# Runtime secrets: AWS_BILLING_PRIVATE_KEY (PEM, real or escaped newlines)
# and AWS_BILLING_REDIS_URL (rediss://...).
```

5. Register that exact HTTPS endpoint, an estimated price of `0.01 to 0.03` USD for the default tiers, and `https://api.svg.bot/.well-known/jwks.json` as the [public key source](https://docs.aws.amazon.com/marketplace/latest/userguide/agentic-commerce-signing-key.html). Use your own hostname for both URLs. Serve the JWKS directly without redirects. Allow outbound HTTPS to `agenticcommerce-marketplace.us-east-1.api.aws` for AWS public keys. Rate-limit the endpoint at ingress and preserve payment and DPoP headers without logging them.
6. Verify `/health` lists `aws_billing` as configured, then check a valid unpaid conversion returns an `aws:base` option. Configuration alone does not prove store connectivity or Marketplace approval. Test a purchase with an allowlisted buyer before publishing. A real `ProcessPayment` call can incur charges.

The backend uses the [AWS seller SDK](https://pypi.org/project/fiat-extension-for-x402/). Quotes expire after five minutes and bind the product, endpoint, price, file contents or URL, and conversion options. For URLs, the remote bytes are fetched only when the job runs. AWS verifies the seller signature; SvgBot checks AWS's signed token, the embedded quote and any DPoP binding. Each verified payment ID and proof ID is claimed atomically across replicas. Only the active seller key is served, so drain outstanding quotes before rotating keys.

### Agent checkout

1. Submit `POST /api/vectorize`. Base64-decode the `PAYMENT-REQUIRED` header as JSON. From `accepts`, select the entry with `network: "aws:base"` and check its decimal USD `amount`. Do not assume it is first.
2. With an AWS Billing connector and payment session, call AgentCore `ProcessPayment` with `paymentType: "AWS_BILLING_X402"`, `paymentInstrumentId: "aws.agentcorepayments.awsbilling.v1"` and `paymentInput.awsBillingX402: {"version":"2","payload":<unchanged entry>}`. Use the same `clientToken` for retries of that purchase.
3. Retry the same conversion before both tokens expire. Send `PAYMENT-SIGNATURE` as standard base64 of the following JSON (Python example):

```python
payment = {
    "x402Version": 2,
    "resource": required["resource"],
    "accepted": entry,
    "payload": {"paymentToken": result["paymentOutput"]["awsBillingX402"]["paymentToken"]},
}
headers = {"PAYMENT-SIGNATURE": base64.b64encode(json.dumps(payment).encode()).decode()}
```

If you supplied `options.dpopJwk`, include a fresh `DPoP` proof for the token, POST method and exact public URL on each attempt. Success returns a `job_id` and a `PAYMENT-RESPONSE` receipt. Poll and download normally. If the queue returns `503` with `Retry-After`, retry the same token with a fresh proof, without buying again. Reused, expired or mismatched payments return `402`. A failed job does not automatically refund a Marketplace charge.

For offline testing, run `python -m pytest tests/unit/test_aws_billing.py` from `backend/`. Set `TEST_REDIS_URL` to an isolated Redis instance to include the cross-replica redemption test. Tests generate temporary keys and do not contact AWS.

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

## x402 USDC (HTTP 402 Payment Required)

When `PAYMENTS_ENABLED=true` and `X402_ENABLED=true`, **x402 middleware** protects `POST /api/vectorize` starting at **$0.01** up to **$0.03** by default (exact USDC scheme on the configured EVM network).

### Agent steps

1. `POST /api/vectorize` **without** payment -> **402** with `PAYMENT-REQUIRED` header. Decode the Base64 JSON and select the EVM entry in `accepts` (scheme, amount in atomic USDC units, `payTo`, network, asset).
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

The [OpenAPI document](https://api.svg.bot/openapi.json) lists the configured Tempo currencies under `paths["/api/vectorize"].post["x-payment-info"].offers`. An `amount` of `null` means the price varies by request, not that the conversion is free. Fixed amounts are in token base units. The runtime `402` challenge determines the exact payment. See [MPP directory submission](MPP_LISTING.md) for registration and validation.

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
