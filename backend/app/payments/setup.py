"""Wire x402 (USDC and AWS Billing) and MPP payment middleware when enabled.

Supports running x402 alone, MPP alone, or both protocols simultaneously on
``POST /api/vectorize`` with shared deterministic complexity-based pricing,
optional Coinbase CDP mainnet JWT auth, and an opt-in rate-limited free tier
for browser users on the web UI.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, get_args
from urllib.parse import urlparse

import anyio
from fastapi import FastAPI, Request
from fiat_extension_x402 import AgenticCommerceError
from redis import RedisError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from app.api.deps import parse_form_bool
from app.config import EngineChoice, QualityTier, Settings, get_settings
from app.models.schemas import JobCreateResponse
from app.payments.aws_billing import (
    AwsBilling,
    decode_header,
    encode_header,
    is_aws_payment,
    request_reference,
)
from app.payments.pricing import (
    ComplexityQuote,
    estimate_complexity,
    pricing_tiers_summary,
)
from app.services.preprocess import ImageTooLargeError, validate_image_limits

logger = logging.getLogger(__name__)

_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_VECTORIZE_PATH = "/api/vectorize"
_TESTNET_FACILITATOR_URL = "https://x402.org/facilitator"
_CDP_MAINNET_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"


def _make_replay_receive(body: bytes):
    sent = False

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    return _receive


@dataclass(frozen=True)
class _Inputs:
    data: bytes | None = None
    url: str = ""
    quality: str = "standard"
    engine: str = "auto"
    fontless: bool = True
    too_large: bool = False

    def validate_for_billing(self, settings: Settings) -> Response | None:
        """Reject invalid conversions before the buyer gets a payable AWS quote."""
        if self.too_large or (self.data and len(self.data) > settings.max_upload_bytes):
            return JSONResponse({"detail": "File too large"}, status_code=413)
        if self.quality not in get_args(QualityTier) or self.engine not in get_args(EngineChoice):
            return JSONResponse({"detail": "Invalid conversion options"}, status_code=422)
        try:
            if self.data is not None:
                validate_image_limits(self.data, settings)
            else:
                url = urlparse(self.url)
                if url.scheme not in ("http", "https") or not url.hostname:
                    return JSONResponse({"detail": "Provide a file or image_url"}, status_code=400)
        except ImageTooLargeError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=413)
        except (OSError, ValueError):
            return JSONResponse({"detail": "Invalid image"}, status_code=400)
        return None


async def _extract_vectorize_inputs(
    request: Request,
    *,
    max_bytes: int,
) -> _Inputs:
    """Read and parse multipart/form-data from ``request`` without consuming downstream body.

    Starlette's ``BaseHTTPMiddleware`` wraps ``request`` in ``_CachedRequest``,
    so awaiting ``request.body()`` caches the bytes and replays them intact to
    the downstream FastAPI endpoint.
    """
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes + (1024 * 1024):
                return _Inputs(too_large=True)
        except ValueError:
            pass

    body = await request.body()
    if len(body) > max_bytes + (1024 * 1024):
        return _Inputs(too_large=True)

    content_type = (request.headers.get("content-type") or "").lower()
    if (
        "multipart/form-data" not in content_type
        and "application/x-www-form-urlencoded" not in content_type
    ):
        return _Inputs()

    tmp_request = Request(request.scope, receive=_make_replay_receive(body))
    try:
        async with tmp_request.form() as form:
            image_bytes: bytes | None = None
            upload = form.get("file")
            if upload is not None and getattr(upload, "filename", None):
                image_bytes = await upload.read()
            return _Inputs(
                data=image_bytes,
                url=str(form.get("image_url", "")).strip(),
                quality=str(form.get("quality", "standard")),
                engine=str(form.get("engine", "auto")),
                fontless=parse_form_bool(form.get("fontless", "true")),
            )
    except Exception as exc:  # noqa: BLE001 - malformed multipart falls back to route validation
        logger.debug("Payment pricing pre-parse skipped (%s)", type(exc).__name__)
        return _Inputs()


def _has_x402_credential(request: Request) -> bool:
    return bool(
        (request.headers.get("payment-signature") or "").strip()
        or (request.headers.get("x-payment") or "").strip()
    )


def _has_mpp_credential(request: Request) -> bool:
    for header_name in ("authorization", "payment-authorization"):
        val = (request.headers.get(header_name) or "").strip()
        if val.lower().startswith("payment "):
            return True
    return False


def _origin_from_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        first = xff.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class _WebUiRateLimiter:
    """Thread-safe per-IP sliding-window limiter for the optional free web UI tier."""

    def __init__(self, *, max_per_hour: int, window_seconds: float = 3600.0) -> None:
        self._max = max(0, int(max_per_hour))
        self._window = float(window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def consume(self, key: str) -> tuple[bool, int]:
        if self._max <= 0:
            return False, 0
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._max:
                return False, 0
            dq.append(now)
            return True, self._max - len(dq)


def _is_allowed_web_ui_origin(request: Request, settings: Settings) -> bool:
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    if not origin:
        referer = (request.headers.get("referer") or "").strip()
        origin = _origin_from_url(referer)
    if not origin:
        return False

    # Same-origin deployments (e.g. single-App svg.bot + svg.bot/api) always match.
    req_origin = _origin_from_url(str(request.url))
    if req_origin and origin == req_origin:
        return True

    raw = (settings.web_ui_allowed_origins or "").strip() or (
        settings.cors_origins or ""
    ).strip()
    allowed = {
        o.strip().rstrip("/").lower()
        for o in raw.split(",")
        if o.strip() and o.strip() != "*"
    }
    return origin in allowed


def _mpp_request_from_starlette(request: Request):
    from mpp.server import Request as MppRequest

    return MppRequest(
        method=request.method,
        url=str(request.url),
        headers=dict(request.headers.items()),
    )


def _mpp_response_to_starlette(mpp_resp: Any) -> Response:
    from mpp.server.decorator import to_framework_response

    return to_framework_response(mpp_resp)


class _PaymentMiddleware(BaseHTTPMiddleware):
    """Unified payment middleware coordinating x402, MPP, complexity pricing, and free web UI."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Settings,
        x402_routes: Any | None = None,
        x402_server: Any | None = None,
        sync_facilitator_on_start: bool = True,
        mpp_engine: Any | None = None,
        aws_billing: AwsBilling | None = None,
    ) -> None:
        super().__init__(app)
        self._settings = settings
        self._mpp = mpp_engine
        self._aws = aws_billing
        self._x402_middleware = None
        self._web_ui_limiter = (
            _WebUiRateLimiter(max_per_hour=settings.web_ui_free_rate_limit_per_hour)
            if settings.payments_free_web_ui
            else None
        )
        if x402_routes is not None and x402_server is not None:
            from x402.http.middleware.fastapi import payment_middleware

            self._x402_middleware = payment_middleware(
                routes=x402_routes,
                server=x402_server,
                sync_facilitator_on_start=sync_facilitator_on_start,
            )

    async def _run_mpp_charge(self, request: Request, price_usd: str) -> Any:
        assert self._mpp is not None
        mpp_req = _mpp_request_from_starlette(request)
        handler = self._mpp.charge(amount=price_usd)
        return await handler(mpp_req)

    async def dispatch(self, request: Request, call_next):
        if (
            request.method.upper() != "POST"
            or request.url.path != _VECTORIZE_PATH
        ):
            return await call_next(request)

        inputs = await _extract_vectorize_inputs(
            request, max_bytes=self._settings.max_upload_bytes
        )
        has_x402 = _has_x402_credential(request)
        has_mpp = _has_mpp_credential(request)
        payment = decode_header(
            request.headers.get("payment-signature") or request.headers.get("x-payment", "")
        )
        aws_retry = is_aws_payment(payment)
        if aws_retry and (self._aws is None or has_mpp):
            return JSONResponse({"detail": "Invalid payment method"}, status_code=402)
        use_aws = self._aws is not None and (aws_retry or not (has_x402 or has_mpp))
        # Coinbase's validator probes with an empty POST. Return the EVM challenge
        # without issuing an AWS purchase quote for a nonexistent conversion.
        if (
            use_aws
            and not aws_retry
            and self._x402_middleware is not None
            and not inputs.too_large
            and not await request.body()
        ):
            use_aws = False
        if use_aws:
            error = await anyio.to_thread.run_sync(inputs.validate_for_billing, self._settings)
            if error is not None:
                return error
        # Offload PIL/OpenCV thumbnail analysis off the main asyncio event loop.
        quote: ComplexityQuote = await anyio.to_thread.run_sync(
            lambda: estimate_complexity(
                inputs.data,
                quality=inputs.quality,
                has_image_url=bool(inputs.url),
                settings=self._settings,
            )
        )
        request.state.complexity_quote = quote

        # Optional rate-limited free tier for browser users on the official web UI.
        free_remaining: int | None = None
        if (
            self._web_ui_limiter is not None
            and not has_x402
            and not has_mpp
            and (request.headers.get("x-svgbot-client") or "").strip().lower() == "web-ui"
            and _is_allowed_web_ui_origin(request, self._settings)
        ):
            allowed, remaining = self._web_ui_limiter.consume(_client_ip(request))
            if allowed:
                request.state.payment_verified_protocol = "web_ui_free"
                free_remaining = remaining
                response = await call_next(request)
                response.headers["X-SvgBot-WebUI-Free-Remaining"] = str(free_remaining)
                return self._attach_quote_headers(response, quote)

        # Route by credential when the client explicitly chose a protocol.
        if use_aws:
            response = await self._handle_aws(request, call_next, quote, inputs, payment)
        elif has_mpp and self._mpp is not None:
            response = await self._handle_mpp(request, call_next, quote)
        elif has_x402 and self._x402_middleware is not None:
            response = await self._x402_middleware(request, call_next)
        elif self._x402_middleware is not None:
            # Unpaid request with x402 enabled: issue x402 402 challenge and,
            # when MPP is also enabled, append MPP's WWW-Authenticate challenge
            # onto the same 402 response so either type of agent can pay.
            response = await self._x402_middleware(request, call_next)
            if response.status_code == 402 and self._mpp is not None:
                await self._append_mpp_challenge(request, response, quote)
        elif self._mpp is not None:
            response = await self._handle_mpp(request, call_next, quote)
        else:
            response = JSONResponse({"detail": "Payment required"}, status_code=402)

        return self._attach_quote_headers(response, quote)

    async def _handle_aws(
        self, request: Request, call_next, quote: ComplexityQuote, inputs: _Inputs, payment: dict
    ) -> Response:
        """Never forward AWS credentials to an external USDC facilitator."""
        assert self._aws is not None
        aws = self._aws
        reference = await anyio.to_thread.run_sync(
            request_reference,
            inputs.data, inputs.url, inputs.quality, inputs.engine, inputs.fontless
        )
        payment_id = None
        try:
            current = aws.requirements(quote.price_usd, reference)
            if payment:
                payment_id = await anyio.to_thread.run_sync(
                    aws.verify, payment, current, request.headers.get("dpop", "")
                )
            else:
                # Don't ask a buyer to pay when we cannot record the purchase.
                await anyio.to_thread.run_sync(aws.store.ping)
        except (AgenticCommerceError, RedisError, OSError) as exc:
            logger.warning("AWS Billing unavailable (%s)", type(exc).__name__)
            if payment or not (self._x402_middleware or self._mpp):
                return JSONResponse({"detail": "AWS Billing unavailable"}, status_code=503)
            current = None

        if payment:
            if not payment_id:
                return JSONResponse({"detail": "Invalid or used AWS payment"}, status_code=402)
            request.state.payment_verified_protocol = "aws_billing"
            response = await call_next(request)
            if response.status_code == 503 and response.headers.get("Retry-After"):
                # The queue rejected the job. The buyer can retry this token.
                try:
                    await anyio.to_thread.run_sync(aws.release_unqueued, payment_id)
                except (RedisError, OSError):
                    logger.error("Unable to release unqueued AWS payment")
            elif response.status_code < 300:
                response.headers["PAYMENT-RESPONSE"] = encode_header(
                    {"success": True, "network": "aws:base", "transaction": payment_id}
                )
            return response

        # Merge both x402 options into one v2 challenge. Keep USDC first for
        # existing clients and retain Tempo's separate authentication header.
        if self._x402_middleware:
            response = await self._x402_middleware(request, call_next)
        else:
            response = JSONResponse({"detail": "Payment required"}, status_code=402)
        if response.status_code == 402:
            if current:
                challenge = decode_header(response.headers.get("PAYMENT-REQUIRED", ""))
                challenge["x402Version"] = 2
                # Keep the x402 listing metadata alongside the canonical AWS URL.
                challenge.setdefault("resource", {}).update(
                    url=aws.endpoint, mimeType="application/json"
                )
                challenge.setdefault("accepts", []).append(current)
                response.headers["PAYMENT-REQUIRED"] = encode_header(challenge)
                response.headers["Cache-Control"] = "no-store"
            if self._mpp:
                await self._append_mpp_challenge(request, response, quote)
        return response

    async def _handle_mpp(
        self, request: Request, call_next, quote: ComplexityQuote
    ) -> Response:
        try:
            result = await self._run_mpp_charge(request, quote.price_usd)
        except Exception as exc:
            logger.warning("MPP charge verification failed: %s", exc)
            return Response(
                content=f'{{"detail":"MPP payment verification failed: {exc}"}}',
                status_code=402,
                media_type="application/json",
            )

        if getattr(result, "status", 402) != 200:
            challenge = getattr(result, "challenge", None)
            if challenge is not None:
                return _mpp_response_to_starlette(challenge)
            return Response(
                content='{"detail":"Payment required"}',
                status_code=402,
                media_type="application/json",
            )

        mgmt_resp = getattr(result, "response", None)
        if mgmt_resp is not None:
            return _mpp_response_to_starlette(mgmt_resp)

        request.state.payment_verified_protocol = "mpp"
        request.state.mpp_result = result
        response = await call_next(request)
        if response.status_code < 400 and hasattr(result, "with_receipt"):
            result.with_receipt(response)
        return response

    async def _append_mpp_challenge(
        self, request: Request, response: Response, quote: ComplexityQuote
    ) -> None:
        try:
            mpp_res = await self._run_mpp_charge(request, quote.price_usd)
            challenge = getattr(mpp_res, "challenge", None)
            if challenge is None:
                return
            for name, value in challenge.headers.multi_items():
                if name.lower() == "www-authenticate":
                    response.headers.append("WWW-Authenticate", value)
        except Exception as exc:
            logger.debug("Skipping dual MPP challenge header (%s)", exc)

    @staticmethod
    def _attach_quote_headers(response: Response, quote: ComplexityQuote) -> Response:
        response.headers["X-SvgBot-Complexity-Tier"] = quote.tier
        response.headers["X-SvgBot-Complexity-Score"] = f"{quote.score:.3f}"
        response.headers["X-SvgBot-Price-USD"] = quote.price_usd
        return response


