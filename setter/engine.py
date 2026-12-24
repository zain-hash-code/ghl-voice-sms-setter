"""Ties it together: handles webhooks, answers texts, places calls, and decides when a queued call must not happen."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import httpx

from .agent import AgentError, ClaudeAgent, MockAgent
from .config import Settings
from .crm import ACTIVE, CRM, CRMError, GHL, MockCRM, upcoming
from .store import Store, now_utc
from .toolbox import Toolbox, say
from .voice import NOT_REACHED, Retell, SimulatedVoice, VoiceError, read_transcript

log = logging.getLogger("setter")

# Carrier keywords count only as the whole message; the phrases can be anywhere in it.
STOP_WORDS = {"stop", "stopall", "stop all", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt out"}
STOP_PHRASE = re.compile(r"\b(stop|quit|don'?t|do not|never)\s+(text|call|contact|messag|phon)(ing)?\w*\s+(me|us|this)\b"
                         r"|\bremove me\b|\btake me off\b|\bopt(ing)? (me )?out\b|\bunsubscribe me\b", re.I)
RETRY_AFTER = (15, 90, 600)
GSM = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ ÆæßÉ!\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
GSM_EXTRA = set("^{}\\[~]|€")


class NeedsPerson(Exception):
    """Repeating this automatically could send or do something twice."""


def wants_stop(text: str) -> bool:
    return re.sub(r"[^\w ]", "", text).strip().lower() in STOP_WORDS or bool(STOP_PHRASE.search(text))


def sms_segments(text: str) -> int:
    if all(c in GSM or c in GSM_EXTRA for c in text):
        size, single, multi = sum(2 if c in GSM_EXTRA else 1 for c in text), 160, 153
    else:
        size, single, multi = len(text.encode("utf-16-le")) // 2, 70, 67
    return 1 if size <= single else math.ceil(size / multi)


class Engine:
    def __init__(self, settings: Settings, clock=now_utc, crm: CRM | None = None, voice=None, agent=None, store: Store | None = None):
        self.s = settings
        self.store = store or Store(settings.data_dir / "setter.db", clock)
        self.crm: CRM = crm or (GHL(settings.ghl_token, settings.ghl_location_id, settings.ghl_calendar_id, settings.ghl_api_version,
                                    settings.timezone) if settings.live_crm else MockCRM(settings.timezone, clock))
        self.voice = voice or (Retell(settings.retell_api_key, settings.retell_agent_id, settings.retell_from_number)
                               if settings.live_voice else SimulatedVoice())
        self.agent = agent or (ClaudeAgent(settings) if settings.anthropic_api_key else MockAgent(settings))
        self.alerts: list[str] = []
        self.tools = Toolbox(settings, self.store, self.crm, self.alert)
        self._talking: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        if isinstance(self.crm, MockCRM):
            self.crm.on_change = self._mock_webhook

    async def alert(self, text: str) -> None:
        self.alerts.append(text)
        log.warning("ALERT %s", text)
        if self.s.slack_webhook_url:
            try:
                async with httpx.AsyncClient(timeout=8) as http:
                    (await http.post(self.s.slack_webhook_url, json={"text": text})).raise_for_status()
            except httpx.HTTPError as exc:
                log.error("Slack alert failed: %s", type(exc).__name__)  # the URL is a secret, so don't log it

    async def _mock_webhook(self, kind: str, event: dict) -> None:
        await self.on_appointment(kind, {"id": event["id"], "contactId": event["contact_id"], "startTime": event["start"].isoformat(),
                                         "appointmentStatus": event["status"]})

    # ------------------------------------------------------------- inbox

    async def work_inbox(self) -> int:
        """Process everything waiting. Temporary failures are retried; anything unsafe to repeat waits for a person."""
        done = 0
        while event := self.store.claim_event():
            done += 1
            try:
                await self.handle(event["source"], event["payload"])
            except NeedsPerson as exc:
                self.store.finish_event(event["key"], str(exc))
                await self.alert(f"Needs a person: {exc}")
            except (CRMError, AgentError) as exc:
                tries = event["attempts"]
                again = RETRY_AFTER[tries - 1] if tries <= len(RETRY_AFTER) else None
                self.store.finish_event(event["key"], str(exc), again)
                if again is None:
                    await self.alert(f"Gave up after {tries} tries: {exc}")
            except Exception as exc:  # a bug in one event must not stop the queue
                log.exception("event %s", event["key"])
                self.store.finish_event(event["key"], f"{type(exc).__name__}: {exc}")
                await self.alert(f"Unexpected error, event kept for retry: {type(exc).__name__}")
            else:
                self.store.finish_event(event["key"])
        return done

    async def handle(self, source: str, p: dict) -> None:
        if source == "retell":
            return await self.on_call_event(p["event"], p["call"])
        kind = p.get("type")
        if kind == "InboundMessage" and (p.get("messageType") or "SMS").upper() == "SMS" and p.get("body"):
            await self.on_sms(p["contactId"], p["body"], p.get("messageId"), p.get("dateAdded"))
        elif kind == "OutboundMessage" and p.get("userId") and p.get("contactId"):
            await self.on_takeover(p["contactId"], p.get("body") or "", p.get("messageId"))
        elif kind in ("AppointmentCreate", "AppointmentUpdate", "AppointmentDelete"):
            await self.on_appointment(kind, p["appointment"])
        elif kind == "ContactDndUpdate":
            on = bool(p.get("dnd")) or any((p.get("dndSettings") or {}).get(k, {}).get("status") in ("active", "permanent") for k in ("SMS", "Call"))
            self.store.set_contact(p["id"], opted_out=int(on))
            if on:
                self.tools.stop_calls(p["id"], "Do Not Disturb was turned on in GoHighLevel", "opt-out")

    # --------------------------------------------------------------- SMS

    async def on_sms(self, contact_id: str, text: str, message_id: str | None, at: str | None = None) -> str | None:
        self.store.contact(contact_id)
        turn = self.store.add_turn(contact_id, "sms", "lead", text, message_id, at=at, answered=False)
        if turn:
            n = sms_segments(text)
            self.store.add_cost(f"sms-in:{turn}", contact_id, "Texts", n, "segments", n * self.s.sms_usd_per_segment, True)
        return await self.respond(contact_id)

    async def respond(self, contact_id: str) -> str | None:
        """Answer everything unanswered in one reply. If more texts arrive while thinking, think again before sending."""
        async with self._talking[contact_id]:
            for _ in range(4):
                waiting = self.store.unanswered(contact_id)
                if not waiting:
                    return None
                ids = [t["id"] for t in waiting]
                if any(wants_stop(t["text"]) for t in waiting):  # never left to the model
                    self.store.mark_answered(ids)
                    await self.tools.run("opt_out", contact_id, {}, "sms")
                    return None
                state = self.store.contact(contact_id)
                if state["opted_out"] or state["paused"]:
                    self.store.mark_answered(ids)
                    self.store.log(contact_id, "ai_silent", "Opted out" if state["opted_out"] else "A person has this conversation")
                    return None
                ctx = await self.context(contact_id)
                answer = await self.agent.reply(contact_id, self.store.turns(contact_id), ctx, self.tools)
                self._llm_cost(contact_id, ids[-1], answer["usage"])
                if len(self.store.unanswered(contact_id)) > len(waiting):
                    continue
                self.store.mark_answered(ids)
                if not answer["text"] or self.store.contact(contact_id)["opted_out"]:
                    return None
                await self.send(contact_id, answer["text"][:640])
                return answer["text"]
        raise NeedsPerson(f"{contact_id} keeps texting faster than the agent can answer")

    async def send(self, contact_id: str, text: str) -> None:
        try:
            mid = await self.crm.send_sms(contact_id, text)
        except CRMError as exc:
            self.store.log(contact_id, "send_failed", f"{exc}", text=text)
            raise NeedsPerson(f"A text to {contact_id} may not have gone out ({exc}). Check the conversation before sending it again: {text}") from exc
        self.store.add_turn(contact_id, "sms", "agent", text, mid)
        n = sms_segments(text)
        self.store.add_cost(f"sms:{mid}", contact_id, "Texts", n, "segments", n * self.s.sms_usd_per_segment, True)

    def _llm_cost(self, contact_id: str, turn: int, used: dict) -> None:
        usd = (used["input"] * self.s.claude_in_per_mtok + used["output"] * self.s.claude_out_per_mtok) / 1e6
        ref = f"llm:{turn}:{self.store.clock().timestamp()}"
        self.store.add_cost(ref, contact_id, "Claude", used["input"] + used["output"], "tokens", usd, used["estimated"])

    async def context(self, contact_id: str) -> dict:
        """What the agent knows before it speaks, whichever channel it speaks on. Reads GHL each time."""
        contact, appts, history = await asyncio.gather(self.crm.contact(contact_id), self.crm.appointments(contact_id), self.crm.messages(contact_id))
        self.store.set_contact(contact_id, name=contact["name"], phone=contact["phone"], **({"opted_out": 1} if contact["dnd"] else {}))
        if not self.store.turns(contact_id, 1) or all(t["answered"] == 0 for t in self.store.turns(contact_id)):
            pending = self.store.unanswered(contact_id)  # first contact: bring in what was said before this app was installed
            known = {t["ext_id"] for t in pending}
            old = [m for m in history if m["id"] not in known]
            if old:
                with self.store.tx() as db:
                    db.execute("DELETE FROM turns WHERE contact_id=? AND answered=0", (contact_id,))
                for m in old:
                    self.store.add_turn(contact_id, "sms", m["role"], m["text"], m["id"], at=m["at"])
                for t in pending:
                    self.store.add_turn(contact_id, t["channel"], t["role"], t["text"], t["ext_id"], at=t["at"], answered=False)
        now, booked = self.store.clock(), upcoming(appts, self.store.clock())
        callback = self.store.one("SELECT * FROM callbacks WHERE contact_id=? AND status='queued'", contact_id)
        return {"name": contact["name"], "phone": contact["phone"], "answers": contact["answers"], "now": say(now, self.s.timezone),
                "appointment": say(booked["start"], self.s.timezone) if booked else None, "appointment_id": booked["id"] if booked else None,
                "callback": say(datetime.fromisoformat(callback["due_at"]), self.s.timezone) if callback else None,
                "dnd": contact["dnd"], "seen": self.store.turns(contact_id)}

    async def on_takeover(self, contact_id: str, text: str, message_id: str | None) -> None:
        """A team member typed in GHL, so the AI steps back."""
        if message_id and self.store.one("SELECT 1 x FROM turns WHERE ext_id=?", message_id):
            return
        if text:
            self.store.add_turn(contact_id, "sms", "person", text, message_id)
        self.store.set_contact(contact_id, paused=1)
        self.tools.stop_calls(contact_id, "A team member replied by hand", "takeover")
        self.store.log(contact_id, "takeover", "A team member replied in GoHighLevel")

    # ------------------------------------------------------ appointments

    async def on_appointment(self, kind: str, a: dict) -> None:
        """Booked anywhere (this agent, the website, a team member): nobody should be phoned to ask them to book."""
        contact_id = a.get("contactId")
        if not contact_id or kind == "AppointmentDelete" or (a.get("appointmentStatus") or "confirmed").lower() not in ACTIVE:
            return
        start = datetime.fromisoformat(str(a["startTime"]).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=self.crm.tz)
        if start <= self.store.clock():
            return
        queued = self.store.one("SELECT known_appointment FROM callbacks WHERE contact_id=? AND status='queued'", contact_id)
        if queued and queued["known_appointment"] != a.get("id"):  # they asked for a call knowing about this one
            self.tools.stop_calls(contact_id, f"Appointment booked for {say(start, self.s.timezone)}", "booking webhook")

    # ------------------------------------------------------------- calls

    async def run_callbacks(self) -> int:
        """Place the calls that are due. Each one is checked against GHL again right before dialling."""
        placed = 0
        for cb in self.store.due_callbacks():
            if not self.store.claim_callback(cb["id"]):
                continue  # stopped, or taken by another worker
            cid = cb["contact_id"]
            try:
                ctx = await self.context(cid)
            except CRMError as exc:  # can't check, so don't dial
                self.store.update_callback(cb["id"], "queued", due_at=self.store.clock() + timedelta(minutes=5))
                self.store.log(cid, "callback_delayed", f"Could not check GoHighLevel before dialling: {exc}")
                continue
            state, allowed = self.store.contact(cid), self.tools.next_call_time(self.store.clock())
            stop = ("The lead opted out" if state["opted_out"] or ctx["dnd"] else
                    "A person has this conversation" if state["paused"] else
                    f"Already booked for {ctx['appointment']}" if ctx["appointment"] and ctx["appointment_id"] != cb["known_appointment"] else None)
            if stop:
                self.store.update_callback(cb["id"], "cancelled", stop, "check before dialling")
                self.store.log(cid, "callback_stopped", stop, callback=cb["id"], by="check before dialling")
                continue
            if allowed > self.store.clock() + timedelta(minutes=1):
                self.store.update_callback(cb["id"], "queued", due_at=allowed)
                continue
            try:
                call_id = await self.voice.place_call(ctx["phone"], self.call_variables(ctx), {"contact_id": cid, "callback_id": cb["id"]})
            except VoiceError as exc:
                if exc.safe_to_retry and cb["attempts"] < 5:
                    self.store.update_callback(cb["id"], "queued", due_at=self.store.clock() + timedelta(minutes=2))
                else:
                    self.store.update_callback(cb["id"], "failed", str(exc), "voice provider")
                    await self.alert(f"Call to {ctx['name'] or cid} was not placed: {exc}")
                continue
            self.store.update_callback(cb["id"], "dialing", call_id=call_id)
            self.store.log(cid, "call_placed", f"Calling {ctx['name'] or ctx['phone']}", call_id=call_id, callback=cb["id"])
            placed += 1
        return placed

    def call_variables(self, ctx: dict) -> dict[str, str]:
        """Retell dynamic variables: strings only. This is how the voice agent remembers the texts."""
        said = [f"{'Lead' if t['role'] == 'lead' else 'Us'}: {t['text']}" for t in ctx["seen"][-14:]]
        return {"business": self.s.business, "contact_name": ctx["name"] or "there", "now": ctx["now"], "timezone": self.s.timezone,
                "conversation_so_far": "\n".join(said) or "No earlier messages.",
                "application_answers": "\n".join(f"{k}: {v}" for k, v in ctx["answers"].items()) or "None.",
                "appointment": ctx["appointment"] or "none"}

    async def inbound_call(self, call_id: str, phone: str) -> dict:
        contact = await self.crm.find_by_phone(phone) or await self.crm.create_contact(phone)
        ctx = await self.context(contact["id"])
        self.tools.stop_calls(contact["id"], "They called us first", "inbound call")
        self.store.log(contact["id"], "call_received", f"Inbound call from {ctx['name'] or phone}", call_id=call_id)
        return {"dynamic_variables": self.call_variables(ctx), "metadata": {"contact_id": contact["id"]}}

    async def on_call_event(self, event: str, call: dict) -> None:
        meta = call.get("metadata") or {}
        contact_id, call_id = meta.get("contact_id"), call["call_id"]
        if event not in ("call_ended", "call_analyzed") or not contact_id:
            return
        began = call.get("start_timestamp")
        for i, t in enumerate(read_transcript(call)):
            at = datetime.fromtimestamp(began / 1000 + (t["offset"] or i), timezone.utc).isoformat(timespec="seconds") if began else None
            self.store.add_turn(contact_id, "voice", t["role"], t["text"], f"{call_id}:{i}", t["interrupted"], at=at)
        self._call_cost(contact_id, call)
        cb = self.store.one("SELECT * FROM callbacks WHERE call_id=?", call_id)
        if event != "call_ended" or not cb or cb["status"] != "dialing":
            return
        why = call.get("disconnection_reason") or "ended"
        if why not in NOT_REACHED:
            self.store.update_callback(cb["id"], "done")
        elif cb["attempts"] < self.s.max_call_attempts:
            self.store.update_callback(cb["id"], "queued", due_at=self.tools.next_call_time(self.store.clock() + timedelta(hours=2)))
            self.store.log(contact_id, "call_missed", f"{why.replace('_', ' ')}. Trying again later.", call_id=call_id)
        else:
            self.store.update_callback(cb["id"], "failed", f"Not reached after {cb['attempts']} calls", "attempt limit")
            self.store.log(contact_id, "call_missed", "Not reached. No more calls will be made.", call_id=call_id)

    def _call_cost(self, contact_id: str, call: dict) -> None:
        ms = call.get("duration_ms") or max(0, (call.get("end_timestamp") or 0) - (call.get("start_timestamp") or 0))
        minutes, cents = ms / 60000, (call.get("call_cost") or {}).get("combined_cost")
        if minutes or cents:
            usd = cents / 100 if cents is not None else minutes * self.s.retell_usd_per_minute
            self.store.add_cost(f"call:{call['call_id']}", contact_id, "Phone call", round(minutes, 2), "minutes", usd, cents is None)
