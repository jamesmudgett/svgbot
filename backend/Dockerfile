# CPU-only backend image used by DigitalOcean App Platform (default deploy).
# Runs the pure math / CV scoring and VTracer vectorization stack with x402
# payments ready out of the box (no PyTorch or CUDA bloat).
#
# For GPU deploys with StarVector (Droplet, GPU k8s) use docker/Dockerfile.cuda.

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Runtime libs: cairosvg / svglib / reportlab need cairo + pango + pixbuf.
# Build deps: pycairo (pulled in by svglib -> rlpycairo) builds via meson.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libcairo2 libpango-1.0-0 libgdk-pixbuf2.0-0 \
        libgl1 libglib2.0-0 \
        build-essential libcairo2-dev pkg-config python3-dev \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . .

ENV PYTHONPATH=/app \
    STARVECTOR_ENABLED=false \
    SCORING_BACKEND=cv

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