def _format_usd_price(raw_price: str) -> str:
    cleaned = str(raw_price).strip()
    if not cleaned:
        return "$0.01"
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


def _build_cdp_auth_provider(
    *,
    api_key_id: str,
    api_key_secret: str,
    facilitator_url: str,
    jwt_generator: Any | None = None,
):
    """Build an x402 AuthProvider that mints per-endpoint Coinbase CDP JWTs.

    Requires ``cdp-sdk`` (``pip install cdp-sdk``) unless a custom
    ``jwt_generator`` callable is provided (e.g. in tests).
    """
    from x402.http import CreateHeadersAuthProvider

    if jwt_generator is None:
        try:
            from cdp.auth.utils.jwt import JwtOptions, generate_jwt
        except ImportError as exc:
            raise RuntimeError(
                "X402_CDP_API_KEY_ID / X402_CDP_API_KEY_SECRET set, but cdp-sdk is not "
                "installed (install with: pip install cdp-sdk)"
            ) from exc

        def _default_gen(method: str, host: str, path: str) -> str:
            return generate_jwt(
                JwtOptions(
                    api_key_id=api_key_id,
                    api_key_secret=api_key_secret,
                    request_method=method,
                    request_host=host,
                    request_path=path,
                )
            )

        jwt_generator = _default_gen

    parsed = urlparse(facilitator_url)
    host = parsed.netloc or "api.cdp.coinbase.com"
    base_path = parsed.path.rstrip("/") or "/platform/v2/x402"

    def _create_headers() -> dict[str, dict[str, str]]:
        return {
            "verify": {
                "Authorization": f"Bearer {jwt_generator('POST', host, f'{base_path}/verify')}"
            },
            "settle": {
                "Authorization": f"Bearer {jwt_generator('POST', host, f'{base_path}/settle')}"
            },
            "supported": {
                "Authorization": f"Bearer {jwt_generator('GET', host, f'{base_path}/supported')}"
            },
            "bazaar": {
                "Authorization": f"Bearer {jwt_generator('GET', host, f'{base_path}/discovery/resources')}"
            },
        }

    return CreateHeadersAuthProvider(_create_headers)


