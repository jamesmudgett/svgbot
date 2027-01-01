from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

import cv2
import numpy as np
from PIL import Image

from app.config import Settings

_PROBE_THUMB = 512


class ImageTooLargeError(ValueError):
    """Raised when an upload exceeds kind-aware or absolute dimension limits."""


@dataclass
class PaletteInfo:
    """True flat-color palette discovered from low-gradient interior pixels."""

    colors_rgb: np.ndarray  # (K, 3) uint8
    colors_hex: list[str]
    flat_ratio: float
    coverage: float
    tight_coverage: float
    has_transparency: bool

    @property
    def size(self) -> int:
        return len(self.colors_hex)


def read_image_dimensions(data: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(data)) as img:
        return img.size


def dimension_cap_for_kind(kind: str, settings: Settings) -> int:
    if kind == "logo":
        return settings.max_image_dimension_logo
    if kind == "illustration":
        return settings.max_image_dimension_illustration
    return settings.max_image_dimension_photo


def probe_image_kind(data: bytes) -> str:
    """Classify on a small thumbnail so huge uploads are not fully decoded."""
    with Image.open(BytesIO(data)) as img:
        img.draft(img.mode, (_PROBE_THUMB, _PROBE_THUMB))
        thumb = img.copy()
        thumb.thumbnail((_PROBE_THUMB, _PROBE_THUMB), Image.Resampling.LANCZOS)
        arr = np.array(thumb.convert("RGBA"))
    stats = image_stats(arr)
    raw_kind = classify_image(stats)
    if is_monochrome_logo(arr):
        return "logo"
    return raw_kind


def validate_image_limits(data: bytes, settings: Settings) -> str:
    """Return probed image kind; raise ``ImageTooLargeError`` when over hard limits."""
    width, height = read_image_dimensions(data)
    long_edge = max(width, height)
    if long_edge > settings.max_image_dimension_absolute:
        raise ImageTooLargeError(
            f"Image too large ({width}x{height} px). "
            f"Maximum allowed dimension is {settings.max_image_dimension_absolute} px "
            "on the longest side."
        )

    kind = probe_image_kind(data)
    cap = dimension_cap_for_kind(kind, settings)
    if kind == "photo" and long_edge > cap:
        raise ImageTooLargeError(
            f"This image looks like a photo at {width}x{height} px. "
            f"Photos are limited to {cap} px on the longest side. "
            "Try resizing or cropping before uploading."
        )
    return kind


def load_image_bytes(data: bytes, max_dimension: int) -> tuple[Image.Image, np.ndarray]:
    with Image.open(BytesIO(data)) as img:
        img = img.convert("RGBA")
    img = _resize_if_needed(img, max_dimension)
    arr = np.array(img)
    return img, arr


def _resize_if_needed(img: Image.Image, max_dimension: int) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_dimension:
        return img
    scale = max_dimension / longest
    new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
    return img.resize(new_size, Image.Resampling.LANCZOS)


def _to_rgba_array(img_or_arr: Image.Image | np.ndarray) -> np.ndarray:
    if isinstance(img_or_arr, Image.Image):
        return np.array(img_or_arr.convert("RGBA"))
    arr = np.asarray(img_or_arr)
    if arr.ndim == 2:
        rgb = np.stack([arr] * 3, axis=-1)
        alpha = np.full(arr.shape + (1,), 255, dtype=np.uint8)
        return np.concatenate([rgb, alpha], axis=-1)
    if arr.shape[2] == 3:
        alpha = np.full(arr.shape[:2] + (1,), 255, dtype=np.uint8)
        return np.concatenate([arr, alpha], axis=-1)
    return arr[..., :4]


