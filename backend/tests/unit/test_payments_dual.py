"""Tests for dual x402 + MPP coexistence, dynamic MPP pricing, CDP auth, and free web UI tier."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app.api.discovery import router as discovery_router
from app.api.jobs import router as jobs_router
from app.config import Settings
from app.main import PublicHTTPSMiddleware
from app.payments.setup import _build_cdp_auth_provider, configure_payments
from tests.unit.test_x402 import (
    TEST_EVM_ADDRESS,
    TEST_NETWORK,
    _FakeFacilitator,
    _make_complex_photo_png,
    _make_signed_header,
)

TEST_MPP_SECRET = "s" * 64
TEST_MPP_RECIPIENT = "0x3333333333333333333333333333333333333333"
TEST_MPP_CURRENCY = "0x20c0000000000000000000000000000000000000"


@dataclass
class _FakeMppResult:
    status: int
    challenge: Any = None
    response: Any = None
    receipt_value: str = "fake-mpp-receipt"

    def with_receipt(self, resp: Any) -> Any:
        resp.headers["Payment-Receipt"] = self.receipt_value
        return resp


class _FakeMppEngine:
    """In-memory MPP engine recording requested dynamic amounts and verifying credentials."""

    def __init__(self, *, accept_token: str = "valid-mpp-cred") -> None:
        self.accept_token = accept_token
        self.amounts_seen: list[str] = []
        self.verify_calls = 0

    def charge(self, *, amount: str):
        self.amounts_seen.append(amount)

        async def _handler(mpp_req: Any):
            from mpp.server.http import Response as MppResponse

            auth = (mpp_req.headers.get("authorization") or "").strip()
            if auth == f"Payment {self.accept_token}":
                self.verify_calls += 1
                return _FakeMppResult(status=200, receipt_value=f"receipt:{amount}")

            challenge_hdr = (
                f'Payment id="test-id", realm="svg.bot", method="tempo", '
                f'intent="charge", amount="{amount}"'
            )
            return _FakeMppResult(
                status=402,
                challenge=MppResponse(
                    402,
                    headers={"WWW-Authenticate": challenge_hdr},
                    body='{"title":"Payment Required"}',
                ),
            )

        return _handler


def _build_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: Settings,
    x402_facilitator: Any | None = None,
    mpp_override: Any | None = None,
    cdp_jwt_generator: Any | None = None,
) -> tuple[FastAPI, dict[str, Any]]:
    monkeypatch.setattr("app.api.deps.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.discovery.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.agent_docs.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.jobs.get_settings", lambda: settings)
    monkeypatch.setattr(
        "app.services.jobs.create_job", lambda *args, **kwargs: "test-job-id"
    )

    test_app = FastAPI()
    status = configure_payments(
        test_app,
        settings=settings,
        x402_facilitator=x402_facilitator,
        mpp_override=mpp_override,
        cdp_jwt_generator=cdp_jwt_generator,
    )
    test_app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://svg.bot"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "PAYMENT-REQUIRED",
            "PAYMENT-RESPONSE",
            "X-PAYMENT-RESPONSE",
            "WWW-Authenticate",
            "Payment-Receipt",
            "X-SvgBot-Complexity-Tier",
            "X-SvgBot-Complexity-Score",
            "X-SvgBot-Price-USD",
            "X-SvgBot-WebUI-Free-Remaining",
        ],
    )
    test_app.include_router(discovery_router)
    test_app.include_router(jobs_router)
    return test_app, status


@pytest.mark.parametrize("dynamic", [True, False])
def test_mpp_openapi_matches_tempo_charge(monkeypatch, dynamic):
    from mpp import discovery

    settings = Settings(
        payments_enabled=True,
        price_per_conversion_usd="0.015",
        x402_dynamic_pricing=dynamic,
        mpp_secret_key=TEST_MPP_SECRET,
        mpp_tempo_recipient=TEST_MPP_RECIPIENT,
        mpp_tempo_currency=TEST_MPP_CURRENCY,
    )
    app, _ = _build_app(monkeypatch, settings=settings)
    client = TestClient(app)
    response = client.get("/openapi.json")
    assert TEST_MPP_SECRET not in response.text
    document = response.json()
    assert not discovery.validate(document)
    listing = client.get("/.well-known/mpp-discovery").json()
    assert document["info"]["description"] == listing["description"]
    assert document["x-service-info"]["docs"]["homepage"] == "https://svg.bot"
    assert document == client.get("/openapi.json").json()
    operation = document["paths"]["/api/vectorize"]["post"]
    assert "multipart/form-data" in operation["requestBody"]["content"]
    assert "application/json" in operation["responses"]["200"]["content"]
    assert "WWW-Authenticate" in operation["responses"]["402"]["headers"]
    assert "x-payment-info" not in document["paths"]["/api/estimate"]["post"]
    (offer,) = operation["x-payment-info"]["offers"]
    assert offer["method"] == "tempo"
    assert offer["intent"] == "charge"
    assert offer["currency"].lower() == TEST_MPP_CURRENCY.lower()
    assert offer["recipient"].lower() == TEST_MPP_RECIPIENT.lower()
    assert offer["amount"] == (None if dynamic else "15000")
    assert "$0.015" in offer["description"]


def test_no_mpp_openapi_offer_without_configured_processor(monkeypatch):
    app, _ = _build_app(monkeypatch, settings=Settings(payments_enabled=False))
    document = TestClient(app).get("/openapi.json").json()
    assert "x-payment-info" not in document["paths"]["/api/vectorize"]["post"]
    assert "x-service-info" not in document


def test_real_pympp_initializes_and_issues_dynamic_complexity_challenges(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    """Real pympp 0.35.0 Mpp + tempo.charge initializes cleanly and scales challenge amounts."""
    settings = Settings(
        payments_enabled=True,
        price_per_conversion_usd="0.01",
        x402_enabled=False,
        x402_dynamic_pricing=True,
        mpp_secret_key=TEST_MPP_SECRET,
        mpp_tempo_recipient=TEST_MPP_RECIPIENT,
        mpp_tempo_currency=TEST_MPP_CURRENCY,
        mpp_tempo_chain_id=42431,
        mpp_realm="svg.bot",
    )
    app, status = _build_app(monkeypatch, settings=settings)
    assert status["mpp"]["configured"] is True
    assert status["mpp"]["error"] is None

    client = TestClient(app)

    # /health advertises MPP cleanly
    health = client.get("/health").json()
    assert health["payment_protocols"] == ["mpp"]
    assert health["mpp"]["configured"] is True
    assert health["mpp"]["chain_id"] == 42431

    # Simple logo -> $0.01 = 10000 base units in WWW-Authenticate Payment challenge
    r_simple = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert r_simple.status_code == 402
    www_simple = r_simple.headers.get("www-authenticate") or ""
    assert www_simple.startswith("Payment ")
    assert 'method="tempo"' in www_simple
    assert 'intent="charge"' in www_simple
    assert r_simple.headers.get("x-svgbot-price-usd") == "0.01"

    # Extract base64url request payload from WWW-Authenticate
    req_b64 = www_simple.split('request="', 1)[1].split('"', 1)[0]
    pad = "=" * ((4 - len(req_b64) % 4) % 4)
    simple_payload = json.loads(base64.urlsafe_b64decode(req_b64 + pad).decode("utf-8"))
    assert simple_payload["amount"] == "10000"
    assert simple_payload["recipient"].lower() == TEST_MPP_RECIPIENT.lower()

    # Standard tier (URL + high quality) -> $0.015 = 15000 base units in MPP challenge
    r_std = client.post(
        "/api/vectorize",
        data={"image_url": "https://example.com/logo.png", "quality": "high"},
    )
    assert r_std.status_code == 402
    assert r_std.headers.get("x-svgbot-price-usd") == "0.015"
    www_std = r_std.headers.get("www-authenticate") or ""
    req_b64_s = www_std.split('request="', 1)[1].split('"', 1)[0]
    pad_s = "=" * ((4 - len(req_b64_s) % 4) % 4)
    std_payload = json.loads(base64.urlsafe_b64decode(req_b64_s + pad_s).decode("utf-8"))
    assert std_payload["amount"] == "15000"

    # Ultra high-res photo -> $0.03 = 30000 base units in MPP challenge
    complex_png = _make_complex_photo_png(1200, 1200)
    r_complex = client.post(
        "/api/vectorize",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert r_complex.status_code == 402
    assert r_complex.headers["x-svgbot-complexity-tier"] == "ultra"
    assert r_complex.headers["x-svgbot-price-usd"] == "0.03"
    www_complex = r_complex.headers.get("www-authenticate") or ""
    req_b64_c = www_complex.split('request="', 1)[1].split('"', 1)[0]
    pad_c = "=" * ((4 - len(req_b64_c) % 4) % 4)
    complex_payload = json.loads(
        base64.urlsafe_b64decode(req_b64_c + pad_c).decode("utf-8")
    )
    assert complex_payload["amount"] == "30000"
    assert int(complex_payload["amount"]) > int(simple_payload["amount"])
    quoted = float(r_complex.headers["x-svgbot-price-usd"])
    assert int(complex_payload["amount"]) == int(round(quoted * 1_000_000))


def test_dual_x402_and_mpp_coexist_on_same_endpoint(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    """When both x402 and MPP are enabled, unpaid 402 advertises BOTH challenges,
    and either an x402 agent or an MPP agent can pay cleanly without interference."""
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    mpp_fake = _FakeMppEngine(accept_token="tempo-signed-token")
    settings = Settings(
        payments_enabled=True,
        price_per_conversion_usd="0.01",
        x402_enabled=True,
        x402_evm_address=TEST_EVM_ADDRESS,
        x402_network=TEST_NETWORK,
        x402_sync_facilitator_on_start=True,
        x402_dynamic_pricing=True,
    )
    app, status = _build_app(
        monkeypatch,
        settings=settings,
        x402_facilitator=fac,
        mpp_override=mpp_fake,
    )
    assert status["x402"]["configured"] is True
    assert status["mpp"]["configured"] is True

    app.add_middleware(PublicHTTPSMiddleware)
    client = TestClient(app, base_url="http://api.svg.bot")

    # 1. Discovery lists both protocols
    disc = client.get("/.well-known/mpp-discovery").json()
    assert set(disc["payment_protocols"]) == {"x402", "mpp"}
    agent_doc = client.get("/.well-known/agent-api").json()
    tiers = client.get("/health").json()["x402"]["pricing_tiers"]
    assert {row["tier"]: row["price_usd"] for row in tiers} == {
        "simple": "0.01", "standard": "0.015", "complex": "0.02", "ultra": "0.03",
    }
    for protocol in ("mpp", "x402"):
        payment = agent_doc["payment"][protocol]
        assert payment["estimate_endpoint"] == "https://api.svg.bot/api/estimate"
        assert payment["dynamic_pricing"] is True
        assert payment["max_price_usd"] == "0.03"
        assert payment["pricing_tiers"] == tiers

    # 2. Unpaid POST returns 402 carrying BOTH PAYMENT-REQUIRED and WWW-Authenticate
    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert unpaid.status_code == 402
    assert unpaid.headers.get("payment-required"), "must advertise x402 challenge"
    challenge = json.loads(base64.b64decode(unpaid.headers["payment-required"]))
    assert challenge["resource"]["url"] == "https://api.svg.bot/api/vectorize"
    assert (unpaid.headers.get("www-authenticate") or "").startswith(
        "Payment "
    ), "must also advertise MPP challenge"

    # 3. MPP agent retries with Authorization: Payment ... -> bypasses x402, succeeds with Payment-Receipt
    mpp_paid = client.post(
        "/api/vectorize",
        headers={"Authorization": "Payment tempo-signed-token"},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert mpp_paid.status_code == 200, mpp_paid.text
    assert mpp_paid.json()["job_id"] == "test-job-id"
    assert mpp_paid.headers.get("payment-receipt") == "receipt:0.01"
    assert mpp_fake.verify_calls == 1
    assert fac.verify_calls == 0
    assert fac.settle_calls == 0

    # 4. x402 agent retries with PAYMENT-SIGNATURE -> succeeds with PAYMENT-RESPONSE without touching MPP
    x402_sig = _make_signed_header(unpaid.headers["payment-required"])
    x402_paid = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": x402_sig},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert x402_paid.status_code == 200, x402_paid.text
    assert x402_paid.headers.get("payment-response")
    assert fac.verify_calls == 1
    assert fac.settle_calls == 1
    assert mpp_fake.verify_calls == 1  # unchanged


def test_bundled_cdp_sdk_signs_facilitator_requests():
    """Exercise the production signer offline, without injecting a JWT stub."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    public = key.public_key()
    secret = base64.b64encode(key.private_bytes_raw() + public.public_bytes_raw()).decode()
    provider = _build_cdp_auth_provider(
        api_key_id="test-key",
        api_key_secret=secret,
        facilitator_url="https://api.cdp.coinbase.com/platform/v2/x402",
    )
    headers = provider.get_auth_headers()
    for request_headers, method, path in (
        (headers.supported, "GET", "supported"),
        (headers.verify, "POST", "verify"),
        (headers.settle, "POST", "settle"),
    ):
        token = request_headers["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, public, algorithms=["EdDSA"], issuer="cdp")
        assert claims["sub"] == "test-key"
        assert claims["uris"] == [f"{method} api.cdp.coinbase.com/platform/v2/x402/{path}"]


def test_cdp_mainnet_auth_provider_and_auto_url(monkeypatch: pytest.MonkeyPatch):
    """Setting X402_CDP_API_KEY_ID/SECRET switches default testnet URL to CDP mainnet
    and generates per-endpoint JWT headers."""
    calls: list[tuple[str, str, str]] = []

    def fake_jwt_gen(method: str, host: str, path: str) -> str:
        calls.append((method, host, path))
        return f"jwt-{method}-{path}"

    provider = _build_cdp_auth_provider(
        api_key_id="kid-123",
        api_key_secret="secret-456",
        facilitator_url="https://api.cdp.coinbase.com/platform/v2/x402",
        jwt_generator=fake_jwt_gen,
    )
    auth = provider.get_auth_headers()
    assert auth.verify["Authorization"] == "Bearer jwt-POST-/platform/v2/x402/verify"
    assert auth.settle["Authorization"] == "Bearer jwt-POST-/platform/v2/x402/settle"
    assert auth.supported["Authorization"] == "Bearer jwt-GET-/platform/v2/x402/supported"
    assert auth.bazaar["Authorization"] == "Bearer jwt-GET-/platform/v2/x402/discovery/resources"
    assert all(host == "api.cdp.coinbase.com" for _, host, _ in calls)

    # Verify configure_payments switches default testnet URL to CDP mainnet automatically
    settings = Settings(
        payments_enabled=True,
        x402_enabled=True,
        x402_evm_address=TEST_EVM_ADDRESS,
        x402_network="eip155:8453",
        x402_facilitator_url="https://x402.org/facilitator",
        x402_cdp_api_key_id="kid-123",
        x402_cdp_api_key_secret="secret-456",
        x402_sync_facilitator_on_start=False,
    )
    _, status = _build_app(
        monkeypatch, settings=settings, cdp_jwt_generator=fake_jwt_gen
    )
    assert status["x402"]["configured"] is True
    assert status["x402"]["auth_mode"] == "cdp_jwt"
    assert status["x402"]["facilitator_url"] == "https://api.cdp.coinbase.com/platform/v2/x402"


@pytest.mark.parametrize("limit", [2, 3])
def test_payments_free_web_ui_rate_limited_tier(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes, limit: int
):
    """Opt-in PAYMENTS_FREE_WEB_UI allows same-origin web UI requests up to the
    hourly per-IP quota, then falls back to HTTP 402; non-UI requests always get 402."""
    assert Settings().web_ui_free_rate_limit_per_hour == 3
    assert Settings().price_per_conversion_usd == "0.01"
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    settings = Settings(
        payments_enabled=True,
        x402_enabled=True,
        x402_evm_address=TEST_EVM_ADDRESS,
        x402_network=TEST_NETWORK,
        x402_sync_facilitator_on_start=True,
        payments_free_web_ui=True,
        web_ui_allowed_origins="https://svg.bot",
        web_ui_free_rate_limit_per_hour=limit,
    )
    app, status = _build_app(monkeypatch, settings=settings, x402_facilitator=fac)
    assert status["free_web_ui"] is True
    client = TestClient(app)
    assert client.get("/health").json()["web_ui_free_rate_limit_per_hour"] == limit

    # Agent without web-ui header/origin still hits 402 immediately
    agent_req = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert agent_req.status_code == 402

    # Spoofed unknown origin still hits 402
    bad_origin = client.post(
        "/api/vectorize",
        headers={"Origin": "https://evil.example", "X-SvgBot-Client": "web-ui"},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert bad_origin.status_code == 402

    # The UI must receive exactly the number of free requests advertised by /health.
    ui_headers = {"Origin": "https://svg.bot", "X-SvgBot-Client": "web-ui"}
    for remaining in reversed(range(limit)):
        response = client.post(
            "/api/vectorize",
            headers=ui_headers,
            files={"file": ("logo.png", logo_png, "image/png")},
            data={"quality": "standard"},
        )
        assert response.status_code == 200
        assert response.headers["x-svgbot-webui-free-remaining"] == str(remaining)

    exhausted = client.post(
        "/api/vectorize",
        headers=ui_headers,
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert exhausted.status_code == 402
    assert exhausted.headers.get("payment-required")
