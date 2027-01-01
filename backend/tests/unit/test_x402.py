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
from app.config import DEFAULT_MAX_PRICE_USD, Settings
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
        self.settled_discovery = None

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
        from x402.extensions.bazaar import extract_discovery_info
        from x402.schemas import SettleResponse

        self.settle_calls += 1
        if self.settle_success:
            self.settled_discovery = extract_discovery_info(payload, requirements)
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
    price: str = "0.01",
    max_price: str = DEFAULT_MAX_PRICE_USD,
    dynamic_pricing: bool = True,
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
        x402_dynamic_pricing=dynamic_pricing,
        x402_max_price_usd=max_price,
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
            "X-SvgBot-Complexity-Tier",
            "X-SvgBot-Complexity-Score",
            "X-SvgBot-Price-USD",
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
        "extensions": req_obj.get("extensions", {}),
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
    # $0.01 USDC at 6 decimals = 10000 atomic units
    assert accept["amount"] == "10000"


def test_bazaar_example_validates_and_reaches_settlement(monkeypatch: pytest.MonkeyPatch):
    from jsonschema import Draft202012Validator
    from x402.extensions.bazaar import validate_discovery_extension, validate_discovery_extension_spec

    network = "eip155:8453"
    fac = _FakeFacilitator(supported_networks=[network])
    app, _ = _build_paid_app(monkeypatch, facilitator=fac, network=network)
    client = TestClient(app, base_url="https://api.svg.bot")
    probe = client.post("/api/vectorize")
    assert probe.status_code == 402
    challenge = json.loads(base64.b64decode(probe.headers["payment-required"]))
    resource = challenge["resource"]
    assert resource["url"] == "https://api.svg.bot/api/vectorize"
    assert resource["serviceName"] == "SvgBot"
    assert resource["iconUrl"].endswith("/SvgBot.png")
    assert "$0.01 to $0.03" in resource["description"]
    assert len(resource["description"]) <= 500

    bazaar = challenge["extensions"]["bazaar"]
    for validate in (validate_discovery_extension_spec, validate_discovery_extension):
        result = validate(bazaar)
        assert result.valid, result.errors
    example = bazaar["info"]["input"]
    assert example["method"] == "POST"
    assert example["bodyType"] == "form-data"
    schemas = bazaar["schema"]["properties"]
    body = Draft202012Validator(schemas["input"]["properties"]["body"])
    assert body.is_valid({"file": "upload.png", "quality": "high"})
    assert not body.is_valid({"quality": "standard"})
    assert not body.is_valid({"file": "upload.png", "quality": "ultra"})

    # Replay the catalog example as multipart, without fetching the image or moving funds.
    fields = {key: (None, value) for key, value in example["body"].items()}
    unpaid = client.post("/api/vectorize", files=fields)
    assert unpaid.status_code == 402
    assert unpaid.headers["x-svgbot-price-usd"] == "0.01"
    monkeypatch.setattr("app.services.jobs.create_job", lambda *args, **kwargs: "test-job")
    paid = client.post(
        "/api/vectorize",
        files=fields,
        headers={"PAYMENT-SIGNATURE": _make_signed_header(unpaid.headers["payment-required"])},
    )
    assert paid.status_code == 200
    Draft202012Validator(schemas["output"]["properties"]["example"]).validate(paid.json())
    assert fac.settle_calls == 1
    assert fac.settled_discovery.resource_url == resource["url"]
    assert fac.settled_discovery.method == "POST"
    assert fac.settled_discovery.service_name == "SvgBot"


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