def discover_palette(
    img_or_arr: Image.Image | np.ndarray,
    *,
    max_colors: int = 12,
    merge_delta_e: float = 9.0,
) -> PaletteInfo:
    """Discover the true flat-color palette from low-gradient interior pixels.

    Anti-aliased logo PNGs often contain thousands of blended RGB values along
    every shape boundary. Sampling only opaque, low-gradient interior pixels in
    perceptual CIE Lab space recovers exact brand colors (K=1..12) while
    computing `tight_coverage` (dE <= 6) so smooth gradients are distinguished
    from truly flat logos. Also rescues tiny high-contrast accents (e.g. eye
    highlights, small crown gems) that are too narrow to have 3x3 flat interiors.
    """
    arr = _to_rgba_array(img_or_arr)
    h, w = arr.shape[:2]
    if max(h, w) > 512:
        scale = 512.0 / float(max(h, w))
        arr = cv2.resize(
            arr,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )

    rgb = arr[..., :3]
    alpha = arr[..., 3]
    has_transparency = bool((alpha < 240).sum() > max(4, int(0.005 * alpha.size)))
    opaque = alpha >= 240
    if not opaque.any():
        opaque = alpha >= 128
    if not opaque.any():
        return PaletteInfo(
            colors_rgb=np.empty((0, 3), dtype=np.uint8),
            colors_hex=[],
            flat_ratio=0.0,
            coverage=0.0,
            tight_coverage=0.0,
            has_transparency=has_transparency,
        )

    kernel = np.ones((3, 3), np.uint8)
    dil = cv2.dilate(rgb, kernel)
    ero = cv2.erode(rgb, kernel)
    grad = (dil.astype(np.int16) - ero.astype(np.int16)).max(axis=2)

    opaque_u8 = opaque.astype(np.uint8) * 255
    opaque_ero = cv2.erode(opaque_u8, kernel) > 0
    if not opaque_ero.any():
        opaque_ero = opaque

    interior = opaque_ero & (grad <= 12)
    opaque_count = int(opaque.sum())
    flat_ratio = float(interior.sum()) / float(max(1, opaque_count))

    sample_rgb = rgb[interior] if int(interior.sum()) >= 32 else rgb[opaque]
    if len(sample_rgb) > 50_000:
        idx = np.random.default_rng(0).choice(len(sample_rgb), 50_000, replace=False)
        sample_rgb = sample_rgb[idx]

    lab_u8 = cv2.cvtColor(sample_rgb.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(
        -1, 3
    ).astype(np.float32)
    cie = np.empty_like(lab_u8)
    cie[:, 0] = lab_u8[:, 0] * (100.0 / 255.0)
    cie[:, 1] = lab_u8[:, 1] - 128.0
    cie[:, 2] = lab_u8[:, 2] - 128.0

    bins = np.round(cie / 5.0).astype(np.int32)
    _, inv, counts = np.unique(bins, axis=0, return_inverse=True, return_counts=True)
    order = np.argsort(-counts)

    total_n = len(sample_rgb)
    min_bin_count = max(2, int(total_n * 0.00015))
    clusters: list[list] = []  # [mean_cie, mean_rgb, count]
    for bin_idx in order:
        cnt = int(counts[bin_idx])
        if cnt < min_bin_count and clusters:
            break
        mask_b = inv == bin_idx
        c_cie = cie[mask_b].mean(axis=0)
        c_rgb = sample_rgb[mask_b].mean(axis=0)
        merged = False
        for cl in clusters:
            if float(np.linalg.norm(c_cie - cl[0])) < merge_delta_e:
                w1, w2 = cl[2], cnt
                cl[0] = (cl[0] * w1 + c_cie * w2) / (w1 + w2)
                cl[1] = (cl[1] * w1 + c_rgb * w2) / (w1 + w2)
                cl[2] = w1 + w2
                merged = True
                break
        if not merged:
            clusters.append([c_cie, c_rgb, cnt])
        if len(clusters) >= max_colors * 3:
            break

    kept: list[tuple[np.ndarray, np.ndarray, int]] = []
    min_major = max(12, int(total_n * 0.0012))
    min_accent = max(4, int(total_n * 0.00015))
    for c_cie, c_rgb, cnt in sorted(clusters, key=lambda x: -x[2]):
        rgb_u8 = np.clip(np.round(c_rgb), 0, 255).astype(np.uint8)
        if not kept or cnt >= min_major:
            kept.append((c_cie, rgb_u8, cnt))
        elif cnt >= min_accent and all(
            float(np.linalg.norm(c_cie - k[0])) > 20.0 for k in kept
        ):
            kept.append((c_cie, rgb_u8, cnt))
        if len(kept) >= max_colors:
            break

    # Rescue tiny high-contrast flat accents (e.g. 4px specular eye dots or
    # small gems) whose 3x3 neighborhood touches an edge.
    if kept and len(kept) < max_colors:
        opaque_rgb = rgb[opaque]
        if len(opaque_rgb) > 50_000:
            idx = np.random.default_rng(1).choice(len(opaque_rgb), 50_000, replace=False)
            opaque_rgb = opaque_rgb[idx]
        op_lab_u8 = cv2.cvtColor(
            opaque_rgb.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB
        ).reshape(-1, 3).astype(np.float32)
        op_cie = np.empty_like(op_lab_u8)
        op_cie[:, 0] = op_lab_u8[:, 0] * (100.0 / 255.0)
        op_cie[:, 1] = op_lab_u8[:, 1] - 128.0
        op_cie[:, 2] = op_lab_u8[:, 2] - 128.0
        centers_now = np.array([k[0] for k in kept], dtype=np.float32)
        op_dists = np.linalg.norm(
            op_cie[:, None, :] - centers_now[None, :, :], axis=2
        ).min(axis=1)
        far_mask = op_dists > 24.0
        if int(far_mask.sum()) >= 8:
            far_cie = op_cie[far_mask]
            far_rgb = opaque_rgb[far_mask]
            fbins = np.round(far_cie / 6.0).astype(np.int32)
            _, finv, fcounts = np.unique(
                fbins, axis=0, return_inverse=True, return_counts=True
            )
            for fidx in np.argsort(-fcounts):
                fcnt = int(fcounts[fidx])
                if fcnt < 8 or len(kept) >= max_colors:
                    break
                fmask = finv == fidx
                fc_cie = far_cie[fmask].mean(axis=0)
                fc_rgb = np.clip(np.round(far_rgb[fmask].mean(axis=0)), 0, 255).astype(
                    np.uint8
                )
                # Only add if this mode is genuinely far from every existing color
                # AND does not lie on the linear RGB segment between two existing colors
                # (which would be an anti-aliasing blend!).
                if not all(float(np.linalg.norm(fc_cie - k[0])) > 22.0 for k in kept):
                    continue
                if _is_linear_blend_of_palette(fc_rgb, [k[1] for k in kept]):
                    continue
                kept.append((fc_cie, fc_rgb, fcnt))

    if not kept:
        return PaletteInfo(
            colors_rgb=np.empty((0, 3), dtype=np.uint8),
            colors_hex=[],
            flat_ratio=flat_ratio,
            coverage=0.0,
            tight_coverage=0.0,
            has_transparency=has_transparency,
        )

    centers_cie = np.array([k[0] for k in kept], dtype=np.float32)
    dists = np.linalg.norm(cie[:, None, :] - centers_cie[None, :, :], axis=2).min(axis=1)
    coverage = float((dists <= 16.0).mean())
    tight_coverage = float((dists <= 6.0).mean())

    colors_rgb = np.array([k[1] for k in kept], dtype=np.uint8)
    colors_hex = [f"#{int(r):02X}{int(g):02X}{int(b):02X}" for r, g, b in colors_rgb]
    return PaletteInfo(
        colors_rgb=colors_rgb,
        colors_hex=colors_hex,
        flat_ratio=flat_ratio,
        coverage=coverage,
        tight_coverage=tight_coverage,
        has_transparency=has_transparency,
    )


def _is_linear_blend_of_palette(
    candidate_rgb: np.ndarray, existing_rgbs: list[np.ndarray]
) -> bool:
    """Return True if `candidate_rgb` lies near the RGB segment between two palette colors."""
    c = candidate_rgb.astype(np.float32)
    n = len(existing_rgbs)
    for i in range(n):
        a = existing_rgbs[i].astype(np.float32)
        for j in range(i + 1, n):
            b = existing_rgbs[j].astype(np.float32)
            ab = b - a
            denom = float(np.dot(ab, ab))
            if denom < 1.0:
                continue
            t = float(np.clip(np.dot(c - a, ab) / denom, 0.0, 1.0))
            if 0.08 < t < 0.92:
                proj = a + t * ab
                if float(np.linalg.norm(c - proj)) < 18.0:
                    return True
    return False


def image_stats(arr: np.ndarray) -> dict:
    rgba = _to_rgba_array(arr)
    rgb = rgba[..., :3]
    alpha = rgba[..., 3]
    opaque = alpha >= 128
    flat = rgb[opaque] if opaque.any() else rgb.reshape(-1, 3)
    if len(flat) > 50_000:
        idx = np.random.default_rng(0).choice(len(flat), 50_000, replace=False)
        flat = flat[idx]
    unique = np.unique(flat, axis=0)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 50, 150)
    edge_density = float(edges.mean() / 255.0)
    pal = discover_palette(rgba, max_colors=16)
    return {
        "width": rgba.shape[1],
        "height": rgba.shape[0],
        "unique_colors": len(unique),
        "edge_density": edge_density,
        "palette_size": pal.size,
        "palette_coverage": pal.coverage,
        "palette_tight_coverage": pal.tight_coverage,
        "flat_ratio": pal.flat_ratio,
        "has_transparency": pal.has_transparency,
    }


