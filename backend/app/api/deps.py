from fastapi import HTTPException, Request

from app.config import QualityTier, get_settings


def parse_form_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "on")


async def verify_payment(request: Request, _quality: QualityTier = "standard") -> None:
    """Defense-in-depth payment check for POST /api/vectorize.

    When `_PaymentMiddleware` verified USDC, AWS Billing, MPP, or the
    rate-limited free web UI tier, we return immediately so there is never
    a double charge. When payments are enabled but no payment processor is
    active, fail closed with HTTP 503.
    """
    settings = get_settings()
    if not settings.payments_enabled:
        return

    # Already verified by x402 or unified payment middleware before reaching this route.
    if getattr(request.state, "payment_payload", None) is not None:
        return
    if getattr(request.state, "payment_verified_protocol", None) in (
        "mpp",
        "aws_billing",
        "web_ui_free",
    ):
        return

    mpp = getattr(request.app.state, "mpp", None)
    x402_configured = bool(getattr(request.app.state, "x402_configured", False))

    if getattr(request.app.state, "aws_billing", None) or x402_configured:
        raise HTTPException(402, "Payment required")
    if mpp is None:
        raise HTTPException(
            503,
            "Payments are enabled on this server, but no payment processor is active.",
        )

    # Fallback if an app attached `app.state.mpp` directly without `_PaymentMiddleware`.
    quote = getattr(request.state, "complexity_quote", None)
    amount = quote.price_usd if quote is not None else settings.price_per_conversion_usd
    try:
        await mpp.charge(request, amount=amount)
    except Exception as e:
        raise HTTPException(402, f"Payment required: {e}") from e