def _make_complex_photo_png(width: int = 1200, height: int = 1200) -> bytes:
    """High-resolution noisy/textured multi-color photo-like PNG for high complexity tier."""
    from io import BytesIO
    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(42)
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    r = (127.0 + 120.0 * np.sin(xx / 11.0) * np.cos(yy / 13.0) + rng.normal(0, 22, (height, width))).clip(0, 255)
    g = (127.0 + 120.0 * np.sin((xx + yy) / 17.0) + rng.normal(0, 22, (height, width))).clip(0, 255)
    b = (127.0 + 120.0 * np.cos((xx - yy) / 9.0) + rng.normal(0, 22, (height, width))).clip(0, 255)
    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    buf = BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def test_x402_dynamic_pricing_scales_with_file_complexity(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    fac = _FakeFacilitator()
    app, status = _build_paid_app(monkeypatch, facilitator=fac, dynamic_pricing=True)
    assert status["x402"]["dynamic_pricing"] is True
    client = TestClient(app)

    # Simple flat logo -> base tier ($0.01 = 10000 atomic USDC)
    simple_resp = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard", "engine": "vtracer"},
    )
    assert simple_resp.status_code == 402
    assert simple_resp.headers.get("x-svgbot-complexity-tier") == "simple"
    assert simple_resp.headers.get("x-svgbot-price-usd") == "0.01"
    simple_req = json.loads(
        base64.b64decode(simple_resp.headers["payment-required"]).decode("utf-8")
    )
    simple_amount = int(simple_req["accepts"][0]["amount"])
    assert simple_amount == 10_000

    # URL fallback + high quality -> standard tier ($0.015 = 15000 atomic USDC)
    std_resp = client.post(
        "/api/vectorize",
        data={"image_url": "https://example.com/logo.png", "quality": "high"},
    )
    assert std_resp.status_code == 402
    assert std_resp.headers.get("x-svgbot-complexity-tier") == "standard"
    assert std_resp.headers.get("x-svgbot-price-usd") == "0.015"
    std_req = json.loads(
        base64.b64decode(std_resp.headers["payment-required"]).decode("utf-8")
    )
    assert int(std_req["accepts"][0]["amount"]) == 15_000

    # A smooth two-axis gradient scores 0.70 at standard quality.
    from io import BytesIO

    import numpy as np
    from PIL import Image

    y, x = np.mgrid[:256, :256]
    gradient = BytesIO()
    Image.fromarray(np.stack([x, y, (x + y) // 2], axis=-1).astype(np.uint8)).save(gradient, "PNG")
    complex_resp = client.post(
        "/api/vectorize",
        files={"file": ("gradient.png", gradient.getvalue(), "image/png")},
        data={"quality": "standard"},
    )
    assert complex_resp.status_code == 402
    assert complex_resp.headers.get("x-svgbot-complexity-tier") == "complex"
    assert complex_resp.headers.get("x-svgbot-price-usd") == "0.02"
    complex_req = json.loads(
        base64.b64decode(complex_resp.headers["payment-required"]).decode("utf-8")
    )
    assert int(complex_req["accepts"][0]["amount"]) == 20_000

    # The same image crosses 0.75 with the high-quality refinement budget.
    ultra_resp = client.post(
        "/api/vectorize",
        files={"file": ("gradient.png", gradient.getvalue(), "image/png")},
        data={"quality": "high"},
    )
    assert ultra_resp.status_code == 402
    assert ultra_resp.headers["x-svgbot-complexity-tier"] == "ultra"
    assert ultra_resp.headers["x-svgbot-price-usd"] == "0.03"
    ultra_req = json.loads(base64.b64decode(ultra_resp.headers["payment-required"]))
    assert int(ultra_req["accepts"][0]["amount"]) == 30_000


def test_x402_dynamic_pricing_blocks_underpayment_bait_and_switch(
    monkeypatch: pytest.MonkeyPatch, logo_png: bytes
):
    """Signing the $0.01 challenge from a simple logo and replaying it with a
    complex photo must be rejected with HTTP 402 and never settle."""
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac, dynamic_pricing=True)
    client = TestClient(app)

    simple_challenge = client.post(
        "/api/vectorize",
        files={"file": ("logo.png", logo_png, "image/png")},
        data={"quality": "standard"},
    )
    assert simple_challenge.status_code == 402
    cheap_sig = _make_signed_header(simple_challenge.headers["payment-required"])

    # Bait-and-switch: submit complex photo with the cheap $0.01 signature
    complex_png = _make_complex_photo_png(1200, 1200)
    attempt = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": cheap_sig},
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert attempt.status_code == 402
    assert fac.settle_calls == 0


def test_x402_dynamic_pricing_paid_complex_file_succeeds_and_settles(
    monkeypatch: pytest.MonkeyPatch,
):
    fac = _FakeFacilitator(verify_valid=True, settle_success=True)
    app, _ = _build_paid_app(monkeypatch, facilitator=fac, dynamic_pricing=True)
    monkeypatch.setattr(
        "app.services.jobs.create_job", lambda *args, **kwargs: "test-complex-job-id"
    )
    client = TestClient(app)

    complex_png = _make_complex_photo_png(1200, 1200)
    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high", "engine": "vtracer"},
    )
    assert unpaid.status_code == 402
    sig_header = _make_signed_header(unpaid.headers["payment-required"])

    paid = client.post(
        "/api/vectorize",
        headers={"PAYMENT-SIGNATURE": sig_header},
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high", "engine": "vtracer"},
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["job_id"] == "test-complex-job-id"
    assert paid.headers.get("x-svgbot-complexity-tier") == unpaid.headers.get("x-svgbot-complexity-tier")
    assert paid.headers.get("x-svgbot-price-usd") == unpaid.headers.get("x-svgbot-price-usd")
    assert fac.verify_calls == 1
    assert fac.settle_calls == 1


def test_x402_estimate_endpoint_is_free_and_matches_402_quote(
    monkeypatch: pytest.MonkeyPatch,
):
    fac = _FakeFacilitator()
    app, _ = _build_paid_app(monkeypatch, facilitator=fac, dynamic_pricing=True)
    client = TestClient(app)

    complex_png = _make_complex_photo_png(1000, 1000)
    est = client.post(
        "/api/estimate",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert est.status_code == 200
    est_body = est.json()
    assert est_body["dynamic_pricing"] is True
    assert est_body["tier"] == "ultra"
    assert est_body["price_usd"] == "0.03"

    unpaid = client.post(
        "/api/vectorize",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert unpaid.status_code == 402
    assert unpaid.headers.get("x-svgbot-complexity-tier") == est_body["tier"]
    assert unpaid.headers.get("x-svgbot-price-usd") == est_body["price_usd"]
    decoded = json.loads(
        base64.b64decode(unpaid.headers["payment-required"]).decode("utf-8")
    )
    assert int(decoded["accepts"][0]["amount"]) == int(
        round(float(est_body["price_usd"]) * 1_000_000)
    )


def test_x402_static_pricing_and_max_price_cap(monkeypatch: pytest.MonkeyPatch):
    complex_png = _make_complex_photo_png(1200, 1200)

    # Static mode keeps flat $0.01 even on complex high-res files
    static_app, _ = _build_paid_app(
        monkeypatch, facilitator=_FakeFacilitator(), dynamic_pricing=False
    )
    r_static = TestClient(static_app).post(
        "/api/vectorize",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert r_static.status_code == 402
    decoded_static = json.loads(
        base64.b64decode(r_static.headers["payment-required"]).decode("utf-8")
    )
    assert decoded_static["accepts"][0]["amount"] == "10000"
    assert decoded_static["resource"]["description"].endswith("$0.01 per conversion.")

    # Dynamic mode respects X402_MAX_PRICE_USD ceiling (including sub-cent caps)
    capped_app, _ = _build_paid_app(
        monkeypatch,
        facilitator=_FakeFacilitator(),
        dynamic_pricing=True,
        price="0.01",
        max_price="0.018",
    )
    r_capped = TestClient(capped_app).post(
        "/api/vectorize",
        files={"file": ("photo.png", complex_png, "image/png")},
        data={"quality": "high"},
    )
    assert r_capped.status_code == 402
    assert r_capped.headers.get("x-svgbot-price-usd") == "0.018"
    decoded_capped = json.loads(
        base64.b64decode(r_capped.headers["payment-required"]).decode("utf-8")
    )
    assert decoded_capped["accepts"][0]["amount"] == "18000"
    assert "$0.01 to $0.018" in decoded_capped["resource"]["description"]