def classify_image(stats: dict) -> str:
    # Prefer interior-pixel CIELAB palette evidence when available so crisp
    # anti-aliased multi-color logos (with 500+ edge-blend RGB values) are not
    # misclassified as photos, while smooth continuous gradients (low
    # tight_coverage) route to illustration instead of getting banded.
    if "palette_coverage" in stats and "flat_ratio" in stats:
        pal_k = int(stats.get("palette_size", 0))
        cov = float(stats["palette_coverage"])
        tight = float(stats.get("palette_tight_coverage", cov))
        flat_ratio = float(stats["flat_ratio"])
        if (
            pal_k > 0
            and pal_k <= 12
            and cov >= 0.88
            and tight >= 0.94
            and (flat_ratio >= 0.40 or pal_k <= 2)
        ):
            return "logo"
        if pal_k > 0 and pal_k <= 16 and cov >= 0.78 and flat_ratio >= 0.25:
            return "illustration"
        # Fall through to legacy check for tiny/synthetic images with low flat_ratio
        # (e.g. heavily edge-dense 2-color icons).

    colors = stats["unique_colors"]
    edges = stats["edge_density"]
    if colors <= 32 and edges < 0.08:
        return "logo"
    if colors <= 256 and edges < 0.15:
        return "illustration"
    return "photo"