def configure_payments(
    app: FastAPI,
    *,
    settings: Settings | None = None,
    x402_facilitator: Any | None = None,
    mpp_override: Any | None = None,
    cdp_jwt_generator: Any | None = None,
) -> dict[str, Any]:
    """Attach configured payment processors to `app` and return status metadata."""
    settings = settings or get_settings()
    cdp_configured = bool(
        settings.x402_cdp_api_key_id.strip() and settings.x402_cdp_api_key_secret.strip()
    )
    effective_facilitator_url = settings.x402_facilitator_url.strip()
    if cdp_configured and effective_facilitator_url == _TESTNET_FACILITATOR_URL:
        effective_facilitator_url = _CDP_MAINNET_FACILITATOR_URL

    status: dict[str, Any] = {
        "enabled": bool(settings.payments_enabled),
        "free_web_ui": bool(settings.payments_free_web_ui),
        "aws_billing": {
            "enabled": settings.aws_billing_enabled,
            "configured": False,
            "network": "aws:base",
            "error": None,
        },
        "mpp": {
            "configured": False,
            "recipient": settings.mpp_tempo_recipient or None,
            "currency": settings.mpp_tempo_currency or None,
            "chain_id": settings.mpp_tempo_chain_id,
            "dynamic_pricing": bool(settings.x402_dynamic_pricing),
            "error": None,
        },
        "x402": {
            "enabled": bool(settings.x402_enabled),
            "configured": False,
            "network": settings.x402_network,
            "pay_to": settings.x402_evm_address or None,
            "facilitator_url": effective_facilitator_url,
            "auth_mode": (
                "cdp_jwt"
                if cdp_configured
                else ("bearer" if settings.x402_facilitator_api_key.strip() else "none")
            ),
            "dynamic_pricing": bool(settings.x402_dynamic_pricing),
            "base_price_usd": settings.price_per_conversion_usd,
            "max_price_usd": settings.x402_max_price_usd,
            "pricing_tiers": pricing_tiers_summary(settings),
            "error": None,
        },
    }
    app.state.x402_configured = False
    app.state.aws_billing = None
    app.state.mpp = None
    app.state.payment_status = status

    if not settings.payments_enabled:
        if settings.x402_enabled or settings.mpp_secret_key or settings.aws_billing_enabled:
            logger.warning(
                "Payment protocol configured but PAYMENTS_ENABLED=false; "
                "set PAYMENTS_ENABLED=true to enforce payments"
            )
        else:
            logger.info("Payments disabled (PAYMENTS_ENABLED=false)")
        return status

    mpp_engine = _configure_mpp(
        app, settings, status, mpp_override=mpp_override
    )
    x402_pair = _configure_x402(
        app,
        settings,
        status,
        facilitator_url=effective_facilitator_url,
        facilitator_override=x402_facilitator,
        cdp_jwt_generator=cdp_jwt_generator,
    )

    if settings.aws_billing_enabled:
        try:
            app.state.aws_billing = AwsBilling(settings)
            status["aws_billing"].update(
                configured=True, product_id=settings.aws_billing_product_id,
                endpoint=settings.aws_billing_endpoint,
            )
        except (AgenticCommerceError, RedisError, ValueError, TypeError, OSError) as exc:
            # The exception could include key material or store credentials.
            logger.error("AWS Billing setup failed (%s)", type(exc).__name__)
            status["aws_billing"]["error"] = "Check AWS_BILLING_* settings"

    if x402_pair is not None or mpp_engine is not None or app.state.aws_billing:
        x402_routes, x402_server = x402_pair if x402_pair is not None else (None, None)
        app.add_middleware(
            _PaymentMiddleware,
            settings=settings,
            x402_routes=x402_routes,
            x402_server=x402_server,
            sync_facilitator_on_start=bool(settings.x402_sync_facilitator_on_start),
            mpp_engine=mpp_engine,
            aws_billing=app.state.aws_billing,
        )

    app.state.payment_status = status
    return status


