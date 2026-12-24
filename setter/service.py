"""HTTP service: webhooks from GoHighLevel, Retell and n8n, the background worker, and the dashboard.

    uvicorn setter.service:create_app --factory --port 8010
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .crm import CRMError, MockCRM
from .engine import Engine
from .scenarios import run_all, seed_demo
from .security import GHLVerifier, basic_password, same
from .toolbox import SPECS
from .voice import verify_retell

STATIC = Path(__file__).parent / "static"
MAX_BODY = 1_000_000
log = logging.getLogger("setter")


def create_app(settings: Settings | None = None, engine: Engine | None = None, verifier: GHLVerifier | None = None,
               worker: bool = True) -> FastAPI:
    load_dotenv()
    s = settings or Settings()
    if problems := s.problems():
        raise SystemExit("Fix the settings first:\n- " + "\n- ".join(problems))
    eng, verify = engine or Engine(s), verifier or GHLVerifier()
    demo = isinstance(eng.crm, MockCRM)
    wake = asyncio.Event()

    async def loop() -> None:
        while True:
            try:
                await eng.work_inbox()
                await eng.run_callbacks()
            except Exception:
                log.exception("worker")
            try:
                await asyncio.wait_for(wake.wait(), 5)
            except asyncio.TimeoutError:
                pass
            wake.clear()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        eng.store.recover()
        if demo and not eng.store.rows("SELECT 1 x FROM contacts LIMIT 1"):
            await seed_demo(eng)
        task = asyncio.create_task(loop()) if worker else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="GHL voice + SMS setter", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = eng

    # ----------------------------------------------------------- who is it

    async def body_of(request: Request) -> bytes:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "Too large")
        return raw

    def as_json(raw: bytes) -> dict:
        try:
            data = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "Not JSON") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "Expected an object")
        return data

    async def from_ghl(request: Request) -> tuple[bytes, dict]:
        """Signed marketplace webhooks, or n8n / GHL workflow webhooks that send X-Webhook-Secret."""
        raw = await body_of(request)
        sig = request.headers.get("x-ghl-signature")
        if sig:
            if not await verify.ok(raw, sig, request.headers.get("x-ghl-signature-kid")):
                raise HTTPException(401, "Bad signature")
        elif s.webhook_secret:
            if not same(request.headers.get("x-webhook-secret"), s.webhook_secret):
                raise HTTPException(401, "Missing signature or secret")
        elif not demo:
            raise HTTPException(401, "Missing signature")
        data = as_json(raw)
        if not demo and data.get("locationId") != s.ghl_location_id:
            raise HTTPException(403, "Wrong location")
        return raw, data

    async def from_retell(request: Request) -> dict:
        raw = await body_of(request)
        if s.live_voice and not verify_retell(raw, request.headers.get("x-retell-signature", ""), s.retell_api_key, int(time.time() * 1000)):
            raise HTTPException(401, "Bad signature")
        if not s.live_voice and not demo:
            raise HTTPException(404, "Voice is not set up")
        return as_json(raw)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        private = path == "/" or path.startswith("/api/")
        if private and s.dashboard_password and not same(basic_password(request.headers.get("authorization")), s.dashboard_password):
            return JSONResponse({"error": "Password needed"}, 401, {"WWW-Authenticate": 'Basic realm="setter"'})
        if path.startswith("/api/") and request.method != "GET" and request.headers.get("x-requested-with") != "setter":
            return JSONResponse({"error": "Blocked"}, 403)  # another website can't press our buttons
        res = await call_next(request)
        res.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"})
        return res

    # ------------------------------------------------------------ webhooks

    @app.post("/webhooks/ghl")
    async def ghl_webhook(request: Request):
        raw, data = await from_ghl(request)
        key = str(data.get("webhookId") or data.get("messageId") or hashlib.sha256(raw).hexdigest())
        new = eng.store.receive("ghl:" + key, "ghl", data)
        wake.set()
        return {"received": True, "duplicate": not new}

    @app.post("/retell/inbound")
    async def retell_inbound(request: Request):
        call = (await from_retell(request)).get("call_inbound") or {}
        try:
            return {"call_inbound": await eng.inbound_call(call["call_id"], call["from_number"])}
        except (CRMError, KeyError) as exc:  # answer the phone anyway
            await eng.alert(f"Inbound call answered without contact details: {exc}")
            empty = {"name": "", "answers": {}, "seen": [], "now": "", "appointment": None}
            return {"call_inbound": {"dynamic_variables": eng.call_variables(empty)}}

    @app.post("/retell/tools")
    async def retell_tool(request: Request):
        data = await from_retell(request)
        contact_id = ((data.get("call") or {}).get("metadata") or {}).get("contact_id")
        if data.get("name") not in {t["name"] for t in SPECS}:
            raise HTTPException(404, "Unknown tool")
        if not contact_id:
            return {"ok": False, "error": "The caller isn't in the CRM. Take their name and say a person will call back."}
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        return await eng.tools.run(data["name"], contact_id, args, "voice")

    @app.post("/retell/events")
    async def retell_event(request: Request):
        data = await from_retell(request)
        call = data.get("call") or {}
        if data.get("event") in ("call_ended", "call_analyzed") and call.get("call_id"):
            eng.store.receive(f"retell:{call['call_id']}:{data['event']}", "retell", {"event": data["event"], "call": call})
            wake.set()
        return {"received": True}

    @app.get("/healthz")
    async def health():
        stuck = eng.store.one("SELECT COUNT(*) n FROM inbox WHERE status='failed'")["n"]
        return {"ok": True, "crm": eng.crm.name, "voice": eng.voice.label, "agent": eng.agent.label, "needs_attention": stuck}

    # ----------------------------------------------------------- dashboard

    @app.get("/api/contacts")
    async def contacts():
        rows = eng.store.rows("""SELECT c.*, (SELECT text FROM turns t WHERE t.contact_id=c.contact_id ORDER BY id DESC LIMIT 1) last_text,
            (SELECT status FROM callbacks b WHERE b.contact_id=c.contact_id ORDER BY created_at DESC LIMIT 1) callback
            FROM contacts c ORDER BY updated_at DESC, rowid DESC LIMIT 200""")
        return {"mode": {"crm": eng.crm.name, "voice": eng.voice.label, "agent": eng.agent.label, "demo": demo, "business": s.business, "timezone": s.timezone},
                "contacts": rows, "failed": eng.store.rows("SELECT key, error, received_at FROM inbox WHERE status='failed' ORDER BY received_at DESC LIMIT 50")}

    @app.get("/api/contacts/{contact_id}")
    async def contact(contact_id: str):
        try:
            appts, error = [{**a, "start": a["start"].isoformat()} for a in await eng.crm.appointments(contact_id)], None
        except CRMError as exc:
            appts, error = [], str(exc)
        return {"contact": eng.store.contact(contact_id), "turns": eng.store.turns(contact_id, 200), "audit": eng.store.audit(contact_id),
                "callbacks": eng.store.rows("SELECT * FROM callbacks WHERE contact_id=? ORDER BY created_at DESC", contact_id),
                "appointments": appts, "crm_error": error, "cost": eng.store.cost_summary(contact_id)}

    @app.post("/api/contacts/{contact_id}/resume")
    async def resume(contact_id: str):
        eng.store.set_contact(contact_id, paused=0)
        eng.store.log(contact_id, "resumed", "The AI may reply again")
        return {"ok": True}

    @app.post("/api/inbox/retry")
    async def retry(request: Request):
        ok = eng.store.retry_event(str((as_json(await body_of(request))).get("key")))
        wake.set()
        return {"ok": ok}

    @app.post("/api/demo/text")
    async def demo_text(request: Request):
        if not demo:
            raise HTTPException(403, "Only in demo mode")
        data = as_json(await body_of(request))
        if data.get("contact_id") not in eng.crm.contacts or not str(data.get("text") or "").strip():
            raise HTTPException(400, "Pick a contact and type a message")
        reply = await eng.on_sms(data["contact_id"], str(data["text"])[:1000], None)
        return {"reply": reply}

    @app.post("/api/tests")
    async def tests():
        """The client's acceptance tests, on a separate in-memory copy with a fixed clock."""
        return {"tests": await run_all()}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "dashboard.html")

    return app
