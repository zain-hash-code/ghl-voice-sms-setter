"""The client's acceptance tests as code: real engine, real tools, simulated phone line and CRM, fixed clock.

    python -m setter.scenarios            # prints a report, writes docs/test-report.json

What is simulated: the lead's lines, the agent's spoken lines and the length of each call.
What is real: every tool call, the booking rules, the callback queue, the checks before dialling and the costs' arithmetic.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .agent import MockAgent
from .config import Settings
from .crm import MockCRM, upcoming
from .engine import Engine
from .store import Store

TZ = ZoneInfo("America/New_York")
START = datetime(2027, 1, 11, 10, 0, tzinfo=TZ)  # a Monday
ANSWERS = {"Goal": "Leave my job and coach full time", "Budget": "$3,000 to $5,000", "Start": "This month"}


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def forward(self, **kw) -> None:
        self.at += timedelta(**kw)


class World:
    """One isolated copy of the app with one lead, Maya."""

    def __init__(self):
        self.clock = Clock(START)
        s = Settings()
        for k in ("ghl_token", "retell_api_key", "anthropic_api_key", "slack_webhook_url"):
            setattr(s, k, "")
        s.timezone, s.quiet_start, s.quiet_end = "America/New_York", 9, 20
        self.crm = MockCRM(s.timezone, self.clock)
        self.e = Engine(s, self.clock, crm=self.crm, agent=MockAgent(s), store=Store(":memory:", self.clock))
        self.id = "maya"
        self.crm.add_contact(self.id, "Maya Collins", "+12125550143", ANSWERS)
        self.checks: list[dict] = []

    def check(self, what: str, ok: bool) -> None:
        self.checks.append({"what": what, "ok": bool(ok)})

    async def text(self, words: str) -> str | None:
        self.clock.forward(minutes=1)
        reply = await self.e.on_sms(self.id, words, None)
        self.clock.forward(seconds=20)
        return reply

    async def tool(self, name: str, **args) -> dict:
        self.clock.forward(seconds=7)
        return await self.e.tools.run(name, self.id, args, "voice")

    async def end_call(self, lines: list[tuple], seconds: int, why: str = "user_hangup") -> None:
        call = self.e.voice.calls[-1]
        began = datetime.fromisoformat(self.callback()["updated_at"])
        self.clock.at = began.astimezone(TZ) + timedelta(seconds=seconds)
        gap = seconds / len(lines)
        await self.e.on_call_event("call_ended", {
            "call_id": call["call_id"], "metadata": call["metadata"], "disconnection_reason": why, "duration_ms": seconds * 1000, "start_timestamp": int(began.timestamp() * 1000),
            "transcript_object": [{"role": r[0], "content": r[1], "interrupted": len(r) > 2,
                                   "words": [{"start": i * gap + 1, "end": i * gap + gap - 1}]} for i, r in enumerate(lines)]})

    async def booked(self) -> dict | None:
        return upcoming(await self.crm.appointments(self.id), self.clock())

    def callback(self) -> dict:
        return self.e.store.one("SELECT * FROM callbacks ORDER BY created_at DESC, rowid DESC LIMIT 1") or {}

    def iso(self, day: int, hour: int, minute: int = 0) -> str:
        return datetime(2027, 1, day, hour, minute, tzinfo=TZ).isoformat()


async def handoff_with_memory(w: World) -> None:
    await w.text("Hi, I filled in the form. Thursday afternoon is best for me")
    await w.text("Actually can you call me now?")
    placed = await w.e.run_callbacks()
    seen = w.e.voice.calls[-1]["variables"] if w.e.voice.calls else {}
    w.check("The text conversation turned into a phone call", placed == 1)
    w.check("The voice agent was given the Thursday text", "Thursday afternoon" in seen.get("conversation_so_far", ""))
    w.check("The voice agent was given the application answers", "coach full time" in seen.get("application_answers", ""))
    slots = await w.tool("get_availability", day="2027-01-14", part_of_day="afternoon")
    done = await w.tool("book_appointment", start=slots["slots"][1]["start"])
    await w.end_call([("agent", "Hi Maya, it's Northline Coaching. You texted that Thursday afternoon works best. I have 1 PM on Thursday, does that suit you?"),
                      ("user", "Yes, one is great."), ("agent", "Booked: Thursday, January 14 at 1:00 PM. Talk then, Maya.")], 62)
    now = await w.booked()
    w.check("Booked on the open slot she agreed to", done["ok"] and now and now["start"].isoformat() == w.iso(14, 13))


async def interrupt(w: World) -> None:
    await w.text("Please call me now")
    await w.e.run_callbacks()
    first = asyncio.create_task(w.tool("book_appointment", start=w.iso(13, 10)))  # agent starts booking 10:00...
    again = asyncio.create_task(w.tool("book_appointment", start=w.iso(13, 10)))  # ...and is cut off, so the tool fires twice
    a, b = await asyncio.gather(first, again)
    other = await w.tool("book_appointment", start=w.iso(13, 15))  # she wants 3 PM instead
    moved = await w.tool("reschedule_appointment", start=w.iso(13, 15))
    await w.end_call([("agent", "I can do Wednesday at 10 AM, so I'll book that and send you a", 1), ("user", "Sorry, wait. Three in the afternoon is better."),
                      ("agent", "No problem. I've moved it to Wednesday at 3 PM.")], 48)
    events = [e for e in await w.crm.appointments(w.id) if e["status"] == "confirmed"]
    w.check("The repeated booking request did not create a second appointment", a["ok"] and b.get("already_booked") and len(events) == 1)
    w.check("A second time was refused until the first one was moved", not other["ok"] and "reschedule" in other["error"])
    w.check("The calendar shows only the new time, 3 PM", moved["ok"] and events[0]["start"].isoformat() == w.iso(13, 15))
    w.check("The transcript marks where the agent was interrupted", any(t["interrupted"] for t in w.e.store.turns(w.id)))


async def change_time(w: World) -> None:
    await w.text("Can I do Tuesday at 11am?")
    before = await w.booked()
    await w.crm.book("someone-else", datetime.fromisoformat(w.iso(13, 14)), "Another client")
    taken = await w.text("Sorry, can we move it to Wednesday at 2pm?")
    kept = await w.booked()
    await w.text("Ok, Wednesday at 2:30pm then")
    after = await w.booked()
    w.check("Booked by text for Tuesday at 11 AM", before and before["start"].isoformat() == w.iso(12, 11))
    w.check("A taken slot is not promised, and the old booking is kept", "isn't open" in (taken or "") and "Wednesday" in taken and kept["start"] == before["start"])
    w.check("Moved to Wednesday at 2:30 PM as the same appointment", after["start"].isoformat() == w.iso(13, 14, 30) and after["id"] == before["id"])


async def book_while_queued(w: World) -> None:
    await w.text("Can you call me tomorrow at 10am")
    queued = w.callback()
    w.clock.forward(hours=3)
    await w.crm.book(w.id, datetime.fromisoformat(w.iso(15, 9, 30)), "Booked on the website")  # she books by herself
    stopped = w.callback()
    w.clock.forward(days=1)
    placed = await w.e.run_callbacks()
    w.check("A callback was queued for Tuesday at 10 AM", queued.get("status") == "queued" and queued["due_at"].startswith("2027-01-12T15:00"))
    w.check("Booking on the website cancelled the callback", stopped["status"] == "cancelled")
    w.check("The log says what stopped it", stopped["stopped_by"] == "booking webhook" and "January 15" in stopped["stop_reason"])
    w.check("No call was placed when the time came", placed == 0 and not w.e.voice.calls)


async def missed_webhook(w: World) -> None:
    await w.text("Can you call me tomorrow at 10am")
    w.crm.on_change = None  # GoHighLevel's webhook never arrives
    await w.crm.book(w.id, datetime.fromisoformat(w.iso(15, 9, 30)), "Booked on the website")
    still = w.callback()["status"]
    w.clock.forward(days=1)
    placed = await w.e.run_callbacks()
    w.check("Without the webhook the callback is still in the queue", still == "queued")
    w.check("The check before dialling finds the booking and stops the call", placed == 0 and w.callback()["stopped_by"] == "check before dialling")


async def person(w: World) -> None:
    await w.text("Can you call me tomorrow at 10am")
    reply = await w.text("Hmm, can I talk to a real person instead?")
    silent = await w.text("Hello?")
    w.check("The lead is told a person will reply", "person" in (reply or ""))
    w.check("The team was alerted and the contact is tagged in the CRM", w.e.alerts and "needs-human" in w.crm.contacts[w.id]["tags"])
    w.check("The queued AI call was stopped", w.callback()["stopped_by"] == "handoff")
    w.check("The AI stays silent after the handoff", silent is None)


async def opt_out(w: World) -> None:
    await w.text("Can you call me tomorrow at 10am")
    sent = len(w.crm.sent)
    w.crm.down = True  # must work even while GoHighLevel is down
    await w.text("STOP")
    w.crm.down = False
    w.clock.forward(days=1)
    placed = await w.e.run_callbacks()
    late = await w.text("Tuesday at 11am")
    w.check("The opt-out took effect at once, even with GoHighLevel down", w.e.store.contact(w.id)["opted_out"] == 1)
    w.check("The queued call was stopped", w.callback()["stopped_by"] == "opt-out" and placed == 0)
    w.check("Nothing was sent after STOP", len(w.crm.sent) == sent and late is None)


SCENARIOS = [
    ("handoff", "Text to call, with memory", "She texts, asks for a call, and the voice agent already knows about Thursday.", handoff_with_memory),
    ("interrupt", "Interrupt the agent", "She cuts the agent off while it is booking and wants another time.", interrupt),
    ("change", "Change the time", "She moves her appointment by text. The first time she asks for is taken.", change_time),
    ("queued", "Book separately while a callback is queued", "A call is queued for tomorrow. She books on the website first.", book_while_queued),
    ("missed", "The same, but the webhook never arrives", "GoHighLevel's booking webhook is lost.", missed_webhook),
    ("person", "Ask for a person", "She wants a human while a call is queued.", person),
    ("optout", "Opt out", "She texts STOP while GoHighLevel is down.", opt_out),
]


async def run_one(key: str) -> dict:
    _, title, story, play = next(x for x in SCENARIOS if x[0] == key)
    w = World()
    await play(w)
    return {"key": key, "title": title, "story": story, "passed": all(c["ok"] for c in w.checks), "checks": w.checks,
            "turns": w.e.store.turns(w.id, 200), "callbacks": w.e.store.rows("SELECT * FROM callbacks ORDER BY created_at"),
            "appointments": [{**a, "start": a["start"].isoformat()} for a in await w.crm.appointments(w.id)],
            "audit": w.e.store.audit(w.id), "cost": w.e.store.cost_summary(w.id)}


async def run_all() -> list[dict]:
    return [await run_one(s[0]) for s in SCENARIOS]


async def seed_demo(e: Engine) -> None:
    """A few conversations so the dashboard isn't empty in demo mode. Written by script, through the same engine."""
    crm: MockCRM = e.crm
    for cid, name, phone in (("maya", "Maya Collins", "+12125550143"), ("dev", "Dev Patel", "+12125550171"), ("ruth", "Ruth Okafor", "+12125550119")):
        crm.add_contact(cid, name, phone, ANSWERS)
    await e.on_sms("ruth", "Is this a bot? I'd rather talk to a real person", None)
    await e.on_sms("dev", "Can you call me tomorrow at 11am", None)
    await e.on_sms("maya", "Hi, I filled in the form yesterday", None)


def main() -> None:
    results = asyncio.run(run_all())
    for r in results:
        print(f"\n{'PASS' if r['passed'] else 'FAIL'}  {r['title']}   ${r['cost']['total_usd']:.3f}")
        for c in r["checks"]:
            print(f"   {'ok ' if c['ok'] else 'NO '} {c['what']}")
    out = Path("docs/test-report.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps([{k: r[k] for k in ("title", "passed", "checks", "cost")} for r in results], indent=2) + "\n", encoding="utf-8")
    sys.exit(0 if all(r["passed"] for r in results) else 1)


if __name__ == "__main__":
    main()
