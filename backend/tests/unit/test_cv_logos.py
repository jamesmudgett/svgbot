"""Regression tests for the pure math / CV logo vectorization pipeline.

Covers the core failure modes reported on basic logos:
- Multi-color anti-aliased logos misclassified as photos or collapsed to 2 colors
- Transparent PNG logos turning black or gaining fake background rectangles
- Over-detailed jagged edges (line stairsteps / 3rd-color AA fringe halos)
- Sharp corners and thin strokes lost to destructive blur
"""

from __future__ import annotations

import io
import math
import re

import numpy as np
from PIL import Image, ImageDraw

from app.services import cv_score, orchestrator, preprocess
from app.services.svg_raster import rasterize_svg_rgba


def _to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _hex_fills(svg: str) -> set[str]:
    return {c.upper() for c in re.findall(r'fill="([^"]+)"', svg)}


def _multicolor_aa_logo() -> Image.Image:
    """5-color anti-aliased logo: white bg, black circle, red triangle, blue square, gray bar."""
    s = 4
    im = Image.new("RGBA", (256 * s, 256 * s), (255, 255, 255, 255))
    d = ImageDraw.Draw(im)
    d.ellipse((24 * s, 24 * s, 232 * s, 232 * s), fill=(25, 25, 30, 255))
    d.polygon(
        [(128 * s, 45 * s), (205 * s, 185 * s), (51 * s, 185 * s)],
        fill=(225, 45, 45, 255),
    )
    d.rectangle((95 * s, 115 * s, 161 * s, 170 * s), fill=(35, 110, 230, 255))
    d.rectangle((70 * s, 195 * s, 186 * s, 210 * s), fill=(140, 145, 155, 255))
    return im.resize((256, 256), Image.Resampling.LANCZOS)


