from fastapi import APIRouter, Request

from app.api.agent_docs import router as agent_router
from app.config import get_settings
from app.payments.pricing import pricing_tiers_summary
from app.services.worker_pool import get_worker_pool

router = APIRouter(tags=["discovery"])
router.include_router(agent_router)


API_VERSION = "0.2.0"


@router.get("/health")
async def health(request: Request):
    settings = get_settings()
    payment_status = getattr(request.app.state, "payment_status", None)
    protocols: list[str] = []
    if payment_status:
        if payment_status.get("mpp", {}).get("configured"):
            protocols.append("mpp")
        if payment_status.get("x402", {}).get("configured"):
            protocols.append("x402")

    return {
        "status": "ok",
        "api_version": API_VERSION,
        "payments": settings.payments_enabled,
        "free_web_ui": bool(settings.payments_free_web_ui),
        "web_ui_free_rate_limit_per_hour": max(0, settings.web_ui_free_rate_limit_per_hour),
        "payment_protocols": protocols,
        "mpp": payment_status.get("mpp") if payment_status else {
            "configured": False,
            "recipient": settings.mpp_tempo_recipient or None,
            "currency": settings.mpp_tempo_currency or None,
            "chain_id": settings.mpp_tempo_chain_id,
            "dynamic_pricing": settings.x402_dynamic_pricing,
        },
        "x402": payment_status.get("x402") if payment_status else {
            "enabled": settings.x402_enabled,
            "configured": False,
            "network": settings.x402_network,
            "dynamic_pricing": settings.x402_dynamic_pricing,
            "base_price_usd": settings.price_per_conversion_usd,
            "max_price_usd": settings.x402_max_price_usd,
            "pricing_tiers": pricing_tiers_summary(settings),
        },
        "price_per_conversion_usd": settings.price_per_conversion_usd,
        "dynamic_pricing": settings.x402_dynamic_pricing,
        "max_price_usd": settings.x402_max_price_usd,
        "workers": get_worker_pool().stats(),
    }
