"""AWS Marketplace Agentic Commerce, using the AWS seller SDK's x402 wire API."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit

import jwt
from fiat_extension_x402 import (
    DEFAULT_ASSET,
    DEFAULT_NETWORK,
    AgenticCommerceVerifier,
    DPoPError,
    LocalQuoteSigner,
    StaticSellerKeyResolver,
    enhance_payment_requirements,
    extract_dpop_thumbprint,
    jwks_document,
    verify_dpop_proof,
)
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.config import Settings
from app.payments.pricing import parse_usd


def encode_header(value: dict) -> str:
    return base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def decode_header(header: str) -> dict:
    try:
        value = json.loads(base64.b64decode(header, validate=True))
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def is_aws_payment(payment: dict) -> bool:
    accepted = payment.get("accepted")
    payload = payment.get("payload")
    return (
        isinstance(accepted, dict) and accepted.get("network") == DEFAULT_NETWORK
    ) or (isinstance(payload, dict) and "paymentToken" in payload)


def request_reference(
    data: bytes | None, url: str, quality: str, engine: str, fontless: bool
) -> str:
    """Bind the quote to the conversion, independent of multipart boundaries."""
    image = hashlib.sha256(data).hexdigest() if data else None
    fields = json.dumps([image, url, quality, engine, fontless])
    return hashlib.sha256(fields.encode()).hexdigest()


class AwsBilling:
    def __init__(self, settings: Settings) -> None:
        self.endpoint = settings.aws_billing_endpoint
        self.product_id = settings.aws_billing_product_id
        url = urlsplit(self.endpoint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.path != "/api/vectorize"
            or url.query
            or url.fragment
            or not re.fullmatch(r"prod-[A-Za-z0-9]+", self.product_id)
            or not re.fullmatch(r"[\w.-]{1,128}", settings.aws_billing_key_id)
            or not settings.aws_billing_redis_url
            or not 0 < parse_usd(settings.price_per_conversion_usd) <= 10000
            or parse_usd(settings.x402_max_price_usd) > 10000
        ):
            raise ValueError("Invalid AWS Billing configuration")
        self.signer = LocalQuoteSigner.from_pem(
            settings.aws_billing_private_key.get_secret_value().replace("\\n", "\n"),
            kid=settings.aws_billing_key_id,
            service_url=self.endpoint,
        )
        if self.signer.public_jwk["kty"] != "EC":
            raise ValueError("AWS Marketplace requires an EC signing key")
        self.jwks = jwks_document(self.signer.public_jwk)
        self.verifier = AgenticCommerceVerifier(
            seller_key_resolver=StaticSellerKeyResolver(self.signer.public_jwk)
        )
        self.store = Redis.from_url(
            settings.aws_billing_redis_url.get_secret_value(),
            socket_connect_timeout=2,
            socket_timeout=2,
            # Never retry an ambiguous write, especially releasing a queue rejection.
            retry=Retry(NoBackoff(), 0),
        )

    def requirements(self, amount: str, reference: str) -> dict:
        return enhance_payment_requirements(
            {
                "network": DEFAULT_NETWORK,
                "scheme": "exact",
                "asset": DEFAULT_ASSET,
                "amount": amount,
                "payTo": self.product_id,
                "maxTimeoutSeconds": 300,
                "extra": {"reference": reference},
            },
            self.signer,
        )

    @staticmethod
    def _key(kind: str, identifier: str) -> str:
        return f"svgbot:aws:{kind}:{hashlib.sha256(identifier.encode()).hexdigest()}"

    def _claim(self, kind: str, identifier: str) -> bool:
        # Every replica shares one atomic claim. Both the signed quote (300s)
        # and any DPoP proof (60s plus skew) expire well before the record.
        return bool(self.store.set(self._key(kind, identifier), "1", nx=True, ex=600))

    def release_unqueued(self, payment_id: str) -> None:
        self.store.delete(self._key("payment", payment_id))

    def verify(self, payment: dict, current: dict, proof: str) -> str | None:
        """Verify against the *current* conversion and consume the signed payment ID."""
        try:
            if (
                payment.get("x402Version") != 2
                or payment["resource"]["url"] != self.endpoint
            ):
                return None
            accepted = payment["accepted"]
            token = payment["payload"]["paymentToken"]
            quote = accepted["extra"]["quoteToken"]
            if not isinstance(token, str) or not isinstance(quote, str):
                return None
            if jwt.get_unverified_header(token).get("alg") != "ES384":
                return None
            # Only the original quote may differ from freshly generated requirements.
            expected = {**current, "extra": {**current["extra"], "quoteToken": quote}}
            if accepted != expected:
                return None
            result = self.verifier.verify(
                token, expected, route_quote_token=current["extra"]["quoteToken"]
            )
            if not result.is_valid or not result.payment_id:
                return None

            # The SDK has verified this exact token against the AWS Marketplace JWKS.
            claims: dict[str, Any] = jwt.decode(
                token, options={"verify_signature": False}
            )
            if "cnf" in claims:
                if not proof or extract_dpop_thumbprint(proof) != claims["cnf"]["jkt"]:
                    return None
                dpop = verify_dpop_proof(
                    proof, {"htm": "POST", "htu": self.endpoint, "access_token": token}
                )
                if not isinstance(dpop["jti"], str) or not self._claim(
                    "dpop", dpop["jti"]
                ):
                    return None
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
            jwt.PyJWTError,
            DPoPError,
        ):
            return None
        if not self._claim("payment", result.payment_id):
            return None
        return result.payment_id