def _transparent_star_logo() -> Image.Image:
    """2-color anti-aliased star + ring on a transparent PNG background."""
    s = 4
    im = Image.new("RGBA", (256 * s, 256 * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((20 * s, 20 * s, 236 * s, 236 * s), fill=(18, 82, 168, 255))
    d.ellipse((44 * s, 44 * s, 212 * s, 212 * s), fill=(0, 0, 0, 0))
    pts = []
    for i in range(10):
        r = 72 * s if i % 2 == 0 else 30 * s
        angle = -math.pi / 2 + i * math.pi / 5
        pts.append((128 * s + r * math.cos(angle), 128 * s + r * math.sin(angle)))
    d.polygon(pts, fill=(245, 168, 24, 255))
    return im.resize((256, 256), Image.Resampling.LANCZOS)


def _transparent_mono_logo() -> Image.Image:
    """1-color dark diamond with circular cutout on a transparent PNG background."""
    s = 4
    im = Image.new("RGBA", (256 * s, 256 * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.polygon(
        [(128 * s, 20 * s), (236 * s, 128 * s), (128 * s, 236 * s), (20 * s, 128 * s)],
        fill=(30, 41, 59, 255),
    )
    d.ellipse((80 * s, 80 * s, 176 * s, 176 * s), fill=(0, 0, 0, 0))
    return im.resize((256, 256), Image.Resampling.LANCZOS)


def test_multicolor_aa_logo_classifies_as_logo_and_keeps_all_five_colors():
    img = _multicolor_aa_logo()
    arr = np.array(img)
    stats = preprocess.image_stats(arr)
    assert stats["unique_colors"] > 256, "anti-aliased fixture should have >256 raw RGB values"
    assert preprocess.classify_image(stats) == "logo"
    assert preprocess.is_monochrome_logo(arr) is False

    pal = preprocess.discover_palette(img)
    assert pal.size == 5

    out = orchestrator.vectorize_bytes(
        _to_png(img), quality="standard", engine="auto", fontless=True
    )
    fills = _hex_fills(out.svg)
    assert len(fills) == 5, f"multi-color logo must keep all 5 colors (got {fills})"
    assert out.path_count <= 10, f"expected clean minimal paths, got {out.path_count}"
    assert out.dino_score >= 0.94
    assert out.lpips >= 0.94


def test_transparent_png_logo_preserves_transparency_and_exact_colors():
    img = _transparent_star_logo()
    pal = preprocess.discover_palette(img)
    assert pal.has_transparency is True
    assert pal.size == 2

    out = orchestrator.vectorize_bytes(
        _to_png(img), quality="standard", engine="auto", fontless=True
    )
    fills = _hex_fills(out.svg)
    assert len(fills) == 2, f"transparent 2-color logo must have exactly 2 fills (got {fills})"
    assert "#000000" not in fills
    assert "#FFFFFF" not in fills
    assert out.path_count <= 6
    assert out.dino_score >= 0.94

    # Corners of the rendered SVG must stay transparent (alpha == 0).
    rendered = np.array(rasterize_svg_rgba(out.svg, 256, 256))
    assert int(rendered[4, 4, 3]) == 0
    assert int(rendered[250, 250, 3]) == 0


def test_transparent_mono_logo_detected_as_monochrome_and_traces_cleanly():
    img = _transparent_mono_logo()
    arr = np.array(img)
    assert preprocess.is_monochrome_logo(arr) is True

    out = orchestrator.vectorize_bytes(
        _to_png(img), quality="standard", engine="auto", fontless=True
    )
    assert out.path_count <= 3
    assert out.dino_score >= 0.95
    rendered = np.array(rasterize_svg_rgba(out.svg, 256, 256))
    # Outer corner and inner cutout center must both stay transparent.
    assert int(rendered[4, 4, 3]) == 0
    assert int(rendered[128, 128, 3]) == 0


def test_cv_score_penalizes_over_detailed_jagged_svg():
    clean = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<path d="M 10 10 C 30 10 70 10 90 10 C 90 30 90 70 90 90 Z" fill="#000"/>'
        "</svg>"
    )
    jagged_cmds = " ".join(f"L {10 + (i % 80)} {10 + (i // 4)}" for i in range(400))
    jagged = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        + "".join(
            f'<path d="M 0 0 {jagged_cmds} Z" fill="#000"/>' for _ in range(30)
        )
        + "</svg>"
    )
    assert cv_score.complexity_penalty(clean, kind="logo") == 0.0
    assert cv_score.complexity_penalty(jagged, kind="logo") > 0.02
    assert cv_score.rank_score(0.97, 0.97, clean, kind="logo") > cv_score.rank_score(
        0.975, 0.975, jagged, kind="logo"
    )


def _gradient_app_icon() -> Image.Image:
    s = 2
    w = 256 * s
    yy, xx = np.mgrid[0:w, 0:w].astype(np.float32) / float(w - 1)
    t = 0.6 * xx + 0.4 * yy
    r = np.where(t < 0.5, 58 + (198 - 58) * (t * 2), 198 + (255 - 198) * ((t - 0.5) * 2))
    g = np.where(t < 0.5, 46 + (48 - 46) * (t * 2), 48 + (118 - 48) * ((t - 0.5) * 2))
    b = np.where(t < 0.5, 210 + (178 - 210) * (t * 2), 178 + (87 - 178) * ((t - 0.5) * 2))
    grad = np.stack([r, g, b], axis=-1).clip(0, 255).astype(np.uint8)
    mask = Image.new("L", (w, w), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (16 * s, 16 * s, 240 * s, 240 * s), radius=54 * s, fill=255
    )
    im = Image.fromarray(np.dstack([grad, np.array(mask)]), mode="RGBA")
    d = ImageDraw.Draw(im)
    d.polygon(
        [
            (142 * s, 54 * s),
            (82 * s, 138 * s),
            (126 * s, 138 * s),
            (114 * s, 202 * s),
            (174 * s, 118 * s),
            (130 * s, 118 * s),
        ],
        fill=(255, 255, 255, 255),
    )
    return im.resize((256, 256), Image.Resampling.LANCZOS)


def _heraldic_crest() -> Image.Image:
    s = 4
    w = 256 * s
    im = Image.new("RGBA", (w, w), (255, 255, 255, 255))
    d = ImageDraw.Draw(im)
    d.polygon(
        [(48 * s, 44 * s), (208 * s, 44 * s), (208 * s, 136 * s), (128 * s, 224 * s), (48 * s, 136 * s)],
        fill=(18, 42, 82, 255),
    )
    d.polygon(
        [(58 * s, 54 * s), (198 * s, 54 * s), (198 * s, 132 * s), (128 * s, 210 * s), (58 * s, 132 * s)],
        fill=(230, 178, 34, 255),
    )
    d.polygon(
        [(68 * s, 64 * s), (128 * s, 64 * s), (128 * s, 132 * s), (68 * s, 132 * s)],
        fill=(196, 38, 48, 255),
    )
    d.polygon(
        [(128 * s, 64 * s), (188 * s, 64 * s), (188 * s, 132 * s), (128 * s, 132 * s)],
        fill=(28, 128, 92, 255),
    )
    d.polygon(
        [(68 * s, 132 * s), (128 * s, 132 * s), (128 * s, 198 * s)],
        fill=(44, 108, 196, 255),
    )
    d.polygon(
        [(128 * s, 132 * s), (188 * s, 132 * s), (128 * s, 198 * s)],
        fill=(112, 58, 166, 255),
    )
    d.ellipse((118 * s, 24 * s, 138 * s, 44 * s), fill=(242, 92, 54, 255))
    return im.resize((256, 256), Image.Resampling.LANCZOS)


def test_gradient_app_icon_classifies_as_illustration_and_keeps_smooth_gradient():
    img = _gradient_app_icon()
    stats = preprocess.image_stats(img)
    assert preprocess.classify_image(stats) == "illustration"

    out = orchestrator.vectorize_bytes(
        _to_png(img), quality="standard", engine="auto", fontless=True
    )
    assert out.dino_score >= 0.87
    assert out.lpips >= 0.89
    rendered = np.array(rasterize_svg_rgba(out.svg, 256, 256))
    # Rounded-icon corners must stay transparent.
    assert int(rendered[2, 2, 3]) == 0
    assert int(rendered[253, 253, 3]) == 0


def test_multicolor_heraldic_crest_preserves_distinct_colors_and_crisp_edges():
    img = _heraldic_crest()
    pal = preprocess.discover_palette(img, max_colors=12)
    assert pal.size >= 6

    out = orchestrator.vectorize_bytes(
        _to_png(img), quality="standard", engine="auto", fontless=True
    )
    assert out.dino_score >= 0.90
    assert out.lpips >= 0.93
    assert out.path_count <= 25

