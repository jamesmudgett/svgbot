from fastapi import HTTPException, Request

from app.config import QualityTier, get_settings


def parse_form_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "on")


async def verify_payment(request: Request, _quality: QualityTier = "standard") -> None:
    """Verify payment for POST /api/vectorize.

    When x402 middleware verified the request, `request.state.payment_payload`
    is populated so we do not double-charge via MPP. When payments are enabled
    but neither MPP nor x402 is active, fail closed with 503.
    """
    settings = get_settings()
    if not settings.payments_enabled:
        return

    # Already verified by x402 ASGI middleware before reaching this route.
    if getattr(request.state, "payment_payload", None) is not None:
        return

    mpp = getattr(request.app.state, "mpp", None)
    x402_configured = bool(getattr(request.app.state, "x402_configured", False))

    if mpp is None and not x402_configured:
        raise HTTPException(
            503,
            "Payments are enabled on this server, but no payment processor (x402 or MPP) is active.",
        )

    if mpp is None:
        return

    try:
        await mpp.charge(request, amount=settings.price_per_conversion_usd)
    except Exception as e:
        raise HTTPException(402, f"Payment required: {e}") from e
