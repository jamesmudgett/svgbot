<p align="center">
  <img src="frontend/public/assets/SvgBot.png" alt="SvgBot" />
</p>

# svg.bot

**[https://svg.bot](https://svg.bot)**

**Accurate image to fontless SVG conversion using pure computer vision and geometry.** Instead of picking one naive tracer or paying for heavy GPU neural models, SvgBot discovers true flat palettes in CIE Lab space, removes anti-aliasing color fringes, runs multiple VTracer strategies, ranks candidates with perceptual fidelity plus vector parsimony, and applies gated residual refinement and smoothing on CPU inside a dedicated multi-thread + multi-process worker pool. Optional **x402** and **MPP** payments (with shared complexity-based dynamic pricing) let autonomous agents pay per conversion.

## Why search-and-refine on CPU?

Most single-pass tracers (including browser libraries like [ImageTracer.js](https://github.com/jankovicsandras/imagetracerjs)) quantize naively and trace every anti-aliased boundary pixel into stairstepped micro-paths. On the other extreme, neural image-to-SVG models require $300+/mo CUDA GPUs while still distorting typography and sharp logo geometry.

SvgBot uses deterministic math and CV:

| Single-pass tracer | SvgBot |
|--------------------|--------|
| Naive RGB color quantization (invents AA halos) | Interior-pixel **CIELAB palette discovery** + **AA de-fringing** |
| Discards or corrupts PNG alpha | Full **RGBA transparency preservation** end-to-end |
| One fixed preset for every image | Classifies `logo` / `illustration` / `photo` (routing smooth gradients to `illustration`) |
| Rewards jagged pixel-hugging edges | Ranks candidates by **multi-scale CIELAB + Scharr/SSIM + vector parsimony (MDL)** |
| Output is final | Bounded **residual diff-and-patch** + **geometry smoothing**, gated so quality cannot regress |
| Blocks the API event loop under load | Dedicated **multi-thread + multi-process worker pool** with bounded queue backpressure |

---

## How it works

### Phase 1: Preprocess, palette discovery, and classification

The input image is loaded in RGBA (preserving transparency), checked against per-kind dimension limits (`4096 px` logos, `3072 px` illustrations, `1536 px` photos), and analyzed with **`discover_palette`**:

- Samples only opaque, low-gradient interior pixels in perceptual CIE Lab space.
- Merges near-identical shades to recover the exact flat brand palette (`K=1..12`), rescuing distinct small accents while skipping linear RGB anti-aliasing blends.
- Routes crisp flat-palette marks to `logo` and smooth continuous gradients (such as modern app icons) to `illustration` so gradients are not color-banded.
- Detects 1-2 color monochrome marks (including transparent 1-color icons) via `is_monochrome_logo`.

### Phase 2: Multi-strategy CV candidate generation

The default engine is **`auto`**. For opaque logos with 2-6 distinct interior colors and strong evidence of flat fills, Auto first tries one balanced spline trace at the final smoothing resolution. It accepts that trace only if it retains the palette, passes color, edge and complexity checks, and has no large interior errors at full resolution. This avoids redundant tracing and refinement on both Standard and High. If any check fails, Auto runs the full search below. Explicit engine choices keep their usual behavior.

| Engine | Best for | What it does |
|--------|----------|--------------|
| **Auto** | Best overall accuracy | Tries a single trace for flat logos when eligible. Otherwise ranks applicable passes by visual fidelity and vector complexity. Default. |
| **VTracer** | Photos, gradients, many colors | Direct color-region tracing with logo- or photo-specific parameter grids (`LOGO_GRID` / `DEFAULT_GRID`). |
| **VTracer smooth** | Multi-color logos, icons, brand marks | Bicubic sub-pixel upsampling, exact discovered `K`-color Lab snap, neighborhood-constrained AA de-fringing (eliminates 3rd-color edge halos while preserving narrow strokes and tiny highlights), and spline simplification (`LOGO_SMOOTH_GRID`). Skipped for photos. |
| **VTracer mono** | 1-2 color brand marks and wordmarks | Exact 1-2 color sub-pixel trace (`LOGO_MONO_GRID`) that collapses anti-aliasing drift into clean minimal Bezier paths. Runs automatically on monochrome logos. |

Each candidate is rasterized back to pixels (RGBA when the input has transparency) and scored with pure NumPy + OpenCV math (no PyTorch or GPU weights):

- **Color fidelity (`dino_score` field):** Multi-scale CIELAB Delta-E across a 1x / 2x / 4x pyramid plus a 3x3 local max-error term that catches missing small features (such as letter counters or dots).
- **Edge fidelity (`lpips` field):** Scharr gradient orientation/magnitude alignment blended with local SSIM.
- **Vector parsimony penalty:** Logarithmic complexity penalty on excessive paths and stairstep line commands so clean minimal Bezier curves beat noisy over-detailed traces.

### Phase 3: Iterative residual refinement

When the base SVG still has missed interior details, a bounded refinement loop (`8` passes for `standard`, up to `20` for `high`) diffs the rasterized SVG against the original, filters speckle and edge halos, traces only the missed regions, and merges them only when both visual fidelity and parsimony-adjusted score improve. Clean logos that already exceed high-fidelity thresholds skip unnecessary overlays.

### Phase 4: Geometric smoothing

For logos and illustrations, a hybrid smoothing pass ensures smooth, minimal cubic Bezier paths:

- **Supersample-retrace:** Uses discovered palette + bicubic sub-pixel AA de-fringing while preserving all `K` brand colors and transparency.
- **Schneider Bezier refit:** Fallback that applies Chaikin smoothing, RDP simplification, turn-angle corner preservation, and least-squares cubic Bezier fitting (automatically skipped on complex high-path SVGs above 300 paths to keep latency low).

Skipped for `kind=photo`, guarded by a tight max-regression threshold (`PATH_SMOOTHING_MAX_DELTA_LOGO=0.015`), and configurable via `PATH_SMOOTHING_ENABLED`.

### Phase 5: Fontless sanitize

With `fontless=true` (default), `<text>` elements and font references are stripped so the output is pure portable vector geometry.

---

## Worker pool architecture

Heavy vectorization never runs on the main FastAPI asyncio thread. `VectorizeWorkerPool` (`backend/app/services/worker_pool.py`) isolates HTTP request handling from CPU work using a two-stage pipeline:

1. **Bounded job queue (`WORKER_MAX_QUEUE_SIZE=64`):** Decouples `POST /api/vectorize` from execution. When all workers and queue slots are saturated, new requests fail fast with HTTP `503 Service Unavailable` and `Retry-After: 5` (and x402 does not settle payment).
2. **Dedicated worker threads (`svgbot-worker-0..N-1`):** Pull queued jobs off the main event loop and handle Stage 1 I/O (`image_url` downloads and image dimension validation). Default concurrency (`WORKER_MAX_WORKERS=0`) auto-sizes to `min(4, max(1, cpu_count - 1))`, keeping at least one CPU core free for HTTP endpoints (`/health`, `/api/estimate`, `/api/jobs/{id}`).
3. **Child process isolation (`ProcessPoolExecutor`):** In the default `WORKER_EXECUTION_MODE=process` (`spawn`), Stage 2 CPU-intensive vectorization runs inside child OS processes with single-threaded OpenCV/BLAS (`cv2.setNumThreads(1)`, `OMP_NUM_THREADS=1`). This prevents GIL contention and CPU oversubscription while streaming live phase updates back via a multiprocessing queue (`svgbot-progress-relay`). Crashed worker processes are automatically recreated. Set `WORKER_EXECUTION_MODE=thread` to run Stage 2 directly on the worker threads in constrained environments.

Live worker telemetry (`running`, `execution_mode`, `max_workers`, `worker_threads`, `active_jobs`, `queued_jobs`, `max_queue_size`, `completed_jobs`, `failed_jobs`) is exposed on `GET /health` under `"workers"`.

```env
# Worker pool settings in backend/.env
WORKER_MAX_WORKERS=0              # 0 = auto: min(4, max(1, cpu_count - 1))
WORKER_MAX_QUEUE_SIZE=64          # bounded queue depth (503 + Retry-After when full)
WORKER_EXECUTION_MODE=process     # process (default, GIL-free) or thread
WORKER_PROCESS_START_METHOD=spawn # spawn (default), forkserver, or fork
```

---

## Quick start

```bash
bash run.sh           # dev: backend (--reload) + frontend
bash run.sh --api     # backend only, no --reload
bash run.sh --help    # options
```

Requires **Python 3.11+** and **Node.js 18+**. No GPU required.

Open **http://127.0.0.1:5173** in your browser.

Override ports with environment variables:

```bash
BACKEND_PORT=8080 FRONTEND_PORT=3000 bash run.sh
```

### Windows

| Shell | Command |
|-------|---------|
| **PowerShell** (recommended) | `.\run.ps1` |
| **CMD** | `run.cmd` |
| **Git Bash / WSL** | `bash run.sh` |

Native Cairo is not required on Windows; SvgBot falls back to `svglib` + `PyMuPDF` automatically.

---

## Manual setup and tests

### Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\activate           # Windows
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --reload-dir app --reload-exclude '*.pyc' --host 0.0.0.0 --port 8000
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

### Tests

```bash
cd backend
PYTHONPATH=. pytest -q
```

---

## Deploy

SvgBot runs entirely on lightweight CPU containers (~100-200 MB RAM, instant startup, zero GPU cost).

| Path | Apps | Public hostnames | Approx. cost |
|------|------|------------------|--------------|
| **A. Single App on App Platform** (`.do/app.yaml`) | 1 App, 2 components | `svg.bot` (API at `svg.bot/api`) | ~$12/mo (`basic-xs`; static site is free) |
| **B. Split Apps on App Platform** (`.do/app.api.yaml` + `.do/app.web.yaml`) | 2 Apps | `svg.bot` + `api.svg.bot` | ~$12/mo (`basic-xs`; static site is free) |

Deploy with [`doctl`](https://docs.digitalocean.com/reference/doctl/how-to/install/):

```bash
# Single App
doctl apps create --spec .do/app.yaml

# Or Split Apps
doctl apps create --spec .do/app.api.yaml
doctl apps create --spec .do/app.web.yaml
```

### Local Docker Compose

```bash
docker compose up --build
# Frontend: http://localhost:5173, API: http://localhost:8000
```

---

## Agent API (AWS Billing, USDC and MPP) and dynamic complexity pricing

`POST /api/vectorize` accepts **AWS Billing** through AWS Marketplace Agentic Commerce, **USDC** on EVM, and **MPP** on Tempo. Enable any combination. Unpaid `402` responses advertise the x402 options (`aws:base` and/or EVM) in `PAYMENT-REQUIRED` and MPP in `WWW-Authenticate: Payment ...`.

Agents with an AgentCore AWS Billing connector can pay in USD on their AWS bill without a wallet. SvgBot can stay on DigitalOcean. This option is off by default and requires a Marketplace product, an EC quote-signing key and a shared Redis or Valkey store. See [AWS Billing setup and buyer flow](docs/AGENT_API.md#aws-billing) before enabling payments.

### Complexity pricing tiers

Pricing starts at **`$0.01` USD** (`PRICE_PER_CONVERSION_USD`) and scales with file complexity up to `X402_MAX_PRICE_USD` (default `$0.03`) for both x402 and MPP. Before requesting payment, SvgBot scores image kind, resolution, palette and gradients, edge density, file size and requested quality. High quality increases the refinement budget and adds 0.14 to the score. Ultra is a billing tier, not a quality setting.

| Tier | Score | Multiplier | Price (at `$0.01` base, `$0.03` cap) | Typical inputs |
|------|-------------|------------|--------------------------------------|----------------|
| `simple` | `< 0.25` | `1.0x` | `$0.01` | Clean 1-4 color flat logos at standard quality |
| `standard` | `0.25 to < 0.50` | `1.5x` | `$0.015` | Detailed multi-color logos |
| `complex` | `0.50 to < 0.75` | `2.0x` | `$0.02` | Smooth gradient illustrations, high-res artwork |
| `ultra` | `>= 0.75` | `3.0x` | `$0.03` | Dense high-resolution photos or ultra-detailed art |

If your deployment pins the previous `$0.02` cap, set `X402_MAX_PRICE_USD=0.03` or remove the override to enable the Ultra premium. Check `/health` for the effective `x402.pricing_tiers`. URL-only requests use a fallback quote without fetching the image, so they do not reach Ultra.

- **Free pre-quote:** Call `POST /api/estimate` with the same `file` and `quality` fields to preview the exact tier, score breakdown, and USD price before signing a payment.
- **Transparent headers:** Both `402` challenges and `200` paid responses include `X-SvgBot-Complexity-Tier`, `X-SvgBot-Complexity-Score`, and `X-SvgBot-Price-USD` (exposed via CORS alongside `PAYMENT-REQUIRED`, `PAYMENT-RESPONSE`, `WWW-Authenticate`, and `Payment-Receipt`).
- **Anti-underpayment protection:** Complexity is re-evaluated on every paid retry. AWS quotes also bind the image and options. AWS captures payment when issuing a token, before SvgBot accepts the retry.
- **Optional free web UI tier:** Set `PAYMENTS_FREE_WEB_UI=true` (with `WEB_UI_ALLOWED_ORIGINS` and `WEB_UI_FREE_RATE_LIMIT_PER_HOUR`, default `3`) to keep the browser UI free up to an hourly per-IP cap while agents pay on the API.
- **Coinbase CDP auth:** The backend includes `cdp-sdk`. Set `X402_CDP_API_KEY_ID` and `X402_CDP_API_KEY_SECRET` to use `https://api.cdp.coinbase.com/platform/v2/x402` in place of the default facilitator. Choose the network separately with `X402_NETWORK` (`eip155:8453` for Base mainnet).

Enable x402 and/or MPP in `backend/.env`:

```env
PAYMENTS_ENABLED=true
PRICE_PER_CONVERSION_USD=0.01

# x402 (EVM USDC exact scheme)
X402_ENABLED=true
X402_EVM_ADDRESS=0x...
X402_NETWORK=eip155:84532                      # eip155:8453 for Base mainnet
X402_FACILITATOR_URL=https://x402.org/facilitator
X402_FACILITATOR_API_KEY=                      # optional Bearer token
X402_CDP_API_KEY_ID=                           # optional Coinbase CDP mainnet JWT auth
X402_CDP_API_KEY_SECRET=
X402_DYNAMIC_PRICING=true                      # false for flat base price
X402_MAX_PRICE_USD=0.03

# MPP (Tempo charge intent; runs alongside x402 or standalone)
MPP_SECRET_KEY=                                # e.g. openssl rand -hex 32
MPP_TEMPO_RECIPIENT=0x...
MPP_TEMPO_CURRENCY=0x20c0000000000000000000000000000000000000
MPP_TEMPO_CHAIN_ID=4217                        # 4217 mainnet, 42431 Moderato testnet

# Optional: rate-limited free browser UI tier when PAYMENTS_ENABLED=true
PAYMENTS_FREE_WEB_UI=false
WEB_UI_ALLOWED_ORIGINS=https://svg.bot
WEB_UI_FREE_RATE_LIMIT_PER_HOUR=3
```

---

## API

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/estimate` | Free complexity estimator (multipart: `file` or `image_url`, `quality`). Returns tier, score, factor breakdown, and exact USD price. |
| POST | `/api/vectorize` | Start conversion (multipart: `file` or `image_url`, plus `quality`, `engine`, `fontless`). `engine` is one of `auto`, `vtracer`, `vtracer_smooth`, `vtracer_mono`. Returns `503` with `Retry-After` if the worker queue is full. |
| GET | `/api/jobs/{id}` | Job status + result metrics (`dino_score`, `lpips`, `engine`, `path_count`, `refine_passes`, `candidate_scores`, `decision`, `smoothing_method`). |
| GET | `/api/jobs/{id}/svg` | Download SVG (`image/svg+xml`) |
| GET | `/.well-known/agent-api` | Agent API instructions and dynamic pricing schedule (JSON) |
| GET | `/.well-known/mpp-discovery` | Payment discovery document |
| GET | `/.well-known/jwks.json` | Seller public key for AWS Marketplace, when configured |
| GET | `/health` | Health, payment configuration, pricing tiers, and worker pool telemetry |

---

## License

GPL-3.0: see [LICENSE](LICENSE).
