"""Phone calls through Retell, plus a simulator that plays a scripted call through the same tools."""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from typing import Any

import httpx

NOT_REACHED = {"dial_no_answer", "dial_busy", "dial_failed", "voicemail_reached", "voicemail"}


class VoiceError(Exception):
    def __init__(self, message: str, safe_to_retry: bool = False):
        super().__init__(message)
        self.safe_to_retry = safe_to_retry


def verify_retell(body: bytes, header: str, api_key: str, now_ms: int) -> bool:
    """X-Retell-Signature is v={unix ms},d={hex HMAC-SHA256(body + v)}, keyed with the API key."""
    m = re.fullmatch(r"v=(\d+),d=([0-9a-f]+)", header or "")
    if not m or abs(now_ms - int(m[1])) > 5 * 60 * 1000:
        return False
    expected = hmac.new(api_key.encode(), body + m[1].encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, m[2])


def sign_retell(body: bytes, api_key: str, now_ms: int) -> str:
    return f"v={now_ms},d={hmac.new(api_key.encode(), body + str(now_ms).encode(), hashlib.sha256).hexdigest()}"


def read_transcript(call: dict) -> list[dict]:
    """Turns from Retell's transcript_object. An agent line counts as interrupted when the lead starts before it ends."""
    items = [t for t in call.get("transcript_object") or [] if t.get("role") in ("agent", "user") and (t.get("content") or "").strip()]
    out = []
    for i, t in enumerate(items):
        after = items[i + 1] if i + 1 < len(items) else None
        cut = bool(t["role"] == "agent" and after and after["role"] == "user" and t.get("words") and after.get("words")
                   and after["words"][0]["start"] < t["words"][-1]["end"])
        out.append({"role": "lead" if t["role"] == "user" else "agent", "text": t["content"].strip(), "interrupted": cut or bool(t.get("interrupted")),
                    "offset": t["words"][0]["start"] if t.get("words") else None})
    return out


class Retell:
    label = "retell"

    def __init__(self, api_key: str, agent_id: str, from_number: str, transport: httpx.AsyncBaseTransport | None = None):
        self.agent_id, self.from_number = agent_id, from_number
        self.http = httpx.AsyncClient(base_url="https://api.retellai.com", timeout=20, transport=transport,
                                      headers={"Authorization": f"Bearer {api_key}"})

    async def place_call(self, phone: str, variables: dict[str, str], metadata: dict[str, str]) -> str:
        """Never repeated on a timeout: the first request may already be ringing."""
        try:
            res = await self.http.post("/v2/create-phone-call", json={
                "from_number": self.from_number, "to_number": phone, "override_agent_id": self.agent_id,
                "retell_llm_dynamic_variables": variables, "metadata": metadata})
        except httpx.ConnectError as exc:
            raise VoiceError(f"Retell is unreachable: {exc}", safe_to_retry=True) from exc
        except httpx.TransportError as exc:
            raise VoiceError(f"No reply from Retell, so the call may have started: {exc}") from exc
        if res.status_code == 429:
            raise VoiceError("Retell is rate limiting", safe_to_retry=True)
        if res.status_code >= 400:
            raise VoiceError(f"Retell {res.status_code}: {res.text[:200]}")
        return res.json()["call_id"]


class SimulatedVoice:
    """Records the call instead of placing it. `on_call` can play a script; by default it greets with what it knows."""

    label = "simulator"

    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.on_call = None

    async def place_call(self, phone: str, variables: dict[str, str], metadata: dict[str, str]) -> str:
        call = {"call_id": "sim_" + uuid.uuid4().hex[:10], "phone": phone, "variables": variables, "metadata": metadata}
        self.calls.append(call)
        return call["call_id"]
