"""Exercise the AWS seller SDK with local signing keys, never a real AWS charge."""

import base64
import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from fiat_extension_x402 import PAYMENT_TOKEN_ISSUER, compute_jwk_thumbprint
from jwt.algorithms import ECAlgorithm
from pydantic import SecretStr
from redis import RedisError

from app.config import Settings
from app.payments.aws_billing import AwsBilling, decode_header, encode_header
from app.services.worker_pool import QueueFullError
from tests.unit.test_payments_dual import _build_app, _FakeMppEngine
from tests.unit.test_x402 import TEST_EVM_ADDRESS, _FakeFacilitator, _make_signed_header

ENDPOINT = "https://api.svg.bot/api/vectorize"
PATH = "/api/vectorize"
FORM = {"image_url": "https://example.org/logo.png", "quality": "high"}


class Store:
    def __init__(self):
        self.keys = set()

    def ping(self):
        return True

    def set(self, key, value, *, ex, nx):
        assert nx and ex >= 300
        if key in self.keys:
            return False
        self.keys.add(key)
        return True

    def delete(self, key):
        self.keys.remove(key)


@pytest.fixture
def settings():
    key = ec.generate_private_key(ec.SECP384R1())
    return Settings(
        payments_enabled=True,
        aws_billing_enabled=True,
        aws_billing_product_id="prod-example123",
        aws_billing_endpoint=ENDPOINT,
        aws_billing_key_id="seller",
        aws_billing_private_key=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        aws_billing_redis_url="redis://:test-password@localhost:6381",
    )


@pytest.fixture
def marketplace(monkeypatch):
    key = ec.generate_private_key(ec.SECP384R1())
    jwk = ECAlgorithm.to_jwk(key.public_key(), as_dict=True) | {
        "kid": "aws",
        "alg": "ES384",
    }

    def fetch(self, url, headers):
        assert (
            url
            == "https://agenticcommerce-marketplace.us-east-1.api.aws/.well-known/jwks.json"
        )
        return {"keys": [jwk]}

    monkeypatch.setattr(
        "fiat_extension_x402.AgenticCommerceVerifier._fetch_jwks", fetch
    )
    return key


@pytest.fixture
def client(monkeypatch, settings):
    app, status = _build_app(monkeypatch, settings=settings)
    assert status["aws_billing"]["configured"]
    app.state.aws_billing.store = Store()
    return TestClient(app)


def challenge(response):
    assert response.status_code == 402, response.text
    return decode_header(response.headers["payment-required"])


def purchase(required, key, **overrides):
    accepted = next(
        entry for entry in required["accepts"] if entry["network"] == "aws:base"
    )
    token = jwt.encode(
        {
            "iss": PAYMENT_TOKEN_ISSUER,
            "aud": ENDPOINT,
            "exp": int(time.time()) + 300,
            "quote_token": accepted["extra"]["quoteToken"],
            "payment_id": "payment-123",
            **overrides,
        },
        key,
        algorithm="ES384",
        headers={"kid": "aws"},
    )
    return {
        "x402Version": 2,
        "accepted": accepted,
        "resource": required["resource"],
        "payload": {"paymentToken": token},
    }


def pay(client, payment, *, data=FORM, proof="", **kwargs):
    return client.post(
        PATH,
        data=data,
        headers={"PAYMENT-SIGNATURE": encode_header(payment), "DPoP": proof},
        **kwargs,
    )


