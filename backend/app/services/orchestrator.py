from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image

from app.config import EngineChoice, QualityTier, get_settings
from app.services import (
    cv_score,
    preprocess,
    refine,
    smooth_paths,
    vtracer_engine,
)
from app.services.dino_score import score_svg
from app.services.fontless import enforce_fontless
from app.services.preprocess import (
    classify_image,
    dimension_cap_for_kind,
    image_stats,
    load_image_bytes,
    validate_image_limits,
)
from app.services.svg_raster import count_paths

logger = logging.getLogger(__name__)


_REFINE_MAX_PASSES_BY_QUALITY: dict[str, int] = {
    "standard": 8,
}


def _refine_passes_for_quality(quality: str, settings_cap: int) -> int:
    if quality == "high":
        return settings_cap
    return min(_REFINE_MAX_PASSES_BY_QUALITY.get(quality, 8), settings_cap)


_PHASE_LABELS: dict[str, str] = {
    "queued": "Queued",
    "fetching": "Downloading image",
    "preprocessing": "Analyzing image",
    "vtracer": "Tracing with VTracer",
    "vtracer_smooth": "Smoothing curves",
    "vtracer_mono": "Tracing 2-color logo",
    "refining": "Refining details",
    "smoothing": "Smoothing edges",
    "sanitizing": "Cleaning up SVG",
    "done": "Done",
    "failed": "Failed",
}


ProgressCallback = Callable[..., None]


@dataclass
class _Candidate:
    svg: str
    dino: float
    lpips: float
    engine: str
    tried: int


@dataclass
class VectorizeOutput:
    svg: str
    width: int
    height: int
    dino_score: float
    lpips: float
    engine: str
    candidates_tried: int
    path_count: int
    ms: int
    base_dino_score: float | None = None
    refine_passes: int = 0
    refine_coverage: float = 0.0
    candidate_scores: list[dict] = field(default_factory=list)
    decision: str = ""
    smoothing_applied: bool = False
    smoothing_method: str = "none"
    smoothing_delta: float = 0.0


def _pick_best_candidate(candidates: list[_Candidate], kind: str) -> _Candidate:
    """Return the ensemble winner using a kind-aware ranking metric.

    Logos rank by ``(color_fidelity + edge_fidelity) / 2 - complexity_penalty``
    so clean, smooth Bezier geometry beats over-detailed jagged paths.
    Non-logos rank by global color fidelity so photographic gradients are
    preserved without over-weighting hard edges.
    """
    if not candidates:
        raise ValueError("_pick_best_candidate requires at least one candidate")

    def score(c: _Candidate) -> float:
        if kind == "logo":
            return (c.dino + c.lpips) / 2.0 - cv_score.complexity_penalty(
                c.svg, kind="logo"
            )
        return c.dino

    ranked = sorted(candidates, key=score, reverse=True)
    winner = ranked[0]
    dino_ranked = sorted(candidates, key=lambda c: c.dino, reverse=True)
    if kind == "logo" and len(candidates) >= 2 and winner is not dino_ranked[0]:
        top_dino = dino_ranked[0]
        logger.info(
            "logo ranking: chose %s (dino=%.4f lpips=%.4f rank=%.4f) over %s "
            "(dino=%.4f lpips=%.4f rank=%.4f)",
            winner.engine,
            winner.dino,
            winner.lpips,
            score(winner),
            top_dino.engine,
            top_dino.dino,
            top_dino.lpips,
            score(top_dino),
        )
    return winner


