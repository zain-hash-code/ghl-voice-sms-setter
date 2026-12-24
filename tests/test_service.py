import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

from setter.config import Settings
from setter.security import GHLVerifier
from setter.service import create_app
from setter.voice import sign_retell

KEY = Ed25519PrivateKey.generate()
PEM = KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


def client(w, **settings):
    s = Settings()
    s.dashboard_password = s.webhook_secret = ""
    for k, v in settings.items():
        setattr(s, k, v)
    return TestClient(create_app(s, w.e, GHLVerifier(PEM), worker=False))


def signed(payload):
    raw = json.dumps(payload).encode()
    return {"content": raw, "headers": {"x-ghl-signature": base64.b64encode(KEY.sign(raw)).decode()}}


SMS = {"type": "InboundMessage", "contactId": "maya", "body": "Hi", "messageId": "m1", "webhookId": "wh1"}


def test_ghl_signature(w):
    c = client(w, webhook_secret="s3cret")
    assert c.post("/webhooks/ghl", **signed(SMS)).json() == {"received": True, "duplicate": False}
    assert c.post("/webhooks/ghl", **signed(SMS)).json()["duplicate"] is True
    forged = {**signed(SMS), "content": json.dumps({**SMS, "body": "changed"}).encode()}
    assert c.post("/webhooks/ghl", **forged).status_code == 401
    assert c.post("/webhooks/ghl", json=SMS).status_code == 401
    assert c.post("/webhooks/ghl", json=SMS, headers={"x-webhook-secret": "wrong"}).status_code == 401
    assert c.post("/webhooks/ghl", json={**SMS, "webhookId": "wh2"}, headers={"x-webhook-secret": "s3cret"}).status_code == 200


async def test_new_ghl_keys_are_found_by_id():
    def handler(r):
        assert r.url.path.endswith("/verification-key/key-2")
        return httpx.Response(200, json={"publicKey": PEM})
    v = GHLVerifier(transport=httpx.MockTransport(handler))
    sig = base64.b64encode(KEY.sign(b"x")).decode()
    assert await v.ok(b"x", sig, "key-2") and not await v.ok(b"x", sig) and not await v.ok(b"x", "not base64!", None)


def test_retell_signature_and_age(w):
    c = client(w)
    s = Settings()
    s.retell_api_key, s.retell_agent_id, s.retell_from_number = "k", "a", "+1"
    s.ghl_token = s.ghl_location_id = s.ghl_calendar_id = s.webhook_secret = s.dashboard_password = "x"
    c = TestClient(create_app(s, w.e, worker=False))
    raw, now = json.dumps({"event": "call_started", "call": {}}).encode(), int(time.time() * 1000)
    post = lambda sig: c.post("/retell/events", content=raw, headers={"x-retell-signature": sig}).status_code
    assert post(sign_retell(raw, "k", now)) == 200
    assert post(sign_retell(raw, "other", now)) == 401
    assert post(sign_retell(raw, "k", now - 10 * 60 * 1000)) == 401
    assert post("") == 401


def test_voice_tool_ignores_a_contact_id_from_the_model(w):
    w.crm.add_contact("victim", "Vic", "+1999")
    c = client(w)
    res = c.post("/retell/tools", json={"name": "opt_out", "args": {"contact_id": "victim"}, "call": {"metadata": {"contact_id": "maya"}}})
    assert res.json()["ok"] and w.e.store.contact("maya")["opted_out"] and not w.e.store.contact("victim")["opted_out"]
    assert c.post("/retell/tools", json={"name": "opt_out", "args": {}, "call": {}}).json()["ok"] is False
    assert c.post("/retell/tools", json={"name": "__class__", "args": {}, "call": {}}).status_code == 404


def test_dashboard_password_and_cross_site_posts(w):
    c = client(w, dashboard_password="pw")
    assert c.get("/api/contacts").status_code == 401 and c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/contacts", auth=("me", "pw")).status_code == 200
    assert c.post("/api/tests", auth=("me", "pw")).status_code == 403
    assert c.post("/api/tests", auth=("me", "pw"), headers={"x-requested-with": "setter"}).status_code == 200


def test_live_mode_refuses_to_start_unprotected():
    s = Settings()
    s.ghl_token, s.webhook_secret, s.dashboard_password = "tok", "", ""
    with pytest.raises(SystemExit, match="WEBHOOK_SECRET is required"):
        create_app(s)


def test_bad_bodies(w):
    c = client(w)
    assert c.post("/webhooks/ghl", content=b"nope").status_code == 400
    assert c.post("/webhooks/ghl", content=b"[1]").status_code == 400
    assert c.post("/webhooks/ghl", content=b"x" * 1_000_001).status_code == 413
