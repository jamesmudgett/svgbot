"""Shared listing copy and MPP extensions for FastAPI's OpenAPI document."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from app.config import Settings
from app.payments.pricing import pricing_tiers_summary

VECTORIZE_PATH = "/api/vectorize"
SERVICE_DESCRIPTION = (
    "SvgBot converts raster images to SVG from an upload or public URL. "
    "Auto mode tries different VTracer settings, renders each SVG and compares it to the original. "
    "For logos it balances color and edge accuracy and penalizes jagged or excessive paths. "
    "For illustrations and photos it prioritizes color fidelity."
)


def conversion_price(settings: Settings) -> str:
    tiers = pricing_tiers_summary(settings)
    low, high = tiers[0]["price_usd"], tiers[-1]["price_usd"]
    if low == high:
        return f"${low} per conversion."
    return f"${low} to ${high} per conversion based on image complexity and quality."


def install_mpp_discovery(app: FastAPI, mpp: Any, settings: Settings) -> None:
    """Keep FastAPI's request/response schemas and add the SDK's actual Tempo offers."""
    from mpp import discovery

    base = pricing_tiers_summary(settings)[0]["price_usd"]
    description = conversion_price(settings)
    route = discovery.HandlerRoute(
        method="POST", path=VECTORIZE_PATH, handler=mpp.charge(amount=base)
    )
    document = discovery.generate(mpp, [route])
    payment = document["paths"][VECTORIZE_PATH]["post"]["x-payment-info"]
    for offer in payment["offers"]:
        offer["description"] = description
        if settings.x402_dynamic_pricing:
            offer["amount"] = None

    original_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        # Merge after FastAPI serialization so the required dynamic amount: null survives.
        schema = original_openapi()
        if "x-service-info" in schema:
            return schema
        schema["info"]["description"] = SERVICE_DESCRIPTION
        schema["x-service-info"] = {
            "categories": ["media", "image-processing"],
            "docs": {"homepage": "https://svg.bot", "apiReference": "https://svg.bot/docs"},
        }
        operation = schema["paths"][VECTORIZE_PATH]["post"]
        operation["x-payment-info"] = payment
        operation["responses"]["402"] = {
            "description": "Payment required. WWW-Authenticate contains the exact Tempo quote.",
            "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
        }
        return schema

    app.openapi = openapi
