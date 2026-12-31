"""Machine-readable agent API instructions and MPP / x402 discovery helpers."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.config import get_settings
from app.models.schemas import (
    AgentApiDocument,
    AgentApiEndpoint,
    AgentApiPaymentInfo,
    DiscoveryDocument,
    DiscoveryEndpoint,
)
from app.payments.pricing import pricing_tiers_summary

router = APIRouter(tags=["agent"])


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _active_protocols(request: Request) -> list[str]:
    settings = get_settings()
    if not settings.payments_enabled:
        return []
    status = getattr(request.app.state, "payment_status", None)
    if status:
        protocols: list[str] = []
        if status.get("mpp", {}).get("configured"):
            protocols.append("mpp")
        if status.get("x402", {}).get("configured"):
            protocols.append("x402")
        return protocols
    protocols = []
    if settings.mpp_secret_key and settings.mpp_tempo_recipient and settings.mpp_tempo_currency:
        protocols.append("mpp")
    if settings.x402_enabled and settings.x402_evm_address:
        protocols.append("x402")
    return protocols


def build_discovery(request: Request) -> DiscoveryDocument:
    settings = get_settings()
    base = _base_url(request)
    price = settings.price_per_conversion_usd
    protocols = _active_protocols(request)

    return DiscoveryDocument(
        name=settings.app_name,
        version="0.2.0",
        description="High-quality image to fontless SVG conversion for humans and agents.",
        price_per_conversion_usd=price,
        documentation_url=f"{base}/.well-known/agent-api",
        endpoints=[
            DiscoveryEndpoint(
                path="/api/vectorize",
                method="POST",
                price_usd=price if settings.payments_enabled else "0",
                description=(
                    "Vectorize an image to fontless SVG. "
                    "Returns job_id; poll GET /api/jobs/{job_id} until completed."
                ),
            ),
        ],
        payment_protocols=protocols,
    )


def build_agent_api(request: Request) -> AgentApiDocument:
    settings = get_settings()
    base = _base_url(request)
    price = settings.price_per_conversion_usd
    payments_on = settings.payments_enabled
    protocols = _active_protocols(request)

    mpp_info = None
    if payments_on and "mpp" in protocols:
        mpp_info = {
            "method": "tempo",
            "intent": "charge",
            "amount_usd": price,
            "dynamic_pricing": settings.x402_dynamic_pricing,
            "base_price_usd": price,
            "max_price_usd": settings.x402_max_price_usd,
            "pricing_tiers": pricing_tiers_summary(settings),
            "estimate_endpoint": f"{base}/api/estimate",
            "chain_id": settings.mpp_tempo_chain_id,
            "currency": settings.mpp_tempo_currency or None,
            "recipient": settings.mpp_tempo_recipient or None,
            "discovery": f"{base}/.well-known/mpp-discovery",
            "paid_route": "POST /api/vectorize",
            "client_docs": "https://mpp.dev/guides/one-time-payments",
            "headers": {
                "required_response": "WWW-Authenticate",
                "retry_with": "Authorization",
                "confirmation": "Payment-Receipt",
                "complexity_tier": "X-SvgBot-Complexity-Tier",
                "complexity_score": "X-SvgBot-Complexity-Score",
                "quoted_price_usd": "X-SvgBot-Price-USD",
            },
            "steps": [
                f"(Optional) POST {base}/api/estimate with the file to preview complexity tier and exact USD price.",
                f"POST {base}/api/vectorize without payment -> HTTP 402 with WWW-Authenticate: Payment challenge (dynamic amount starting at {price} USD).",
                "Use pympp or a Tempo wallet to sign a Tempo charge credential for the advertised challenge.",
                "Retry the same multipart POST with Authorization: Payment ...; on 200 you receive job_id and Payment-Receipt.",
            ],
        }

    x402_info = None
    if payments_on and "x402" in protocols:
        x402_info = {
            "scheme": "exact",
            "amount_usd": price,
            "dynamic_pricing": settings.x402_dynamic_pricing,
            "base_price_usd": price,
            "max_price_usd": settings.x402_max_price_usd,
            "pricing_tiers": pricing_tiers_summary(settings),
            "estimate_endpoint": f"{base}/api/estimate",
            "network": settings.x402_network,
            "pay_to": settings.x402_evm_address,
            "facilitator": settings.x402_facilitator_url,
            "paid_route": "POST /api/vectorize",
            "client_docs": "https://docs.x402.org",
            "headers": {
                "required_response": "PAYMENT-REQUIRED",
                "retry_with": "PAYMENT-SIGNATURE",
                "confirmation": "PAYMENT-RESPONSE",
                "complexity_tier": "X-SvgBot-Complexity-Tier",
                "complexity_score": "X-SvgBot-Complexity-Score",
                "quoted_price_usd": "X-SvgBot-Price-USD",
            },
            "steps": [
                f"(Optional) POST {base}/api/estimate with the file to preview complexity tier and exact USD price.",
                f"POST {base}/api/vectorize without payment -> HTTP 402 with PAYMENT-REQUIRED (dynamic amount starting at {price} USD, up to {settings.x402_max_price_usd} USD).",
                "Sign a USDC (exact scheme) payment for the advertised amount, network, and pay_to address.",
                "Retry the same multipart POST with PAYMENT-SIGNATURE header containing the signed payload.",
                "On success you receive 200 and job_id; poll GET /api/jobs/{job_id}.",
            ],
        }

    workflow = [
        f"GET {base}/health: confirm API is up and check active payment protocols.",
        f"GET {base}/.well-known/agent-api: read pricing and payment steps.",
    ]
    if payments_on:
        workflow.append(
            f"POST {base}/api/estimate to preview the price. POST {base}/api/vectorize "
            "(multipart) and retry with MPP or x402 for the exact amount in the 402 challenge."
        )
    else:
        workflow.append(
            f"POST {base}/api/vectorize (multipart): no payment required when PAYMENTS_ENABLED=false."
        )
    workflow.extend(
        [
            f"Poll GET {base}/api/jobs/{{job_id}} every 1-2s until status is completed or failed.",
            f"GET {base}/api/jobs/{{job_id}}/svg: download SVG attachment.",
        ]
    )

    return AgentApiDocument(
        service=settings.app_name,
        version="0.2.0",
        description="Image to fontless SVG for autonomous agents (pure math/CV + VTracer).",
        base_url=base,
        payment=AgentApiPaymentInfo(
            enabled=payments_on,
            price_usd=price,
            protocols=protocols,
            mpp_discovery_url=f"{base}/.well-known/mpp-discovery",
            agent_instructions_url=f"{base}/.well-known/agent-api",
            mpp=mpp_info,
            x402=x402_info,
        ),
        endpoints=[
            AgentApiEndpoint(
                method="GET",
                path="/health",
                price_usd="0",
                payment_required=False,
                description="Liveness, payment readiness, and engine availability.",
            ),
            AgentApiEndpoint(
                method="GET",
                path="/.well-known/mpp-discovery",
                price_usd="0",
                payment_required=False,
                description="MPP/x402 discovery document with per-conversion pricing.",
            ),
            AgentApiEndpoint(
                method="GET",
                path="/.well-known/agent-api",
                price_usd="0",
                payment_required=False,
                description="Full agent workflow and payment instructions.",
            ),
            AgentApiEndpoint(
                method="POST",
                path="/api/estimate",
                price_usd="0",
                payment_required=False,
                description=(
                    "Free complexity estimator. Send the same file/quality fields as "
                    "/api/vectorize to preview tier, score, and exact x402 or MPP USD price."
                ),
            ),
            AgentApiEndpoint(
                method="POST",
                path="/api/vectorize",
                price_usd=price if payments_on else "0",
                payment_required=payments_on,
                description=(
                    "Start conversion. Multipart fields: file (or image_url), quality (standard|high), "
                    "engine (auto|vtracer|vtracer_smooth|vtracer_mono, default auto), "
                    "fontless (true|false). Dynamic x402 and MPP pricing scales from base price by file complexity. "
                    "Returns { job_id }."
                ),
            ),
            AgentApiEndpoint(
                method="GET",
                path="/api/jobs/{job_id}",
                price_usd="0",
                payment_required=False,
                description="Job status; includes result.svg when completed.",
            ),
            AgentApiEndpoint(
                method="GET",
                path="/api/jobs/{job_id}/svg",
                price_usd="0",
                payment_required=False,
                description="Download completed SVG (image/svg+xml).",
            ),
        ],
        workflow=workflow,
    )


@router.get("/.well-known/mpp-discovery", response_model=DiscoveryDocument)
async def mpp_discovery(request: Request):
    return build_discovery(request)


@router.get("/.well-known/agent-api", response_model=AgentApiDocument)
async def agent_api(request: Request):
    return build_agent_api(request)
