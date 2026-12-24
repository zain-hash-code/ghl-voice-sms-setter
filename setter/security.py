"""Checks on who is calling: GoHighLevel signatures, Retell signatures, a shared secret, and the dashboard password."""

from __future__ import annotations

import base64
import binascii
import hmac

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key

# GoHighLevel changed its signing key on 21 Dec 2026, 07:30 UTC. Later keys are looked up by id.
GHL_KEY = "MCowBQYDK2VwAyEAzhX2Zu2n99HuGVhwjXS13e9gkypdaI/p6YN8XLpFLOY="
KEY_URL = "https://services.leadconnectorhq.com/marketplace/webhook/verification-key/{kid}"


def _pem(key: str) -> bytes:
    return key.encode() if "BEGIN" in key else f"-----BEGIN PUBLIC KEY-----\n{key}\n-----END PUBLIC KEY-----\n".encode()


class GHLVerifier:
    def __init__(self, pinned: str = GHL_KEY, api_version: str = "v3", transport: httpx.AsyncBaseTransport | None = None):
        self.pinned, self.version, self.transport = pinned, api_version, transport
        self.by_id: dict[str, str] = {}

    async def _keys(self, kid: str | None) -> list[str]:
        if kid and kid.replace("-", "").replace("_", "").isalnum() and len(kid) <= 100:
            if kid not in self.by_id and len(self.by_id) < 50:
                try:
                    async with httpx.AsyncClient(timeout=6, transport=self.transport) as http:
                        res = await http.get(KEY_URL.format(kid=kid), headers={"Version": self.version})
                    if res.status_code == 200:
                        self.by_id[kid] = res.json()["publicKey"]
                except (httpx.HTTPError, KeyError, ValueError):
                    pass  # fall back to the pinned key
            if kid in self.by_id:
                return [self.by_id[kid]]
        return [self.pinned]

    async def ok(self, body: bytes, signature: str, kid: str | None = None) -> bool:
        try:
            raw = base64.b64decode(signature, validate=True)
        except (binascii.Error, ValueError):
            return False
        for key in await self._keys(kid):
            try:
                load_pem_public_key(_pem(key)).verify(raw, body)
                return True
            except (InvalidSignature, ValueError):
                continue
        return False


def same(given: str | None, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest((given or "").encode(), expected.encode())


def basic_password(header: str | None) -> str:
    try:
        kind, _, value = (header or "").partition(" ")
        return base64.b64decode(value).decode().partition(":")[2] if kind.lower() == "basic" else ""
    except (binascii.Error, UnicodeDecodeError):
        return ""
