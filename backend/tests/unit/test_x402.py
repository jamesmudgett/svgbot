"""End-to-end tests for x402 HTTP 402 payment middleware and discovery."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app.api.discovery import router as discovery_router
from app.api.jobs import router as jobs_router
from app.config import Settings
from app.payments.setup import configure_payments

TEST_EVM_ADDRESS = "0x1111111111111111111111111111111111111111"
TEST_NETWORK = "eip155:84532"


class _FakeFacilitator:
    """In-memory x402 facilitator implementing get_supported / verify / settle."""

    def __init__(
        self,
        *,
        supported_networks: list[str] | None = None,
        verify_valid: bool = True,
        settle_success: bool = True,
    ) -> None:
        self.supported_networks = supported_networks or [TEST_NETWORK]
        self.verify_valid = verify_valid
        self.settle_success = settle_success
        self.verify_calls = 0
        self.settle_calls = 0

    def get_supported(self):
        from x402.schemas import SupportedKind, SupportedResponse

        return SupportedResponse(
            kinds=[
                SupportedKind(x402_version=2, scheme="exact", network=net)
                for net in self.supported_networks
            ],
            extensions=[],
            signers={},
        )

    async def verify(self, payload: Any, requirements: Any):
        from x402.schemas import VerifyResponse

        self.verify_calls += 1
        if self.verify_valid:
            return VerifyResponse(is_valid=True, payer="0x2222222222222222222222222222222222222222")
        return VerifyResponse(
            is_valid=False,
            invalid_reason="invalid_signature",
            invalid_message="Signature verification failed",
        )

    async def settle(self, payload: Any, requirements: Any):
        from x402.schemas import SettleResponse

        self.settle_calls += 1
        if self.settle_success:
            return SettleResponse(
                success=True,
                transaction="0x" + "ab" * 32,
                network=requirements.network,
                payer="0x2222222222222222222222222222222222222222",
            )
        return SettleResponse(
            success=False,
            error_reason="settlement_failed",
            error_message="On-chain settlement reverted",
            transaction="",
            network=requirements.network,
        )


def _build_paid_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    facilitator: Any | None = None,
    evm_address: str = TEST_EVM_ADDRESS,
    network: str = TEST_NETWORK,
    price: str = "0.50",
    x402_enabled: bool = True,
    payments_enabled: bool = True,
) -> tuple[FastAPI, dict[str, Any]]:
    settings = Settings(
        payments_enabled=payments_enabled,
        price_per_conversion_usd=price,
        x402_enabled=x402_enabled,
        x402_evm_address=evm_address,
        x402_network=network,
        x402_sync_facilitator_on_start=True,
    )
    monkeypatch.setattr("app.api.deps.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.discovery.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.agent_docs.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.jobs.get_settings", lambda: settings)

    test_app = FastAPI()
    status = configure_payments(
        test_app, settings=settings, x402_facilitator=facilitator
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
        ],
    )
    test_app.include_router(discovery_router)
    test_app.include_router(jobs_router)
    return test_app, status


def _make_signed_header(payment_required_header: str) -> str:
    """Construct a valid v2 PAYMENT-SIGNATURE payload matching the 402 challenge."""
    req_obj = json.loads(base64.b64decode(payment_required_header).decode("utf-8"))
    accepted = req_obj["accepts"][0]
    payload = {
        "x402Version": 2,
        "resource": req_obj.get("resource"),
        "accepted": accepted,
        "payload": {
            "signature": "0x" + "11" * 65,
            "authorization": {
                "from": "0x2222222222222222222222222222222222222222",
                "to": accepted["payTo"],
                "value": accepted["amount"],
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": "0x" + "00" * 32,
            },
        },
    }
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def test_x402_unpaid_request_returns_402_with_payment_required_and_cors(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    fac = _FakeFacilitator()
    app, status = _build_paid_app(monkeypatch, facilitator=fac)
    assert status["x402"]["configured"] is True

    client = TestClient(app)
    r = client.post(
        "/api/vectorize",
        headers={"Origin": "https://svg.bot"},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert r.status_code == 402
    assert r.headers.get("access-control-allow-origin") == "https://svg.bot"
    exposed = (r.headers.get("access-control-expose-headers") or "").upper()
    assert "PAYMENT-REQUIRED" in exposed
    assert "PAYMENT-RESPONSE" in exposed

    pr_header = r.headers.get("payment-required")
    assert pr_header, "402 response must carry PAYMENT-REQUIRED header"
    decoded = json.loads(base64.b64decode(pr_header).decode("utf-8"))
    assert decoded["x402Version"] == 2
    accept = decoded["accepts"][0]
    assert accept["scheme"] == "exact"
    assert accept["network"] == TEST_NETWORK
    assert accept["payTo"].lower() == TEST_EVM_ADDRESS.lower()
    # $0.50 USDC at 6 decimals = 500000 atomic units
    assert accept["amount"] == "500000"


def test_x402_free_endpoints_remain_accessible_without_payment(
    monkeypatch: pytest.MonkeyPatch,
):
    fac = _FakeFacilitator()
    app, _ = _build_paid_app(monkeypatch, facilitator=fac)
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["payments"] is True
    assert "x402" in body["payment_protocols"]
    assert body["x402"]["configured"] is True

    disc = client.get("/.well-known/mpp-discovery")
    assert disc.status_code == 200
    assert disc.json()["payment_protocols"] == ["x402"]

    agent = client.get("/.well-known/agent-api")
    assert agent.status_code == 200
    assert agent.json()["payment"]["protocols"] == ["x402"]
    assert agent.json()["payment"]["x402"]["pay_to"] == TEST_EVM_ADDRESS


def test_x402_paid_request_succeeds_and_settles_with_receipt_header(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac)
    client = TestClient(app)

    # Step 1: Discover challenge
    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert unpaid.status_code == 402
    sig_header = _make_signed_header(unpaid.headers["payment-required"])

    # Step 2: Retry with PAYMENT-SIGNATURE
    paid = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": sig_header},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert paid.status_code == 200, paid.text
    assert "job_id" in paid.json()
    assert fac.verify_calls == 1
    assert fac.settle_calls == 1

    receipt_raw = paid.headers.get("payment-response")
    assert receipt_raw, "200 paid response must include PAYMENT-RESPONSE receipt header"
    receipt = json.loads(base64.b64decode(receipt_raw).decode("utf-8"))
    assert receipt["success"] is True
    assert receipt["transaction"] == "0x" + "ab" * 32


def test_x402_invalid_signature_rejected_without_settling(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    fac = _FakeFacilitator(verify_valid=False)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac)
    client = TestClient(app)

    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    sig_header = _make_signed_header(unpaid.headers["payment-required"])

    rejected = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": sig_header},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert rejected.status_code == 402
    assert fac.verify_calls == 1
    assert fac.settle_calls == 0


def test_x402_handler_400_error_does_not_settle_payment(
    monkeypatch: pytest.MonkeyPatch,
):
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac)
    client = TestClient(app)

    unpaid = client.post("/api/vectorize", data={"quality": "standard"})
    assert unpaid.status_code == 402
    sig_header = _make_signed_header(unpaid.headers["payment-required"])

    # Paid request missing both file and image_url -> 400 -> must NOT settle!
    bad = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": sig_header},
        data={"quality": "standard"},
    )
    assert bad.status_code == 400
    assert fac.verify_calls == 1
    assert fac.settle_calls == 0


def test_x402_does_not_double_charge_when_mpp_is_also_attached(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac)

    class _ExplodingMpp:
        async def charge(self, request, amount):
            raise AssertionError("MPP must not charge requests already paid via x402")

    app.state.mpp = _ExplodingMpp()
    client = TestClient(app)

    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    sig_header = _make_signed_header(unpaid.headers["payment-required"])

    paid = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": sig_header},
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert paid.status_code == 200
    assert fac.settle_calls == 1


def test_payments_enabled_fails_closed_when_no_processor_configured(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    app, status = _build_paid_app(
        monkeypatch,
        facilitator=_FakeFacilitator(),
        x402_enabled=False,
        payments_enabled=True,
    )
    assert status["x402"]["configured"] is False
    client = TestClient(app)

    r = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert r.status_code == 503


def test_x402_rejects_invalid_evm_address_and_unsupported_network_cleanly(
    monkeypatch: pytest.MonkeyPatch,
):
    _, bad_addr = _build_paid_app(
        monkeypatch, facilitator=_FakeFacilitator(), evm_address="not-an-address"
    )
    assert bad_addr["x402"]["configured"] is False
    assert "Invalid X402_EVM_ADDRESS" in (bad_addr["x402"]["error"] or "")

    _, bad_net = _build_paid_app(
        monkeypatch,
        facilitator=_FakeFacilitator(supported_networks=["eip155:84532"]),
        network="eip155:8453",
    )
    assert bad_net["x402"]["configured"] is False
    assert "eip155:8453" in (bad_net["x402"]["error"] or "")
