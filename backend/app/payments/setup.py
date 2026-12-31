"""Wire x402 and MPP payment middleware when enabled."""

from __future__ import annotations

import logging
import re
from typing import Any

import anyio
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.config import Settings, get_settings
from app.payments.pricing import (
    ComplexityQuote,
    estimate_complexity,
    pricing_tiers_summary,
)

logger = logging.getLogger(__name__)

_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_VECTORIZE_PATH = "/api/vectorize"


def _make_replay_receive(body: bytes):
    sent = False

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    return _receive


async def _extract_vectorize_inputs(
    request: Request,
    *,
    max_bytes: int,
) -> tuple[bytes | None, bool, str]:
    """Read and parse multipart/form-data from ``request`` without consuming downstream body.

    Starlette's ``BaseHTTPMiddleware`` wraps ``request`` in ``_CachedRequest``,
    so awaiting ``request.body()`` caches the bytes and replays them intact to
    the downstream FastAPI endpoint.
    """
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes + (1024 * 1024):
                return None, False, "standard"
        except ValueError:
            pass

    body = await request.body()
    if not body or len(body) > max_bytes + (1024 * 1024):
        return None, False, "standard"

    content_type = (request.headers.get("content-type") or "").lower()
    if (
        "multipart/form-data" not in content_type
        and "application/x-www-form-urlencoded" not in content_type
    ):
        return None, False, "standard"

    tmp_request = Request(request.scope, receive=_make_replay_receive(body))
    form = None
    try:
        form = await tmp_request.form()
        quality_raw = form.get("quality")
        quality = str(quality_raw).strip() if quality_raw is not None else "standard"
        image_url_raw = form.get("image_url")
        has_url = bool(image_url_raw and str(image_url_raw).strip())

        image_bytes: bytes | None = None
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            filename = getattr(upload, "filename", None)
            if filename:
                raw = await upload.read()
                if raw:
                    image_bytes = raw
        return image_bytes, has_url, quality
    except Exception as exc:
        logger.debug("x402 pricing pre-parse skipped (%s)", exc)
        return None, False, "standard"
    finally:
        if form is not None:
            try:
                await form.close()
            except Exception:
                pass


