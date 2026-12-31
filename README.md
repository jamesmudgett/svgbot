<p align="center">
  <img src="frontend/public/assets/SvgBot.png" alt="SvgBot" />
</p>

# svg.bot

**[https://svg.bot](https://svg.bot)**

**Accurate image to fontless SVG conversion using pure computer vision and geometry.** Instead of picking one naive tracer or paying for heavy GPU neural models, SvgBot discovers true flat palettes in CIE Lab space, removes anti-aliasing color fringes, runs multiple VTracer strategies, ranks candidates with perceptual fidelity plus vector parsimony, and applies gated residual refinement and smoothing on CPU. Optional **x402** and **MPP** payments let autonomous agents pay per conversion.

## Why search-and-refine on CPU?

Most single-pass tracers (including browser libraries like [ImageTracer.js](https://github.com/jankovicsandras/imagetracerjs)) quantize naively and trace every anti-aliased boundary pixel into stairstepped micro-paths. On the other extreme, neural image-to-SVG models require $300+/mo CUDA GPUs while still distorting typography and sharp logo geometry.

SvgBot uses deterministic math and CV:

| Single-pass tracer | SvgBot |
|--------------------|--------|
| Naive RGB color quantization (invents AA halos) | Interior-pixel **CIELAB palette discovery** + **AA de-fringing** |
| Discards or corrupts PNG alpha | Full **RGBA transparency preservation** end-to-end |
| One fixed preset for every image | Classifies `logo` / `illustration` / `photo` and routes tracing strategies accordingly |
| Rewards jagged pixel-hugging edges | Ranks candidates by **multi-scale CIELAB + Scharr/SSIM + vector parsimony (MDL)** |
| Output is final | Bounded **residual diff-and-patch** + **geometry smoothing**, gated so quality cannot regress |

---

## How it works

### Phase 1: Preprocess, palette discovery, and classification

The input image is loaded in RGBA (preserving transparency), checked against per-kind dimension limits (`4096 px` logos, `3072 px` illustrations, `1536 px` photos), and analyzed with **`discover_palette`**:

- Samples only opaque, low-gradient interior pixels in perceptual CIE Lab space.
- Merges near-identical shades to recover the exact flat brand palette (`K=1..12`), ignoring anti-aliased transition pixels so crisp multi-color logos are not misclassified as photos.
- Detects 1-2 color monochrome marks (including transparent 1-color icons) via `is_monochrome_logo`.

### Phase 2: Multi-strategy CV candidate generation

The default engine is **`auto`**: SvgBot runs every applicable tracing pass, scores each candidate against the original image, and picks the cleanest high-fidelity winner.

| Engine | Best for | What it does |
|--------|----------|--------------|
| **Auto** | Best overall accuracy | Runs every applicable pass below and ranks them with a kind-aware perceptual + parsimony objective. Default. |
| **VTracer** | Photos, gradients, many colors | Direct color-region tracing with logo- or photo-specific parameter grids (`LOGO_GRID` / `DEFAULT_GRID`). |
| **VTracer smooth** | Multi-color logos, icons, brand marks | Bicubic sub-pixel upsampling, exact discovered `K`-color Lab snap, neighborhood-constrained AA de-fringing (eliminates 3rd-color edge halos), and spline simplification (`LOGO_SMOOTH_GRID`). Skipped for photos. |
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
- **Schneider Bezier refit:** Fallback that applies Chaikin smoothing, RDP simplification, turn-angle corner preservation, and least-squares cubic Bezier fitting.

Skipped for `kind=photo` and configurable via `PATH_SMOOTHING_ENABLED`.

### Phase 5: Fontless sanitize

With `fontless=true` (default), `<text>` elements and font references are stripped so the output is pure portable vector geometry.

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

## Agent API (x402 / MPP)

**$0.50 per conversion** when payments are enabled. Full instructions: [docs/AGENT_API.md](docs/AGENT_API.md).

| Discovery | Description |
|-----------|-------------|
| `GET /.well-known/agent-api` | Machine-readable workflow, pricing, x402/MPP steps |
| `GET /.well-known/mpp-discovery` | Payment discovery document |
| `GET /health` | Health and active payment protocol status |

Enable x402 in `backend/.env`:

```env
PAYMENTS_ENABLED=true
PRICE_PER_CONVERSION_USD=0.50
X402_ENABLED=true
X402_EVM_ADDRESS=0x...
X402_NETWORK=eip155:84532
X402_FACILITATOR_URL=https://x402.org/facilitator
```

`x402[fastapi,evm]` is included in `backend/requirements.txt` (and `backend/Dockerfile`). For MPP as well, install `backend/requirements-payments.txt`.

---

## API

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/vectorize` | Start conversion (multipart: `file` or `image_url`, plus `quality`, `engine`, `fontless`). `engine` is one of `auto`, `vtracer`, `vtracer_smooth`, `vtracer_mono`. |
| GET | `/api/jobs/{id}` | Job status + result metrics (`dino_score`, `lpips`, `engine`, `path_count`, `refine_passes`, `candidate_scores`, `decision`, `smoothing_method`). |
| GET | `/api/jobs/{id}/svg` | Download SVG (`image/svg+xml`) |
| GET | `/.well-known/agent-api` | Agent API instructions (JSON) |
| GET | `/.well-known/mpp-discovery` | Payment discovery ($0.50/conversion) |
| GET | `/health` | Health and payment readiness |

---

## License

GPL-3.0: see [LICENSE](LICENSE).
