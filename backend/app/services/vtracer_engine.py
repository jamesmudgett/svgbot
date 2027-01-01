from __future__ import annotations

import re
import tempfile
from pathlib import Path

import vtracer
from PIL import Image

from app.services import cv_score
from app.services.dino_score import score_svg

_HAS_VTRACER_V1 = hasattr(vtracer, "Config") and hasattr(vtracer, "convert_pixels")

_V1_CONFIG_KEYS = {
    "clustering",
    "hierarchical",
    "mode",
    "filter_speckle",
    "color_precision",
    "layer_difference",
    "corner_threshold",
    "length_threshold",
    "max_iterations",
    "splice_threshold",
    "simplify",
    "path_precision",
    "palette",
    "max_colors",
    "optimize",
    "binary_threshold",
    "adaptive",
    "adaptive_window",
    "adaptive_t",
    "watershed_detail",
}

_LEGACY_KEYS = {
    "colormode",
    "hierarchical",
    "mode",
    "filter_speckle",
    "color_precision",
    "layer_difference",
    "corner_threshold",
    "length_threshold",
    "max_iterations",
    "splice_threshold",
    "path_precision",
}


def _write_temp_png(img: Image.Image) -> Path:
    f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    img.save(f.name, format="PNG")
    return Path(f.name)


DEFAULT_GRID = [
    {"colormode": "color", "color_precision": 6, "filter_speckle": 6, "path_precision": 2, "simplify": 0.5, "optimize": 2},
    {"colormode": "color", "color_precision": 5, "filter_speckle": 10, "path_precision": 2, "simplify": 0.9, "optimize": 2},
    {"colormode": "color", "color_precision": 7, "filter_speckle": 4, "path_precision": 2, "simplify": 0.3, "optimize": 2},
]

# Logos traced directly (no pre-quantization): sweeps sharp corners vs clean curves.
LOGO_GRID = [
    {
        "colormode": "color",
        "color_precision": 6,
        "filter_speckle": 4,
        "path_precision": 2,
        "corner_threshold": 50,
        "length_threshold": 4.0,
        "layer_difference": 16,
        "simplify": 0.75,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "color_precision": 5,
        "filter_speckle": 6,
        "path_precision": 2,
        "corner_threshold": 65,
        "length_threshold": 5.0,
        "splice_threshold": 50,
        "simplify": 1.25,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "color_precision": 7,
        "filter_speckle": 3,
        "path_precision": 2,
        "corner_threshold": 45,
        "length_threshold": 3.5,
        "layer_difference": 12,
        "simplify": 0.4,
        "optimize": 2,
    },
]


# 1-2 color monochrome logos (paired with exact discovered palette + subpixel clean).
# Sweeps crisp geometric corners -> balanced -> smooth rounded curves, keeping
# simplify <= 0.9 px so small letter counters (e.g. 'e', 'a') never collapse.
LOGO_MONO_GRID = [
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 4,
        "filter_speckle": 2,
        "path_precision": 2,
        "corner_threshold": 48,
        "length_threshold": 4.0,
        "splice_threshold": 45,
        "simplify": 0.35,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 4,
        "filter_speckle": 3,
        "path_precision": 2,
        "corner_threshold": 62,
        "length_threshold": 4.5,
        "splice_threshold": 52,
        "simplify": 0.65,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 4,
        "filter_speckle": 4,
        "path_precision": 2,
        "corner_threshold": 75,
        "length_threshold": 5.5,
        "splice_threshold": 60,
        "simplify": 0.95,
        "optimize": 2,
    },
]


# Multi-color flat logos / icons (paired with exact discovered K-color palette
# and AA de-fringing). Sweeps crisp geometric corners -> clean rounded splines
# so basic logos never suffer from jagged over-detailed edges or collapsed holes.
LOGO_SMOOTH_GRID = [
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 6,
        "filter_speckle": 2,
        "path_precision": 2,
        "corner_threshold": 45,
        "length_threshold": 5.5,
        "splice_threshold": 45,
        "layer_difference": 16,
        "simplify": 0.35,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 5,
        "filter_speckle": 3,
        "path_precision": 2,
        "corner_threshold": 62,
        "length_threshold": 6.0,
        "splice_threshold": 52,
        "layer_difference": 16,
        "simplify": 0.65,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "color_precision": 5,
        "filter_speckle": 4,
        "path_precision": 2,
        "corner_threshold": 76,
        "length_threshold": 6.5,
        "splice_threshold": 60,
        "simplify": 0.95,
        "optimize": 2,
    },
    {
        "colormode": "color",
        "hierarchical": "cutout",
        "mode": "spline",
        "color_precision": 6,
        "filter_speckle": 2,
        "path_precision": 2,
        "corner_threshold": 48,
        "length_threshold": 5.5,
        "splice_threshold": 48,
        "simplify": 0.35,
        "optimize": 2,
    },
]


def _scale_params(params: dict, scale: int) -> dict:
    """Scale pixel-unit VTracer parameters when tracing an upsampled image."""
    if scale <= 1:
        return dict(params)
    out = dict(params)
    if "filter_speckle" in out:
        out["filter_speckle"] = int(out["filter_speckle"]) * scale * scale
    if "length_threshold" in out:
        out["length_threshold"] = float(out["length_threshold"]) * scale
    if "simplify" in out and out["simplify"] is not None:
        out["simplify"] = float(out["simplify"]) * scale
    return out