def test_signed_quote_discovery_and_paid_retry(client, marketplace):
    health = client.get("/health")
    assert health.json()["payment_protocols"] == ["aws_billing"]
    assert "test-password" not in health.text and "PRIVATE KEY" not in health.text
    info = client.get("/.well-known/agent-api").json()["payment"]["aws_billing"]
    assert info["endpoint"] == ENDPOINT and info["payment_type"] == "AWS_BILLING_X402"
    assert client.get("/.well-known/mpp-discovery").json()["payment_protocols"] == [
        "aws_billing"
    ]
    (jwk,) = client.get("/.well-known/jwks.json").json()["keys"]
    assert "d" not in jwk and jwk["kid"] == "seller"
    required = challenge(client.post(PATH, data=FORM))
    assert required["resource"]["url"] == ENDPOINT
    (entry,) = required["accepts"]
    assert (
        entry["amount"]
        == client.post("/api/estimate", data=FORM).json()["price_usd"]
        == "0.015"
    )
    assert entry["asset"] == "iso4217:USD"
    claims = jwt.decode(
        entry["extra"]["quoteToken"],
        jwt.PyJWK(jwk).key,
        algorithms=["ES384"],
        audience="aws:marketplace",
        issuer=ENDPOINT,
    )
    assert claims["settlement"]["product_id"] == "prod-example123"
    assert claims["exp"] - claims["iat"] == 300
    assert claims["price"] == {"amount": "0.015", "currency": "USD"}
    payment = purchase(required, marketplace)
    paid = pay(client, payment)
    assert paid.status_code == 200 and paid.json()["job_id"] == "test-job-id"
    assert decode_header(paid.headers["payment-response"]) == {
        "success": True,
        "network": "aws:base",
        "transaction": "payment-123",
    }
    payment["payload"]["paymentId"] = "buyer-supplied"
    assert pay(client, payment).status_code == 402


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "wrong"},
        {"aud": "wrong"},
        {"exp": 1},
        {"quote_token": "wrong"},
        {"payment_id": ""},
        {"cnf": {"jkt": "missing-proof"}},
    ],
)
def test_invalid_claims_do_not_consume_payment(client, marketplace, changes):
    required = challenge(client.post(PATH, data=FORM))
    assert pay(client, purchase(required, marketplace, **changes)).status_code == 402
    assert not client.app.state.aws_billing.store.keys


def test_rejects_invalid_signatures_and_changed_conversion(client, marketplace):
    required = challenge(client.post(PATH, data=FORM))
    unknown = ec.generate_private_key(ec.SECP384R1())
    assert pay(client, purchase(required, unknown)).status_code == 402
    payment = purchase(required, marketplace)
    for change in (
        {"quality": "standard"},
        {"engine": "vtracer"},
        {"image_url": "https://example.org/other"},
    ):
        assert pay(client, payment, data=FORM | change).status_code == 402
    # Even copying the current, unsigned reference can't change the signed quote.
    other = FORM | {"fontless": "false"}
    new_entry = challenge(client.post(PATH, data=other))["accepts"][0]
    payment["accepted"]["extra"]["reference"] = new_entry["extra"]["reference"]
    assert pay(client, payment, data=other).status_code == 402
    assert not client.app.state.aws_billing.store.keys


def test_dpop_and_queue_retry(client, marketplace, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    required = challenge(client.post(PATH, data=FORM))
    payment = purchase(required, marketplace, cnf={"jkt": compute_jwk_thumbprint(jwk)})
    token = payment["payload"]["paymentToken"]

    def proof(url):
        return jwt.encode(
            {
                "jti": str(uuid4()),
                "iat": int(time.time()),
                "htm": "POST",
                "htu": url,
                "ath": base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest())
                .decode()
                .rstrip("="),
            },
            key,
            algorithm="ES256",
            headers={"typ": "dpop+jwt", "jwk": jwk},
        )

    assert pay(client, payment, proof=proof("https://wrong.test")).status_code == 402
    first = proof(ENDPOINT)

    def full(*args, **kwargs):
        raise QueueFullError("queue full")

    with monkeypatch.context() as patch:
        patch.setattr("app.services.jobs.create_job", full)
        assert pay(client, payment, proof=first).status_code == 503
    assert pay(client, payment, proof=first).status_code == 402
    assert pay(client, payment, proof=proof(ENDPOINT)).status_code == 200


