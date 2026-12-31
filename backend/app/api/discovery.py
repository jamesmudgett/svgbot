from fastapi import APIRouter, Request

from app.api.agent_docs import router as agent_router
from app.config import get_settings, starvector_config_debug
from app.services import starvector_engine

router = APIRouter(tags=["discovery"])
router.include_router(agent_router)


API_VERSION = "0.2.0"


@router.get("/health")
async def health(request: Request):
    settings = get_settings()
    sv = starvector_engine.availability()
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
        "scoring_backend": settings.scoring_backend,
        "starvector": sv["ready"],
        "starvector_detail": sv,
        "starvector_config": starvector_config_debug(),
        "payments": settings.payments_enabled,
        "payment_protocols": protocols,
        "x402": payment_status.get("x402") if payment_status else {
            "enabled": settings.x402_enabled,
            "configured": False,
            "network": settings.x402_network,
        },
        "price_per_conversion_usd": settings.price_per_conversion_usd,
    }