def _renormalize_viewbox(svg: str, target_w: int, target_h: int, scale: int) -> str:
    """Ensure root `<svg>` declares `viewBox="0 0 target_w target_h"`."""
    open_match = re.search(r"<svg\b[^>]*>", svg, re.IGNORECASE)
    if not open_match:
        return svg
    open_tag = open_match.group(0)
    new_open = re.sub(r'\sviewBox\s*=\s*"[^"]*"', "", open_tag, flags=re.IGNORECASE)
    new_open = re.sub(r'\swidth\s*=\s*"[^"]*"', "", new_open, flags=re.IGNORECASE)
    new_open = re.sub(r'\sheight\s*=\s*"[^"]*"', "", new_open, flags=re.IGNORECASE)
    new_open = (
        new_open[:-1]
        + f' viewBox="0 0 {target_w} {target_h}" '
        + f'width="{target_w}" height="{target_h}">'
    )

    body_start = open_match.end()
    body_end = svg.rfind("</svg>")
    if body_end == -1:
        return svg
    body = svg[body_start:body_end]
    if scale != 1:
        inv = 1.0 / float(scale)
        body = f'<g transform="scale({inv:.6f})">{body}</g>'
    return svg[: open_match.start()] + new_open + body + "</svg>"


def _to_v1_config(opts: dict) -> "vtracer.Config":
    v1: dict = {}
    colormode = opts.get("colormode", "color")
    if "clustering" in opts:
        v1["clustering"] = opts["clustering"]
    elif colormode == "binary":
        v1["clustering"] = "binary"
    else:
        v1["clustering"] = "color-cluster"

    for key, val in opts.items():
        if key in _V1_CONFIG_KEYS and val is not None:
            v1[key] = val

    # vtracer 1.x path_precision is decimal digits; clamp to [0, 8].
    if "path_precision" in v1:
        v1["path_precision"] = max(0, min(8, int(v1["path_precision"])))
    return vtracer.Config(**v1)


def vectorize(img: Image.Image, **params) -> str:
    """Trace a PIL image to SVG using vtracer (supports both v1.x and v0.6.x)."""
    opts = {
        "colormode": "color",
        "hierarchical": "stacked",
        "mode": "spline",
        "filter_speckle": 4,
        "color_precision": 6,
        "path_precision": 2,
    }
    opts.update(params)

    if _HAS_VTRACER_V1:
        rgba = img.convert("RGBA")
        w, h = rgba.size
        cfg = _to_v1_config(opts)
        svg = cfg.convert_pixels(rgba.tobytes(), w, h)
        # Ensure viewBox is always present so downstream renderers and mergers align.
        if "viewBox" not in svg[:400]:
            svg = _renormalize_viewbox(svg, w, h, 1)
        return svg

    # Legacy vtracer 0.6.x fallback
    inp = _write_temp_png(img)
    out = inp.with_suffix(".svg")
    legacy_opts = {k: v for k, v in opts.items() if k in _LEGACY_KEYS and v is not None}
    try:
        vtracer.convert_image_to_svg_py(str(inp), str(out), **legacy_opts)
        return out.read_text(encoding="utf-8")
    finally:
        inp.unlink(missing_ok=True)
        out.unlink(missing_ok=True)


def trace_candidate(
    img: Image.Image,
    width: int,
    height: int,
    preset: dict,
    *,
    scale: int,
    palette: list[str] | None,
) -> str:
    """Apply one grid preset and map the result to source coordinates."""
    params = _scale_params(preset, scale)
    if palette and _HAS_VTRACER_V1 and params.get("colormode", "color") != "binary":
        params["palette"] = palette
    svg = vectorize(img, **params)
    return _renormalize_viewbox(svg, width, height, scale) if scale != 1 else svg


def auto_tune(
    img: Image.Image,
    width: int,
    height: int,
    grid: list[dict] | None = None,
    *,
    original_img: Image.Image | None = None,
    scale: int = 1,
    kind: str = "logo",
    palette: list[str] | None = None,
) -> tuple[str, float]:
    """Sweep `grid` and return the cleanest, highest-fidelity `(svg, fidelity)`.

    When `original_img` is given (e.g. tracing a cleaned/upscaled copy), every
    candidate is renormalized back to `(width, height)` and scored against the
    *original* image using combined visual fidelity + vector parsimony so
    over-detailed jagged paths do not beat smooth minimal Bezier curves.
    """
    if grid is None:
        grid = DEFAULT_GRID

    target = original_img if original_img is not None else img
    best_svg = ""
    best_rank = -1e9
    best_dino = -1.0

    for raw_params in grid:
        try:
            svg = trace_candidate(
                img, width, height, raw_params, scale=scale, palette=palette
            )
            dino, lpips = score_svg(target, svg, width, height)
            r = cv_score.rank_score(dino, lpips, svg, kind=kind)
            if r > best_rank:
                best_rank = r
                best_dino = dino
                best_svg = svg
        except Exception:
            continue

    if not best_svg:
        best_svg = trace_candidate(img, width, height, {}, scale=scale, palette=palette)
        best_dino, _ = score_svg(target, best_svg, width, height)
    return best_svg, best_dino