def is_monochrome_logo(
    arr: np.ndarray, *, dominance_threshold: float = 0.92
) -> bool:
    """Return True iff an image is effectively 2 flat colors (or 1 color + alpha).

    Uses interior-pixel CIELAB palette discovery first (avoiding arbitrary RGB
    bin-boundary splits), with a coarse Lab coverage check across all opaque
    pixels so 3-color brand marks and gradients are reliably rejected.
    """
    rgba = _to_rgba_array(arr)
    alpha = rgba[..., 3]
    opaque = alpha >= 128
    if not opaque.any():
        return False

    pal = discover_palette(rgba, max_colors=6)
    expected_max_k = 1 if pal.has_transparency else 2
    if pal.size == 0 or pal.size > expected_max_k:
        return False

    # Verify the discovered 1-2 colors actually dominate the full opaque image
    # (not just flat interior patches).
    rgb_opaque = rgba[opaque][..., :3]
    if len(rgb_opaque) > 50_000:
        idx = np.random.default_rng(0).choice(len(rgb_opaque), 50_000, replace=False)
        rgb_opaque = rgb_opaque[idx]

    lab_pix = cv2.cvtColor(rgb_opaque.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(
        -1, 3
    ).astype(np.float32)
    lab_pal = cv2.cvtColor(pal.colors_rgb.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(
        -1, 3
    ).astype(np.float32)

    cie_pix = np.empty_like(lab_pix)
    cie_pix[:, 0] = lab_pix[:, 0] * (100.0 / 255.0)
    cie_pix[:, 1] = lab_pix[:, 1] - 128.0
    cie_pix[:, 2] = lab_pix[:, 2] - 128.0

    cie_pal = np.empty_like(lab_pal)
    cie_pal[:, 0] = lab_pal[:, 0] * (100.0 / 255.0)
    cie_pal[:, 1] = lab_pal[:, 1] - 128.0
    cie_pal[:, 2] = lab_pal[:, 2] - 128.0

    dists = np.linalg.norm(cie_pix[:, None, :] - cie_pal[None, :, :], axis=2).min(axis=1)
    # Anti-aliased transition pixels sit on the segment between the two tones;
    # requiring dominance_threshold within dE <= 22 cleanly accepts 2-tone AA
    # logos while rejecting 3-color marks and continuous gradients.
    coverage = float((dists <= 22.0).mean())
    return bool(coverage >= dominance_threshold)


def clean_logo_for_tracing(
    img: Image.Image,
    *,
    palette_rgb: np.ndarray | None = None,
    scale: int = 1,
    defringe: bool = True,
    max_dimension: int = 2048,
) -> tuple[Image.Image, int, list[str]]:
    """Prepare a flat-color logo for clean, sub-pixel accurate vector tracing.

    1. Preserves real RGBA transparency (never turns alpha=0 into black).
    2. Bicubic-upsamples small/medium logos by `scale` BEFORE snapping so
       anti-aliased boundary pixels yield smooth sub-pixel contours while
       keeping 90-degree corners sharp (no destructive Gaussian blur).
    3. Snaps every opaque pixel in CIE Lab to the exact discovered palette.
    4. For K >= 3 palettes, constrains boundary pixels to palette colors that
       actually appear as flat interior regions nearby, eliminating fake
       3rd-color anti-aliasing fringe halos (e.g. gray halos on black/white
       edges when the logo also contains a gray accent).

    Returns ``(cleaned_rgba_image, effective_scale, hex_palette)``.
    """
    rgba = img.convert("RGBA")
    w, h = rgba.size
    longest = max(w, h, 1)
    eff_scale = max(1, min(int(scale), max(1, max_dimension // longest)))

    if palette_rgb is None or len(palette_rgb) == 0:
        pal_info = discover_palette(rgba, max_colors=12)
        palette_rgb = pal_info.colors_rgb

    if len(palette_rgb) == 0:
        resized = (
            rgba.resize((w * eff_scale, h * eff_scale), Image.Resampling.BICUBIC)
            if eff_scale > 1
            else rgba
        )
        return resized, eff_scale, []

    if eff_scale > 1:
        work = rgba.resize((w * eff_scale, h * eff_scale), Image.Resampling.BICUBIC)
    else:
        work = rgba

    arr = np.array(work)
    rgb = arr[..., :3]
    alpha = arr[..., 3]
    has_alpha = bool((alpha < 240).sum() > max(4, int(0.005 * alpha.size)))
    fg = (alpha >= 128) if has_alpha else np.ones(alpha.shape, dtype=bool)

    pal_rgb = np.asarray(palette_rgb, dtype=np.uint8)
    k_count = len(pal_rgb)

    pal_lab = cv2.cvtColor(pal_rgb.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(
        -1, 3
    ).astype(np.float32)
    img_lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)

    # Keep one running minimum instead of several H x W x K tensors at
    # supersampled resolution. Lab channels are bytes, so each squared
    # difference has only 256 possible values. Strict < preserves argmin ties.
    channels = cv2.split(img_lab)
    values = np.arange(256, dtype=np.float32)
    min_dist = np.full(alpha.shape, np.inf, dtype=np.float32)
    labels = np.zeros(alpha.shape, dtype=np.int32)
    for k, color in enumerate(pal_lab):
        dist = cv2.LUT(channels[0], (values - color[0]) ** 2)
        for channel, center in zip(channels[1:], color[1:]):
            dist += cv2.LUT(channel, (values - center) ** 2)
        labels[dist < min_dist] = k
        np.minimum(dist, min_dist, out=min_dist)
    del channels, dist

    if defringe and k_count >= 3:
        grad = cv2.morphologyEx(rgb, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
        flat = cv2.inRange(grad, (0, 0, 0), (16, 16, 16)) > 0
        # Pixels already very close to a discovered palette color (dE <= ~8,
        # squared Lab dist <= 64) are genuine thin features (e.g. 3px bars,
        # specular eye highlights, small gems) and stay valid seeds even when
        # their 3x3 gradient is high.
        seed = fg & ((min_dist <= 64.0) | ((min_dist <= 140.0) & flat))
        edge_pixels = fg & (~seed)
        if edge_pixels.any() and seed.any():
            radius = max(3, 2 * eff_scale + 1)
            dil_kernel = cv2.getStructuringElement(
                cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1)
            )
            # Only non-seed pixels need a constrained second choice. Keep
            # the initial label where no palette color has a nearby seed.
            edge_lab = img_lab[edge_pixels].astype(np.float32)
            constrained = labels[edge_pixels]
            best = np.full(len(edge_lab), np.inf, dtype=np.float32)
            for k, color in enumerate(pal_lab):
                seed_k = ((labels == k) & seed).astype(np.uint8)
                allowed = cv2.dilate(seed_k, dil_kernel)[edge_pixels] > 0
                distance = np.sum((edge_lab - color) ** 2, axis=1)
                closer = allowed & (distance < best)
                constrained[closer] = k
                best[closer] = distance[closer]
            labels[edge_pixels] = constrained

    out = np.zeros_like(arr)
    out[..., :3] = pal_rgb[labels]
    out[..., 3] = np.where(fg, 255, 0).astype(np.uint8)
    hex_palette = [
        f"#{int(r):02X}{int(g):02X}{int(b):02X}" for r, g, b in pal_rgb
    ]
    return Image.fromarray(out, mode="RGBA"), eff_scale, hex_palette


def clean_for_tracing(
    img: Image.Image,
    *,
    kind: str = "logo",
    palette_size: int = 6,
    bilateral: bool = True,
    bilateral_d: int = 7,
    bilateral_sigma_color: int = 35,
    bilateral_sigma_space: int = 35,
) -> Image.Image:
    """Pre-clean an image so VTracer traces underlying shapes instead of noise.

    - **logo**: bilateral filter + palette snap. Preserves alpha if the input
      image actually has transparency; returns RGB for opaque inputs.
    - **illustration**: bilateral filter only (preserves gradients/shading).
    - **photo**: no-op.
    """
    rgba = img.convert("RGBA")
    alpha = np.array(rgba)[..., 3]
    has_alpha = bool((alpha < 240).sum() > max(4, int(0.005 * alpha.size)))

    if kind == "photo":
        return rgba if has_alpha else img.convert("RGB")

    arr = np.array(rgba)
    rgb = arr[..., :3]
    if bilateral:
        rgb = cv2.bilateralFilter(
            rgb,
            d=bilateral_d,
            sigmaColor=float(bilateral_sigma_color),
            sigmaSpace=float(bilateral_sigma_space),
        )

    if kind == "logo" and palette_size > 0:
        if has_alpha:
            fg = alpha >= 128
            if fg.any():
                rgb_q = rgb.copy()
                rgb_q[fg] = _kmeans_quantize_flat(rgb[fg], palette_size)
                rgb = rgb_q
        else:
            rgb = _kmeans_quantize(rgb, palette_size)

    if has_alpha:
        out = arr.copy()
        out[..., :3] = rgb
        out[..., 3] = np.where(alpha >= 128, 255, 0).astype(np.uint8)
        return Image.fromarray(out, mode="RGBA")
    return Image.fromarray(rgb, mode="RGB")


def clean_rgba_for_tracing(
    rgba: Image.Image,
    *,
    palette_size: int = 6,
    bilateral: bool = True,
    bilateral_d: int = 7,
    bilateral_sigma_color: int = 35,
    bilateral_sigma_space: int = 35,
) -> Image.Image:
    """Denoise and quantize an RGBA residual patch before VTracer sees it."""
    arr = np.array(rgba.convert("RGBA"))
    opaque = arr[..., 3] > 0
    if not opaque.any():
        return rgba

    rgb = arr[..., :3]
    if bilateral:
        rgb = cv2.bilateralFilter(
            rgb,
            d=bilateral_d,
            sigmaColor=float(bilateral_sigma_color),
            sigmaSpace=float(bilateral_sigma_space),
        )
    if palette_size > 0:
        rgb = rgb.copy()
        rgb[opaque] = _kmeans_quantize_flat(rgb[opaque], palette_size)

    out = arr.copy()
    out[..., :3] = rgb
    return Image.fromarray(out, mode="RGBA")


def _kmeans_quantize_flat(pixels: np.ndarray, k: int) -> np.ndarray:
    if len(pixels) == 0:
        return pixels
    unique_count = len(np.unique(pixels, axis=0))
    eff_k = min(k, unique_count)
    if eff_k <= 1:
        mean_col = np.clip(np.round(pixels.mean(axis=0)), 0, 255).astype(np.uint8)
        return np.broadcast_to(mean_col, pixels.shape).copy()
    flat = pixels.astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
    _, labels, centers = cv2.kmeans(
        flat, eff_k, None, criteria, 3, cv2.KMEANS_PP_CENTERS
    )
    centers = centers.astype(np.uint8)
    return centers[labels.flatten()]


def _kmeans_quantize(arr: np.ndarray, k: int) -> np.ndarray:
    """Snap every pixel to one of ``k`` k-means cluster centroids."""
    h, w = arr.shape[:2]
    quantized = _kmeans_quantize_flat(arr.reshape(-1, 3), k)
    return quantized.reshape(h, w, 3)