def _configure_mpp(
    app: FastAPI,
    settings: Settings,
    status: dict[str, Any],
    *,
    mpp_override: Any | None = None,
) -> Any | None:
    if mpp_override is not None:
        app.state.mpp = mpp_override
        status["mpp"]["configured"] = True
        logger.info("MPP payment processor configured (override)")
        return mpp_override

    secret = (settings.mpp_secret_key or "").strip()
    if not secret:
        logger.info("MPP_SECRET_KEY not set; skipping MPP")
        return None

    recipient = (settings.mpp_tempo_recipient or "").strip()
    currency = (settings.mpp_tempo_currency or "").strip()
    if not recipient:
        msg = "MPP_TEMPO_RECIPIENT is not set"
        logger.warning("MPP skipped: %s", msg)
        status["mpp"]["error"] = msg
        return None

    if not _EVM_ADDRESS_RE.match(recipient):
        msg = f"Invalid MPP_TEMPO_RECIPIENT (expected 0x + 40 hex characters): {recipient!r}"
        logger.error("MPP skipped: %s", msg)
        status["mpp"]["error"] = msg
        return None

    if currency and not _EVM_ADDRESS_RE.match(currency):
        msg = f"Invalid MPP_TEMPO_CURRENCY (expected 0x + 40 hex characters): {currency!r}"
        logger.error("MPP skipped: %s", msg)
        status["mpp"]["error"] = msg
        return None

    try:
        from mpp import MemoryStore
        from mpp.methods.tempo import server as tempo
        from mpp.server import Mpp
    except ImportError as exc:
        msg = f"pympp>=0.35.0 not installed (pip install -r backend/requirements-payments.txt): {exc}"
        logger.warning(msg)
        status["mpp"]["error"] = msg
        return None

    try:
        charge_kwargs: dict[str, Any] = {
            "recipient": recipient,
            "chain_id": settings.mpp_tempo_chain_id,
        }
        if currency:
            charge_kwargs["currencies"] = [currency]
        if settings.mpp_tempo_rpc_url.strip():
            charge_kwargs["rpc_url"] = settings.mpp_tempo_rpc_url.strip()

        mpp_kwargs: dict[str, Any] = {
            "methods": tempo.charge(**charge_kwargs),
            "secret_key": secret,
            "store": MemoryStore(),
        }
        if settings.mpp_realm.strip():
            mpp_kwargs["realm"] = settings.mpp_realm.strip()

        mpp_engine = Mpp(**mpp_kwargs)
    except Exception as exc:
        logger.error("MPP setup failed: %s", exc)
        status["mpp"]["error"] = str(exc)
        return None

    app.state.mpp = mpp_engine
    status["mpp"]["configured"] = True
    logger.info(
        "MPP (Tempo charge) configured for POST /api/vectorize "
        "(recipient=%s, chain_id=%d, dynamic=%s)",
        recipient,
        settings.mpp_tempo_chain_id,
        settings.x402_dynamic_pricing,
    )
    return mpp_engine


