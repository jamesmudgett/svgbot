"""SVG rasterization with Cairo and a Windows-friendly svglib/PyMuPDF fallback."""

from __future__ import annotations

import sys
from io import BytesIO

from PIL import Image


def cairo_available() -> bool:
    if "cairosvg" in sys.modules and getattr(
        sys.modules["cairosvg"], "_vectorbot_stub", False
    ):
        return False
    try:
        import cairocffi

        cairocffi.cairo  # noqa: B018
        import cairosvg  # noqa: F401

        return True
    except Exception:
        return False


def rasterize_svg_rgba(svg: str, width: int, height: int) -> Image.Image:
    """Rasterize SVG to RGBA PIL preserving transparency when Cairo is present."""
    if cairo_available():
        try:
            import cairosvg

            png_bytes = cairosvg.svg2png(
                bytestring=svg.encode("utf-8"),
                output_width=width,
                output_height=height,
            )
            return Image.open(BytesIO(png_bytes)).convert("RGBA")
        except Exception:
            pass

    return _rasterize_svg_via_pdf(svg, width, height).convert("RGBA")


def rasterize_svg_bytes(svg: str, width: int, height: int) -> Image.Image:
    """Rasterize SVG to RGB PIL; uses Cairo when present, else svglib/reportlab."""
    if cairo_available():
        try:
            import cairosvg

            png_bytes = cairosvg.svg2png(
                bytestring=svg.encode("utf-8"),
                output_width=width,
                output_height=height,
                background_color="white",
            )
            return Image.open(BytesIO(png_bytes)).convert("RGB")
        except Exception:
            pass

    return _rasterize_svg_via_pdf(svg, width, height)


def _rasterize_svg_via_pdf(svg: str, width: int, height: int) -> Image.Image:
    """svglib -> PDF -> pixmap (no native Cairo required)."""
    from reportlab.graphics import renderPDF
    from svglib.svglib import svg2rlg

    try:
        import fitz  # PyMuPDF
    except ImportError as e:
        raise RuntimeError(
            "SVG rasterization requires PyMuPDF on Windows: pip install pymupdf"
        ) from e

    drawing = svg2rlg(BytesIO(svg.encode("utf-8")))
    if drawing is None:
        raise ValueError("Could not parse SVG for rasterization")

    pdf_bytes = renderPDF.drawToString(drawing)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        page = doc[0]
        rect = page.rect
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError("Empty SVG bounds")
        matrix = fitz.Matrix(width / rect.width, height / rect.height)
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    finally:
        doc.close()


def clean_svg_without_cairo(svg_text: str) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(svg_text, "xml")
        cleaned = soup.prettify()
    except ImportError:
        from xml.dom import minidom

        cleaned = minidom.parseString(svg_text.encode("utf-8")).toprettyxml(indent="  ")
    return "\n".join(
        line
        for line in cleaned.split("\n")
        if line.strip() and not line.strip().startswith("<?xml")
    )