def test_three_options_share_one_challenge(
    monkeypatch, settings, marketplace, logo_png
):
    settings.x402_enabled = True
    settings.x402_evm_address = TEST_EVM_ADDRESS
    facilitator = _FakeFacilitator()
    app, _ = _build_app(
        monkeypatch,
        settings=settings,
        x402_facilitator=facilitator,
        mpp_override=_FakeMppEngine(),
    )
    app.state.aws_billing.store = Store()
    client = TestClient(app)
    probe = challenge(client.post(PATH))
    assert [a["network"] for a in probe["accepts"]] == ["eip155:84532"]
    assert probe["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
    assert client.post(PATH, data={"quality": "standard"}).status_code == 400

    files = {"file": ("logo.png", logo_png, "image/png")}
    response = client.post(PATH, files=files)
    required = challenge(response)
    assert [a["network"] for a in required["accepts"]] == ["eip155:84532", "aws:base"]
    assert required["resource"]["url"] == ENDPOINT
    assert required["resource"]["serviceName"] == "SvgBot"
    assert required["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
    assert "Payment " in response.headers["www-authenticate"]
    assert (
        pay(client, purchase(required, marketplace), data={}, files=files).status_code
        == 200
    )
    assert facilitator.verify_calls == facilitator.settle_calls == 0
    evm = _make_signed_header(response.headers["payment-required"])
    assert (
        client.post(PATH, files=files, headers={"PAYMENT-SIGNATURE": evm}).status_code
        == 200
    )
    assert (
        client.post(
            PATH, files=files, headers={"Authorization": "Payment valid-mpp-cred"}
        ).status_code
        == 200
    )
    assert facilitator.verify_calls == facilitator.settle_calls == 1


@pytest.mark.parametrize(
    ("quality", "tier", "price", "units"),
    [("standard", "complex", "0.02", "20000"), ("high", "ultra", "0.03", "30000")],
)
def test_shared_complex_and_ultra_quotes(
    monkeypatch, settings, gradient_png, quality, tier, price, units
):
    settings.x402_enabled = True
    settings.x402_evm_address = TEST_EVM_ADDRESS
    mpp = _FakeMppEngine()
    app, _ = _build_app(
        monkeypatch,
        settings=settings,
        x402_facilitator=_FakeFacilitator(),
        mpp_override=mpp,
    )
    app.state.aws_billing.store = Store()
    client = TestClient(app)
    response = client.post(
        PATH, files={"file": ("gradient.png", gradient_png)}, data={"quality": quality}
    )
    evm, aws = challenge(response)["accepts"]
    assert response.headers["x-svgbot-complexity-tier"] == tier
    assert evm["amount"] == units
    assert mpp.amounts_seen == [price]
    assert aws["amount"] == price
    (jwk,) = client.get("/.well-known/jwks.json").json()["keys"]
    claims = jwt.decode(
        aws["extra"]["quoteToken"],
        jwt.PyJWK(jwk).key,
        algorithms=["ES384"],
        audience="aws:marketplace",
        issuer=ENDPOINT,
    )
    assert claims["price"] == {"amount": price, "currency": "USD"}
    billing = client.get("/.well-known/agent-api").json()["payment"]["aws_billing"]
    assert billing["max_price_usd"] == "0.03"
    assert {row["tier"]: row["price_usd"] for row in billing["pricing_tiers"]}[
        tier
    ] == price


def test_invalid_setup_fails_closed(monkeypatch, settings):
    settings.aws_billing_endpoint = "http://api.svg.bot/api/vectorize"
    app, status = _build_app(monkeypatch, settings=settings)
    assert not status["aws_billing"]["configured"]
    client = TestClient(app)
    assert client.get("/.well-known/jwks.json").status_code == 404
    assert client.post(PATH, data=FORM).status_code == 503


def test_no_payable_quote_for_bad_input_or_missing_store(
    client, marketplace, monkeypatch
):
    assert client.post(PATH).status_code == 400
    assert client.post(PATH, data=FORM | {"engine": "invalid"}).status_code == 422
    assert client.post(PATH, files={"file": ("not.png", b"invalid")}).status_code == 400
    required = challenge(client.post(PATH, data=FORM))

    def unavailable(*args, **kwargs):
        raise RedisError("test-password")

    store = client.app.state.aws_billing.store
    monkeypatch.setattr(store, "set", unavailable)
    monkeypatch.setattr(store, "ping", unavailable)
    for response in (
        client.post(PATH, data=FORM),
        pay(client, purchase(required, marketplace)),
    ):
        assert response.status_code == 503
        assert "test-password" not in response.text
        assert "payment-required" not in response.headers


@pytest.mark.skipif(
    not os.getenv("TEST_REDIS_URL"), reason="needs a test Redis instance"
)
def test_concurrent_redemption_across_replicas(settings, marketplace):
    settings.aws_billing_redis_url = SecretStr(os.environ["TEST_REDIS_URL"])
    replicas = [AwsBilling(settings), AwsBilling(settings)]
    entry = replicas[0].requirements("0.01", "test")
    payment = purchase(
        {"accepts": [entry], "resource": {"url": ENDPOINT}},
        marketplace,
        payment_id=str(uuid4()),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda replica: replica.verify(payment, entry, ""), replicas)
        )
    assert sum(bool(result) for result in results) == 1