class _X402Middleware(BaseHTTPMiddleware):
    """Starlette ASGI middleware wrapping `x402.http.middleware.fastapi.payment_middleware`.

    Adds deterministic complexity-based dynamic pricing on ``POST /api/vectorize``
    and exposes ``sync_facilitator_on_start`` so tests and custom deployments can
    control facilitator startup probing cleanly.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: Any,
        server: Any,
        settings: Settings,
        sync_facilitator_on_start: bool = True,
    ) -> None:
        super().__init__(app)
        from x402.http.middleware.fastapi import payment_middleware

        self._settings = settings
        self._middleware = payment_middleware(
            routes=routes,
            server=server,
            sync_facilitator_on_start=sync_facilitator_on_start,
        )

    async def dispatch(self, request: Request, call_next):
        quote: ComplexityQuote | None = None
        if (
            request.method.upper() == "POST"
            and request.url.path.rstrip("/") == _VECTORIZE_PATH
        ):
            image_bytes, has_url, quality = await _extract_vectorize_inputs(
                request, max_bytes=self._settings.max_upload_bytes
            )
            # Offload PIL/OpenCV thumbnail analysis off the main asyncio event loop.
            quote = await anyio.to_thread.run_sync(
                lambda: estimate_complexity(
                    image_bytes,
                    quality=quality,
                    has_image_url=has_url,
                    settings=self._settings,
                )
            )
            request.state.complexity_quote = quote

        response = await self._middleware(request, call_next)

        if quote is not None:
            response.headers["X-SvgBot-Complexity-Tier"] = quote.tier
            response.headers["X-SvgBot-Complexity-Score"] = f"{quote.score:.3f}"
            response.headers["X-SvgBot-Price-USD"] = quote.price_usd
        return response


def _format_usd_price(raw_price: str) -> str:
    cleaned = str(raw_price).strip()
    if not cleaned:
        return "$0.50"
    if cleaned.startswith("$"):
        return cleaned
    return f"${cleaned}"


def _build_bearer_auth_provider(api_key: str):
    from x402.http import CreateHeadersAuthProvider

    header = {"Authorization": f"Bearer {api_key}"}

    def _create_headers() -> dict[str, dict[str, str]]:
        return {
            "verify": dict(header),
            "settle": dict(header),
            "supported": dict(header),
            "bazaar": dict(header),
        }

    return CreateHeadersAuthProvider(_create_headers)


def configure_payments(
    app: FastAPI,
    *,
    settings: Settings | None = None,
    x402_facilitator: Any | None = None,
) -> dict[str, Any]:
    """Attach configured payment processors to `app` and return status metadata."""
    settings = settings or get_settings()
    status: dict[str, Any] = {
        "enabled": bool(settings.payments_enabled),
        "mpp": {"configured": False, "error": None},
        "x402": {
            "enabled": bool(settings.x402_enabled),
            "configured": False,
            "network": settings.x402_network,
            "pay_to": settings.x402_evm_address or None,
            "facilitator_url": settings.x402_facilitator_url,
            "dynamic_pricing": bool(settings.x402_dynamic_pricing),
            "base_price_usd": settings.price_per_conversion_usd,
            "max_price_usd": settings.x402_max_price_usd,
            "pricing_tiers": pricing_tiers_summary(settings),
            "error": None,
        },
    }
    app.state.x402_configured = False
    app.state.payment_status = status

    if not settings.payments_enabled:
        if settings.x402_enabled:
            logger.warning(
                "X402_ENABLED=true but PAYMENTS_ENABLED=false; set PAYMENTS_ENABLED=true to enforce x402 payments"
            )
        else:
            logger.info("Payments disabled (PAYMENTS_ENABLED=false)")
        return status

    _configure_mpp(app, settings, status)
    _configure_x402(app, settings, status, facilitator_override=x402_facilitator)
    app.state.payment_status = status
    return status


def _configure_mpp(app: FastAPI, settings: Settings, status: dict[str, Any]) -> None:
    if not settings.mpp_secret_key:
        logger.info("MPP_SECRET_KEY not set; skipping MPP middleware")
        return

    try:
        from mpp.methods.tempo import ChargeIntent, tempo
        from mpp.server import Mpp
    except ImportError:
        msg = "pympp not installed; skipping MPP"
        logger.warning(msg)
        status["mpp"]["error"] = msg
        return

    if not settings.mpp_tempo_recipient or not settings.mpp_tempo_currency:
        msg = "MPP tempo recipient/currency not configured"
        logger.warning(msg)
        status["mpp"]["error"] = msg
        return

    try:
        mpp = Mpp.create(
            method=tempo(
                currency=settings.mpp_tempo_currency,
                intents={"charge": ChargeIntent()},
                recipient=settings.mpp_tempo_recipient,
            ),
            secret_key=settings.mpp_secret_key,
        )
    except Exception as exc:
        logger.error("MPP setup failed: %s", exc)
        status["mpp"]["error"] = str(exc)
        return

    app.state.mpp = mpp
    status["mpp"]["configured"] = True
    logger.info("MPP payment middleware configured")


def _configure_x402(
    app: FastAPI,
    settings: Settings,
    status: dict[str, Any],
    *,
    facilitator_override: Any | None = None,
) -> None:
    if not settings.x402_enabled:
        logger.info("x402 disabled (X402_ENABLED=false)")
        return

    pay_to = (settings.x402_evm_address or "").strip()
    if not pay_to:
        msg = "X402_EVM_ADDRESS is not set"
        logger.warning("x402 skipped: %s", msg)
        status["x402"]["error"] = msg
        return

    if not _EVM_ADDRESS_RE.match(pay_to):
        msg = f"Invalid X402_EVM_ADDRESS (expected 0x + 40 hex characters): {pay_to!r}"
        logger.error("x402 skipped: %s", msg)
        status["x402"]["error"] = msg
        return

    try:
        from x402.http import FacilitatorConfig, HTTPFacilitatorClient
        from x402.http.middleware.fastapi import payment_middleware  # noqa: F401
        from x402.http.types import PaymentOption, RouteConfig
        from x402.mechanisms.evm.exact import ExactEvmServerScheme
        from x402.server import x402ResourceServer
    except ImportError as exc:
        msg = (
            "x402[fastapi,evm] package not installed "
            f"(install with: pip install -r backend/requirements-payments.txt): {exc}"
        )
        logger.warning(msg)
        status["x402"]["error"] = msg
        return

    try:
        if facilitator_override is not None:
            facilitator = facilitator_override
        else:
            auth_provider = (
                _build_bearer_auth_provider(settings.x402_facilitator_api_key.strip())
                if settings.x402_facilitator_api_key.strip()
                else None
            )
            facilitator = HTTPFacilitatorClient(
                FacilitatorConfig(
                    url=settings.x402_facilitator_url.strip(),
                    auth_provider=auth_provider,
                )
            )

        server = x402ResourceServer(facilitator)
        server.register(settings.x402_network, ExactEvmServerScheme())

        base_price = _format_usd_price(settings.price_per_conversion_usd)

        def _resolve_dynamic_price(context: Any) -> str:
            req = getattr(context.adapter, "_request", None)
            quote = getattr(req.state, "complexity_quote", None) if req is not None else None
            if isinstance(quote, ComplexityQuote):
                return quote.x402_price
            return base_price

        option_price: Any = (
            _resolve_dynamic_price if settings.x402_dynamic_pricing else base_price
        )

        routes = {
            "POST /api/vectorize": RouteConfig(
                accepts=[
                    PaymentOption(
                        scheme="exact",
                        price=option_price,
                        network=settings.x402_network,
                        pay_to=pay_to,
                    ),
                ],
                description=(
                    "Vectorize an image to fontless SVG "
                    "(dynamic price scales with image complexity)"
                    if settings.x402_dynamic_pricing
                    else "Vectorize an image to fontless SVG"
                ),
                mime_type="application/json",
            ),
        }

        # Validate facilitator capabilities gracefully when sync_facilitator_on_start
        # is enabled so a mismatched network/facilitator logs an actionable hint
        # instead of calling os._exit(1) inside upstream background_init.
        sync_on_start = bool(settings.x402_sync_facilitator_on_start)
        if sync_on_start:
            from x402.http.types import RouteConfigurationError
            from x402.http.x402_http_server import x402HTTPResourceServer
            from x402.schemas.errors import FacilitatorCapabilityError

            probe = x402HTTPResourceServer(server, routes)
            try:
                probe.initialize()
            except (FacilitatorCapabilityError, RouteConfigurationError) as cap_err:
                hint = (
                    f"Facilitator {settings.x402_facilitator_url} does not support "
                    f"scheme=exact on network={settings.x402_network} ({cap_err}). "
                    "Use eip155:84532 with https://x402.org/facilitator for Base Sepolia "
                    "testnet, or set X402_FACILITATOR_URL to a mainnet facilitator."
                )
                logger.error("x402 setup failed: %s", hint)
                status["x402"]["error"] = hint
                return
            except Exception as init_err:
                # Transient network errors stay retryable on the first protected request.
                logger.warning(
                    "x402 facilitator probe failed at startup (will retry on request): %s",
                    init_err,
                )

        app.add_middleware(
            _X402Middleware,
            routes=routes,
            server=server,
            settings=settings,
            sync_facilitator_on_start=sync_on_start,
        )
    except Exception as exc:
        logger.error("x402 setup failed: %s", exc)
        status["x402"]["error"] = str(exc)
        return

    app.state.x402_configured = True
    app.state.x402_server = server
    status["x402"]["configured"] = True
    logger.info(
        "x402 payment middleware configured for POST /api/vectorize "
        "(base_price=%s, dynamic=%s, max_price=%s, network=%s, pay_to=%s, facilitator=%s)",
        base_price,
        settings.x402_dynamic_pricing,
        settings.x402_max_price_usd,
        settings.x402_network,
        pay_to,
        settings.x402_facilitator_url,
    )