def _vectorize_discovery() -> dict[str, Any]:
    """Describe the paid form using a public example, never a buyer's input."""
    from x402.extensions.bazaar import OutputConfig, declare_discovery_extension

    return declare_discovery_extension(
        body_type="form-data",
        input={
            "image_url": "https://svg.bot/assets/fox.png",
            "quality": "standard",
            "engine": "auto",
            "fontless": "true",
        },
        input_schema={
            "type": "object",
            "anyOf": [{"required": ["image_url"]}, {"required": ["file"]}],
            "properties": {
                "image_url": {
                    "type": "string",
                    "format": "uri",
                    "description": "Public HTTP or HTTPS image URL.",
                },
                "file": {
                    "type": "string",
                    "format": "binary",
                    "description": "Multipart image upload. Takes precedence over image_url.",
                },
                "quality": {
                    "type": "string",
                    "enum": list(get_args(QualityTier)),
                    "default": "standard",
                },
                "engine": {
                    "type": "string",
                    "enum": list(get_args(EngineChoice)),
                    "default": "auto",
                },
                "fontless": {"type": "string", "enum": ["true", "false"], "default": "true"},
            },
        },
        output=OutputConfig(
            example={"job_id": "2ac609af-1da5-475f-a322-efa6230bb827"},
            schema=JobCreateResponse.model_json_schema(),
        ),
    )