def _logo_subpixel_scale(width: int, height: int, max_dim: int = 2048) -> int:
    """Choose a bicubic sub-pixel upsampling scale for flat logos.

    Small/medium anti-aliased logos (e.g. 225-512 px) gain major curve and
    corner precision when upsampled before palette snapping; already-large
    logos (1024+ px) trace cleanly at 1x-2x without wasting CPU.
    """
    longest = max(width, height, 1)
    if longest <= 384:
        desired = 4
    elif longest <= 768:
        desired = 3
    elif longest <= 1280:
        desired = 2
    else:
        desired = 1
    return max(1, min(desired, max(1, max_dim // longest)))


def _run_vtracer(
    img: Image.Image, width: int, height: int, kind: str
) -> _Candidate | None:
    grid = vtracer_engine.LOGO_GRID if kind == "logo" else vtracer_engine.DEFAULT_GRID
    try:
        svg, dino = vtracer_engine.auto_tune(
            img, width, height, grid=grid, kind=kind
        )
    except Exception as exc:
        logger.warning("VTracer auto-tune failed: %s", exc)
        return None
    _, lpips = score_svg(img, svg, width, height)
    return _Candidate(svg=svg, dino=dino, lpips=lpips, engine="vtracer", tried=len(grid))


def _run_vtracer_mono(
    img: Image.Image, width: int, height: int, kind: str
) -> _Candidate | None:
    """Sub-pixel 2-color (or 1-color + alpha) tracing pass for monochrome logos.

    Uses interior-pixel CIELAB palette discovery + bicubic sub-pixel upsampling
    so every glyph collapses to exact brand colors with crisp curves and zero
    anti-aliasing color drift.
    """
    if kind != "logo":
        return None
    settings = get_settings()
    try:
        pal = preprocess.discover_palette(img, max_colors=2)
        target_k = 1 if pal.has_transparency else 2
        pal_rgb = pal.colors_rgb[:target_k] if pal.size > 0 else None
        scale = _logo_subpixel_scale(width, height, settings.max_image_dimension)
        cleaned, eff_scale, hex_pal = preprocess.clean_logo_for_tracing(
            img,
            palette_rgb=pal_rgb,
            scale=scale,
            defringe=False,
            max_dimension=settings.max_image_dimension,
        )
        svg, _ = vtracer_engine.auto_tune(
            cleaned,
            width,
            height,
            grid=vtracer_engine.LOGO_MONO_GRID,
            original_img=img,
            scale=eff_scale,
            kind="logo",
            palette=hex_pal if hex_pal else None,
        )
    except Exception as exc:
        logger.warning("VTracer monochrome pass failed: %s", exc)
        return None

    dino, lpips = score_svg(img, svg, width, height)
    return _Candidate(
        svg=svg,
        dino=dino,
        lpips=lpips,
        engine="vtracer_mono",
        tried=len(vtracer_engine.LOGO_MONO_GRID),
    )


def _run_vtracer_smooth(
    img: Image.Image, width: int, height: int, kind: str
) -> _Candidate | None:
    """Palette-discovered, AA-defringed, smooth-curve VTracer pass.

    For logos, discovers the exact K-color interior palette (preserving
    multi-color brand marks and transparent PNGs without inventing fake AA halo
    colors), bicubic-upsamples for sub-pixel boundary precision, removes
    3rd-color edge fringes, and sweeps clean spline simplification settings.
    """
    settings = get_settings()
    if not settings.vtracer_smooth_enabled or kind == "photo":
        return None
    try:
        if kind == "logo":
            pal = preprocess.discover_palette(img, max_colors=12)
            scale = _logo_subpixel_scale(width, height, settings.max_image_dimension)
            cleaned, eff_scale, hex_pal = preprocess.clean_logo_for_tracing(
                img,
                palette_rgb=pal.colors_rgb if pal.size > 0 else None,
                scale=scale,
                defringe=True,
                max_dimension=settings.max_image_dimension,
            )
            svg, _ = vtracer_engine.auto_tune(
                cleaned,
                width,
                height,
                grid=vtracer_engine.LOGO_SMOOTH_GRID,
                original_img=img,
                scale=eff_scale,
                kind="logo",
                palette=hex_pal if hex_pal else None,
            )
        else:
            cleaned = preprocess.clean_for_tracing(
                img,
                kind=kind,
                palette_size=settings.vtracer_smooth_palette_size,
                bilateral=settings.vtracer_smooth_bilateral,
            )
            svg, _ = vtracer_engine.auto_tune(
                cleaned,
                width,
                height,
                grid=vtracer_engine.LOGO_SMOOTH_GRID,
                original_img=img,
                kind=kind,
            )
    except Exception as exc:
        logger.warning("VTracer smooth pass failed: %s", exc)
        return None

    dino, lpips = score_svg(img, svg, width, height)
    return _Candidate(
        svg=svg,
        dino=dino,
        lpips=lpips,
        engine="vtracer_smooth",
        tried=len(vtracer_engine.LOGO_SMOOTH_GRID),
    )


def _try_flat_logo(img: Image.Image, is_mono: bool) -> _Candidate | None:
    """Try the balanced spline preset at final smoothing resolution first."""
    settings = get_settings()
    try:
        cleaned, scale, palette = preprocess.clean_logo_for_tracing(
            img,
            scale=min(4, settings.path_smoothing_supersample_scale),
            max_dimension=settings.max_image_dimension,
        )
        if not palette or is_mono != (len(palette) <= 2):
            return None
        grid = (
            vtracer_engine.LOGO_MONO_GRID if is_mono else vtracer_engine.LOGO_SMOOTH_GRID
        )
        svg = vtracer_engine.trace_candidate(
            cleaned, *img.size, grid[1], scale=scale, palette=palette
        )
        # A tiny accent can disappear without materially changing either score.
        if not all(f'fill="{color}"' in svg for color in palette):
            return None
        scores = cv_score.score_flat_logo(img, svg)
        if scores is None:
            return None
        engine = "vtracer_mono" if is_mono else "vtracer_smooth"
        return _Candidate(svg=svg, dino=scores[0], lpips=scores[1], engine=engine, tried=1)
    except Exception as exc:
        logger.warning("Single logo trace failed, trying full search: %s", exc)
        return None


def vectorize_bytes(
    data: bytes,
    *,
    quality: QualityTier = "standard",
    engine: EngineChoice = "auto",
    fontless: bool = True,
    progress_callback: ProgressCallback | None = None,
) -> VectorizeOutput:
    settings = get_settings()
    started = time.perf_counter()

    def report(phase: str, message: str | None = None) -> None:
        if not progress_callback:
            return
        msg = message or _PHASE_LABELS.get(phase, phase)
        try:
            progress_callback(phase, msg)
        except TypeError:
            progress_callback(msg)

    report("preprocessing")
    probed_kind = validate_image_limits(data, settings)
    cap = dimension_cap_for_kind(probed_kind, settings)
    img, arr = load_image_bytes(data, cap)
    width, height = img.size
    stats = image_stats(arr)
    raw_kind = classify_image(stats)
    is_mono = preprocess.is_monochrome_logo(arr)
    kind = "logo" if is_mono else raw_kind
    detected = (
        f"Detected: {kind} ({stats['palette_size']} palette colors, "
        f"edge_density={stats['edge_density']:.3f}"
        + (", monochrome" if is_mono else "")
        + (", transparent" if stats.get("has_transparency") else "")
        + ")"
    )
    report("preprocessing", detected)
    logger.info(detected)

    candidates: list[_Candidate] = []

    def _announce(candidate: _Candidate | None, engine_label: str, phase: str) -> None:
        if candidate is None:
            report(phase, f"{engine_label}: no output (skipped)")
            return
        report(
            phase,
            f"{engine_label}: dino={candidate.dino:.3f} "
            f"lpips={candidate.lpips:.3f} mean={(candidate.dino + candidate.lpips) / 2:.3f}",
        )

    # Interior coverage, not raw RGB count: JPEG compression and anti-aliasing
    # can introduce thousands of shades into a three-color logo.
    flat = None
    if (
        engine == "auto"
        and kind == "logo"
        and settings.auto_use_ensemble
        and settings.vtracer_smooth_enabled
        and settings.path_smoothing_enabled
        and 2 <= stats["palette_size"] <= 6
        and stats["flat_ratio"] >= 0.75
        and stats["palette_tight_coverage"] >= 0.99
        and arr[..., 3].min() == 255
    ):
        phase = "vtracer_mono" if is_mono else "vtracer_smooth"
        report(phase)
        flat = _try_flat_logo(img, is_mono)
        if flat:
            candidates.append(flat)
            _announce(flat, "VTracer monochrome" if is_mono else "VTracer smooth", phase)

    if not flat and engine in ("auto", "vtracer"):
        report("vtracer", "VTracer: tracing...")
        vt = _run_vtracer(img, width, height, kind)
        if vt:
            candidates.append(vt)
        _announce(vt, "VTracer", "vtracer")

    run_smooth = engine == "vtracer_smooth" or (
        engine == "auto" and settings.vtracer_smooth_enabled and kind != "photo"
    )
    if run_smooth and not flat:
        report("vtracer_smooth", "VTracer smooth: palette + smooth-curve tracing...")
        sm = _run_vtracer_smooth(img, width, height, kind)
        if sm:
            candidates.append(sm)
        elif engine == "vtracer_smooth":
            raise RuntimeError("Smooth-curve VTracer pipeline produced no output")
        _announce(sm, "VTracer smooth", "vtracer_smooth")

    run_mono = engine == "vtracer_mono" or (
        engine == "auto" and kind == "logo" and is_mono
    )
    if run_mono and not flat:
        report("vtracer_mono", "VTracer monochrome: 2-color sub-pixel trace...")
        mn = _run_vtracer_mono(img, width, height, kind)
        if mn:
            candidates.append(mn)
        elif engine == "vtracer_mono":
            raise RuntimeError("Monochrome VTracer pipeline produced no output")
        _announce(mn, "VTracer monochrome", "vtracer_mono")

    if not candidates:
        raise RuntimeError("Vectorization produced no output")

    base = _pick_best_candidate(candidates, kind)
    total_tried = sum(c.tried for c in candidates)

    rank_label = "mean(dino,lpips)" if kind == "logo" else "dino"
    winner_score = (base.dino + base.lpips) / 2 if kind == "logo" else base.dino
    decision = (
        f"Winner: {base.engine} ({rank_label}={winner_score:.3f}) "
        f"out of {len(candidates)} engine(s)"
    )
    report("refining", decision)
    logger.info(decision)

    base_dino = base.dino
    final_svg = base.svg
    final_dino = base.dino
    final_lpips = base.lpips
    refine_passes = 0
    refine_coverage = 0.0

    result = None
    if not flat:
        refine_cap = _refine_passes_for_quality(quality, settings.refine_max_passes)
        try:
            result = refine.iterative_refine(
                img, base.svg, width, height, kind=kind, max_passes=refine_cap
            )
        except Exception as exc:
            logger.warning("refinement failed, keeping base SVG: %s", exc)
    if result and result.passes > 0:
        final_svg = result.svg
        final_dino = result.score
        _, final_lpips = score_svg(img, final_svg, width, height)
        refine_passes = result.passes
        refine_coverage = result.coverage
        report(
            "refining",
            f"Refinement accepted {refine_passes} pass(es), "
            f"final dino={final_dino:.3f} lpips={final_lpips:.3f}",
        )
    elif not flat:
        report("refining", "Refinement: no overlays improved the base SVG")

    smoothing_applied = False
    smoothing_method = "none"
    smoothing_delta = 0.0
    if flat:
        # The accepted candidate already came from the supersampled source.
        smoothing_applied = True
        smoothing_method = "supersample"
    elif settings.path_smoothing_enabled and kind != "photo":
        report("smoothing", "Smoothing edges...")

        def _smoothing_score(candidate_svg: str) -> float:
            dino_val, _ = score_svg(img, candidate_svg, width, height)
            return dino_val

        try:
            smoothed_svg, method, delta = smooth_paths.smooth_svg(
                final_svg,
                width,
                height,
                kind=kind,
                score_fn=_smoothing_score,
                settings=settings,
                source_image=img,
            )
        except Exception as exc:
            logger.warning("smoothing pass failed, keeping refined SVG: %s", exc)
            smoothed_svg, method, delta = final_svg, "none", 0.0

        smoothing_method = method
        smoothing_delta = float(delta)
        if method != "none":
            final_svg = smoothed_svg
            final_dino, final_lpips = score_svg(img, final_svg, width, height)
            smoothing_applied = True
            report(
                "smoothing",
                f"Smoothing accepted via {method} "
                f"(dino {final_dino:.3f}, delta {delta:+.3f})",
            )
        else:
            report(
                "smoothing",
                "Smoothing: no method improved the SVG, kept refined output",
            )
    else:
        reason = "kind=photo" if kind == "photo" else "disabled"
        report("smoothing", f"Smoothing skipped ({reason})")

    report("sanitizing")

    if fontless:
        try:
            final_svg = enforce_fontless(final_svg)
        except ValueError as exc:
            logger.warning("fontless sanitize failed (%s); using base SVG", exc)
            final_svg = enforce_fontless(base.svg)
            final_dino = base.dino
            final_lpips = base.lpips
            refine_passes = 0
            refine_coverage = 0.0
            smoothing_applied = False
            smoothing_method = "none"
            smoothing_delta = 0.0

    candidate_scores = [
        {
            "engine": c.engine,
            "dino": round(c.dino, 4),
            "lpips": round(c.lpips, 4),
            "mean": round((c.dino + c.lpips) / 2, 4),
            "selected": c is base,
            "tried": c.tried,
        }
        for c in candidates
    ]

    ms = int((time.perf_counter() - started) * 1000)
    return VectorizeOutput(
        svg=final_svg,
        width=width,
        height=height,
        dino_score=final_dino,
        lpips=final_lpips,
        engine=base.engine,
        candidates_tried=total_tried,
        path_count=count_paths(final_svg),
        ms=ms,
        base_dino_score=base_dino,
        refine_passes=refine_passes,
        refine_coverage=refine_coverage,
        candidate_scores=candidate_scores,
        decision=decision,
        smoothing_applied=smoothing_applied,
        smoothing_method=smoothing_method,
        smoothing_delta=smoothing_delta,
    )
