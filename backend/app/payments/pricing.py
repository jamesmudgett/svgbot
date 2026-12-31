"""Deterministic image-complexity pricing for x402 payments.

Computes a fast (~3-6 ms on a 256 px thumbnail) complexity score from image
kind, resolution, palette/gradient richness, edge density, file size, and
requested quality tier, then maps the score to a predictable price multiplier
clamped between ``PRICE_PER_CONVERSION_USD`` and ``X402_MAX_PRICE_USD``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from typing import Any, Literal

from PIL import Image

from app.config import DEFAULT_MAX_PRICE_USD, QualityTier, Settings, get_settings
from app.services import preprocess

logger = logging.getLogger(__name__)

ComplexityTier = Literal["simple", "standard", "complex", "ultra"]
QuoteSource = Literal["image", "url_fallback", "default", "static"]

TIER_THRESHOLDS: tuple[tuple[float, ComplexityTier, Decimal], ...] = (
    (0.25, "simple", Decimal("1.0")),
    (0.50, "standard", Decimal("1.5")),
    (0.75, "complex", Decimal("2.0")),
    (1.01, "ultra", Decimal("3.0")),
)

_MILLIS = Decimal("0.001")
_THUMB_MAX_DIM = 256


@dataclass(frozen=True)
class ComplexityQuote:
    tier: ComplexityTier
    score: float
    multiplier: float
    base_price_usd: str
    price_usd: str
    x402_price: str
    kind: str = "unknown"
    width: int = 0
    height: int = 0
    palette_size: int = 0
    edge_density: float = 0.0
    file_bytes: int = 0
    quality: str = "standard"
    dynamic_pricing: bool = True
    source: QuoteSource = "default"
    factors: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_usd(val: Decimal) -> str:
    """Format a USD Decimal with 2 decimals for whole cents, or 3 decimals for sub-cent prices."""
    q = val.quantize(_MILLIS, rounding=ROUND_HALF_UP)
    s = f"{q:.3f}"
    return s[:-1] if s.endswith("0") else s


def parse_usd(raw: str | float | Decimal | None, *, default: str = "0.01") -> Decimal:
    """Parse a USD string such as ``'$0.01'`` or ``'0.015'`` into a quantized Decimal."""
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, (int, float)):
        val = Decimal(str(raw))
    else:
        cleaned = str(raw or "").strip().lstrip("$").strip()
        if not cleaned:
            cleaned = default
        try:
            val = Decimal(cleaned)
        except InvalidOperation:
            val = Decimal(default)
    if val < Decimal("0"):
        val = Decimal(default)
    return val.quantize(_MILLIS, rounding=ROUND_HALF_UP)


def _tier_for_score(score: float) -> tuple[ComplexityTier, Decimal]:
    clamped = max(0.0, min(1.0, score))
    for cutoff, tier, mult in TIER_THRESHOLDS:
        if clamped < cutoff:
            return tier, mult
    return "ultra", Decimal("3.0")


def _compute_price(
    base_price: Decimal,
    max_price: Decimal,
    multiplier: Decimal,
) -> Decimal:
    ceiling = max(base_price, max_price)
    raw = (base_price * multiplier).quantize(_MILLIS, rounding=ROUND_HALF_UP)
    return min(ceiling, max(base_price, raw))


def estimate_complexity(
    image_data: bytes | None,
    *,
    quality: QualityTier | str = "standard",
    has_image_url: bool = False,
    settings: Settings | None = None,
) -> ComplexityQuote:
    """Estimate file vectorization complexity and return a deterministic x402 price quote.

    Never raises on malformed or empty bytes; falls back cleanly to base pricing
    so downstream route validation can return the proper 400/413 status code.
    """
    cfg = settings or get_settings()
    base = parse_usd(cfg.price_per_conversion_usd, default="0.01")
    cap = parse_usd(cfg.x402_max_price_usd, default=DEFAULT_MAX_PRICE_USD)
    base_str = format_usd(base)
    norm_quality = "high" if str(quality).strip().lower() == "high" else "standard"

    if not cfg.x402_dynamic_pricing:
        return ComplexityQuote(
            tier="simple",
            score=0.0,
            multiplier=1.0,
            base_price_usd=base_str,
            price_usd=base_str,
            x402_price=f"${base_str}",
            file_bytes=len(image_data) if image_data else 0,
            quality=norm_quality,
            dynamic_pricing=False,
            source="static",
            factors={},
        )

    quality_bonus = 0.14 if norm_quality == "high" else 0.0

    if not image_data:
        # URL-only or missing-file request: do not perform network I/O in middleware.
        score = round(min(1.0, 0.15 + quality_bonus) if has_image_url else quality_bonus, 3)
        tier, mult = _tier_for_score(score)
        price = _compute_price(base, cap, mult)
        price_str = format_usd(price)
        return ComplexityQuote(
            tier=tier,
            score=score,
            multiplier=float(mult),
            base_price_usd=base_str,
            price_usd=price_str,
            x402_price=f"${price_str}",
            quality=norm_quality,
            dynamic_pricing=True,
            source="url_fallback" if has_image_url else "default",
            factors={"quality": round(quality_bonus, 3)},
        )

    file_bytes = len(image_data)
    try:
        with Image.open(BytesIO(image_data)) as raw_im:
            orig_w, orig_h = raw_im.size
            if raw_im.mode == "RGBA":
                work = raw_im.copy()
            elif raw_im.mode in ("LA", "PA") or (
                raw_im.mode == "P" and "transparency" in raw_im.info
            ):
                work = raw_im.convert("RGBA")
            else:
                work = raw_im.convert("RGB")
    except Exception as exc:
        logger.debug("Complexity estimate failed to decode image (%s); using base price", exc)
        return ComplexityQuote(
            tier="simple",
            score=0.0,
            multiplier=1.0,
            base_price_usd=base_str,
            price_usd=base_str,
            x402_price=f"${base_str}",
            file_bytes=file_bytes,
            quality=norm_quality,
            dynamic_pricing=True,
            source="default",
            factors={},
        )

    # Thumbnail once to cap middleware CPU cost at a few milliseconds.
    thumb = work
    if max(orig_w, orig_h) > _THUMB_MAX_DIM:
        scale = _THUMB_MAX_DIM / float(max(orig_w, orig_h))
        thumb = work.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.LANCZOS,
        )

    stats = preprocess.image_stats(thumb)
    kind = preprocess.classify_image(stats)
    pal = preprocess.discover_palette(thumb, max_colors=16)

    # 1. Image kind (logos are cheapest, photos require heavy vectorization)
    kind_score = {"logo": 0.0, "illustration": 0.28, "photo": 0.48}.get(kind, 0.20)

    # 2. Resolution / pixel budget (0.0 at <=0.15 MP up to 0.20 at >=4.0 MP)
    megapixels = (orig_w * orig_h) / 1_000_000.0
    resolution_score = min(0.20, max(0.0, (megapixels - 0.15) / 3.85) * 0.20)

    # 3. Color & gradient complexity
    pal_factor = min(1.0, max(0.0, (pal.size - 3) / 11.0))
    grad_factor = min(1.0, max(0.0, (0.95 - pal.tight_coverage) / 0.55))
    color_score = 0.22 * max(pal_factor, grad_factor)

    # 4. Structural edge detail
    edge_density = float(stats["edge_density"])
    edge_score = min(0.18, max(0.0, (edge_density - 0.04) / 0.18) * 0.18)

    # 5. Encoded file size (0.0 at <=256 KB up to 0.08 at >=5 MB)
    file_mb = file_bytes / (1024.0 * 1024.0)
    file_size_score = min(0.08, max(0.0, (file_mb - 0.25) / 4.75) * 0.08)

    total = max(
        0.0,
        min(
            1.0,
            kind_score
            + resolution_score
            + color_score
            + edge_score
            + file_size_score
            + quality_bonus,
        ),
    )
    score = round(total, 3)
    tier, mult = _tier_for_score(score)
    price = _compute_price(base, cap, mult)
    price_str = format_usd(price)

    return ComplexityQuote(
        tier=tier,
        score=score,
        multiplier=float(mult),
        base_price_usd=base_str,
        price_usd=price_str,
        x402_price=f"${price_str}",
        kind=kind,
        width=orig_w,
        height=orig_h,
        palette_size=pal.size,
        edge_density=round(edge_density, 4),
        file_bytes=file_bytes,
        quality=norm_quality,
        dynamic_pricing=True,
        source="image",
        factors={
            "kind": round(kind_score, 3),
            "resolution": round(resolution_score, 3),
            "color": round(color_score, 3),
            "edges": round(edge_score, 3),
            "file_size": round(file_size_score, 3),
            "quality": round(quality_bonus, 3),
        },
    )


def pricing_tiers_summary(settings: Settings | None = None) -> list[dict[str, Any]]:
    """Return the advertised complexity pricing schedule for discovery/docs."""
    cfg = settings or get_settings()
    base = parse_usd(cfg.price_per_conversion_usd, default="0.01")
    cap = parse_usd(cfg.x402_max_price_usd, default=DEFAULT_MAX_PRICE_USD)
    rows: list[dict[str, Any]] = []
    low = 0.0
    for cutoff, tier, mult in TIER_THRESHOLDS:
        price = _compute_price(base, cap, mult) if cfg.x402_dynamic_pricing else base
        rows.append(
            {
                "tier": tier,
                "score_min": round(low, 2),
                "score_max": round(min(1.0, cutoff), 2),
                "multiplier": float(mult) if cfg.x402_dynamic_pricing else 1.0,
                "price_usd": format_usd(price),
            }
        )
        low = cutoff
    return rows