def _configure_x402(
    app: FastAPI,
    settings: Settings,
    status: dict[str, Any],
    *,
    facilitator_url: str,
    facilitator_override: Any | None = None,
    cdp_jwt_generator: Any | None = None,
) -> tuple[Any, Any] | None:
    if not settings.x402_enabled:
        logger.info("x402 disabled (X402_ENABLED=false)")
        return None

    pay_to = (settings.x402_evm_address or "").strip()
    if not pay_to:
        msg = "X402_EVM_ADDRESS is not set"
        logger.warning("x402 skipped: %s", msg)
        status["x402"]["error"] = msg
        return None

    if not _EVM_ADDRESS_RE.match(pay_to):
        msg = f"Invalid X402_EVM_ADDRESS (expected 0x + 40 hex characters): {pay_to!r}"
        logger.error("x402 skipped: %s", msg)
        status["x402"]["error"] = msg
        return None

    try:
        from x402.extensions.bazaar import bazaar_resource_server_extension
        from x402.http import FacilitatorConfig, HTTPFacilitatorClient
        from x402.http.middleware.fastapi import payment_middleware  # noqa: F401
        from x402.http.types import PaymentOption, RouteConfig
        from x402.mechanisms.evm.exact import ExactEvmServerScheme
        from x402.server import x402ResourceServer
    except ImportError as exc:
        msg = (
            "x402[fastapi,evm,extensions] dependencies missing "
            f"(install with: pip install -r backend/requirements.txt): {exc}"
        )
        logger.warning(msg)
        status["x402"]["error"] = msg
        return None

    try:
        if facilitator_override is not None:
            facilitator = facilitator_override
        else:
            cdp_id = settings.x402_cdp_api_key_id.strip()
            cdp_secret = settings.x402_cdp_api_key_secret.strip()
            if cdp_id and cdp_secret:
                auth_provider = _build_cdp_auth_provider(
                    api_key_id=cdp_id,
                    api_key_secret=cdp_secret,
                    facilitator_url=facilitator_url,
                    jwt_generator=cdp_jwt_generator,
                )
            elif settings.x402_facilitator_api_key.strip():
                auth_provider = _build_bearer_auth_provider(
                    settings.x402_facilitator_api_key.strip()
                )
            else:
                auth_provider = None

            facilitator = HTTPFacilitatorClient(
                FacilitatorConfig(
                    url=facilitator_url,
                    auth_provider=auth_provider,
                )
            )

        server = x402ResourceServer(facilitator)
        server.register(settings.x402_network, ExactEvmServerScheme())
        server.register_extension(bazaar_resource_server_extension)

        base_price = _format_usd_price(settings.price_per_conversion_usd)
        tiers = status["x402"]["pricing_tiers"]
        price_description = (
            f"${tiers[0]['price_usd']} to ${tiers[-1]['price_usd']} per conversion "
            "based on image complexity and quality."
            if tiers[0]["price_usd"] != tiers[-1]["price_usd"]
            else f"{base_price} per conversion."
        )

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
                service_name="SvgBot",
                icon_url="https://svg.bot/assets/SvgBot.png",
                tags=["svg", "vectorization", "image-processing"],
                description=(
                    "SvgBot converts raster logos, icons and illustrations to scalable SVG "
                    "from an image upload or public URL. Returns a job ID for status at "
                    "GET /api/jobs/{job_id} and SVG download at GET /api/jobs/{job_id}/svg. "
                    f"{price_description}"
                ),
                mime_type="application/json",
                extensions=_vectorize_discovery(),
            ),
        }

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
                    f"Facilitator {facilitator_url} does not support "
                    f"scheme=exact on network={settings.x402_network} ({cap_err}). "
                    "Use eip155:84532 with https://x402.org/facilitator for Base Sepolia "
                    "testnet, or set X402_FACILITATOR_URL (or X402_CDP_API_KEY_ID/SECRET) "
                    "for Base mainnet."
                )
                logger.error("x402 setup failed: %s", hint)
                status["x402"]["error"] = hint
                return None
            except Exception as init_err:
                logger.warning(
                    "x402 facilitator probe failed at startup (will retry on request): %s",
                    init_err,
                )
    except Exception as exc:
        logger.error("x402 setup failed: %s", exc)
        status["x402"]["error"] = str(exc)
        return None

    app.state.x402_configured = True
    app.state.x402_server = server
    status["x402"]["configured"] = True
    logger.info(
        "x402 payment processor configured for POST /api/vectorize "
        "(base_price=%s, dynamic=%s, max_price=%s, network=%s, pay_to=%s, facilitator=%s, auth=%s)",
        base_price,
        settings.x402_dynamic_pricing,
        settings.x402_max_price_usd,
        settings.x402_network,
        pay_to,
        facilitator_url,
        status["x402"]["auth_mode"],
    )
    return routes, server
