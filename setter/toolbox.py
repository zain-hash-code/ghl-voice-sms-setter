"""The actions the agent can take. SMS and voice use exactly the same ones, so they follow the same rules.

Every tool returns a small dict the model can read. Failures say what to do next instead of raising.
The contact always comes from the server side (the text's sender, the call's metadata), never from the model.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import Settings
from .crm import CRM, CRMError, SlotTaken, upcoming
from .store import Store

STRING = {"type": "string"}

SPECS: list[dict] = [
    {"name": "get_availability",
     "description": "Real open times on the calendar. Call it before offering any time. Offer two or three of the results.",
     "schema": {"type": "object", "properties": {
         "day": {**STRING, "description": "Date as YYYY-MM-DD. Leave out for the next open times."},
         "around": {**STRING, "description": "Local time as HH:MM if they named one. Returns the open times closest to it."},
         "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "any"]}}, "required": []}},
    {"name": "book_appointment",
     "description": "Book an open time the lead has agreed to. `start` must be copied from get_availability.",
     "schema": {"type": "object", "properties": {"start": {**STRING, "description": "Exact start value from get_availability"}}, "required": ["start"]}},
    {"name": "reschedule_appointment",
     "description": "Move the lead's existing appointment to another open time they agreed to.",
     "schema": {"type": "object", "properties": {"start": {**STRING, "description": "Exact start value from get_availability"}}, "required": ["start"]}},
    {"name": "cancel_appointment", "description": "Cancel the lead's appointment, only when they clearly ask for that.",
     "schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "request_call",
     "description": "Have the AI phone the lead, when they ask for a call or agree to one. Continues this same conversation by voice.",
     "schema": {"type": "object", "properties": {"when": {**STRING, "description": "'now', or a local date and time as YYYY-MM-DDTHH:MM"}}, "required": ["when"]}},
    {"name": "handoff_to_person",
     "description": "The lead wants a human, is upset, or asks something you can't answer. Stops the AI for this lead and alerts the team.",
     "schema": {"type": "object", "properties": {"summary": {**STRING, "description": "One or two sentences for the person taking over"}}, "required": ["summary"]}},
    {"name": "opt_out", "description": "The lead doesn't want to be contacted any more. Stops all texts and calls.",
     "schema": {"type": "object", "properties": {}, "required": []}},
]


def say(moment: datetime, tz: str) -> str:
    local = moment.astimezone(ZoneInfo(tz))
    return f"{local:%A, %B} {local.day} at {local.hour % 12 or 12}:{local:%M} {local:%p}"


class Toolbox:
    def __init__(self, settings: Settings, store: Store, crm: CRM, alert: Callable[[str], Awaitable[None]]):
        self.s, self.store, self.crm, self.alert = settings, store, crm, alert
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def run(self, name: str, contact_id: str, args: dict[str, Any], channel: str) -> dict:
        handler = getattr(self, "t_" + name, None)
        if handler is None:
            return {"ok": False, "error": f"Unknown tool {name}"}
        async with self.locks[contact_id]:  # an interrupted agent can fire two bookings at once
            state = self.store.contact(contact_id)
            if state["opted_out"] and name != "opt_out":
                return {"ok": False, "error": "This person opted out. End the conversation politely."}
            try:
                result = await handler(contact_id, args or {}, channel)
            except SlotTaken:
                result = {"ok": False, "error": "That time isn't open. Offer one of these instead.", **await self._nearest(args)}
            except CRMError as exc:
                self.store.log(contact_id, "tool_error", f"{name}: {exc}", channel=channel)
                await self.alert(f"{name} failed for contact {contact_id}: {exc}")
                result = {"ok": False, "error": "The calendar system didn't answer. Say a person will confirm shortly, and don't claim anything was booked or changed."}
            except (ValueError, KeyError) as exc:
                result = {"ok": False, "error": f"Bad arguments: {exc}. Use values from get_availability."}
        self.store.log(contact_id, "tool", name, channel=channel, args=args, result=result)
        return result

    # ------------------------------------------------------------ helpers

    def now(self) -> datetime:
        return self.store.clock()

    async def _nearest(self, args: dict) -> dict:
        wanted = self._start(args).astimezone(ZoneInfo(self.s.timezone))
        try:
            same_day = await self._options(wanted.date().isoformat(), "any", f"{wanted:%H:%M}")
            return same_day if same_day["slots"] else await self._options(None, "any")
        except CRMError:
            return {"slots": []}

    async def _options(self, day: str | None, part: str, around: str | None = None) -> dict:
        tz = ZoneInfo(self.s.timezone)
        if day:
            start = datetime.combine(datetime.fromisoformat(day).date(), time(0), tz)
            end = start + timedelta(days=1)
        else:
            start, end = self.now(), self.now() + timedelta(days=10)
        slots = [s for s in await self.crm.free_slots(max(start, self.now()), end, self.s.timezone)
                 if part == "any" or (s.astimezone(tz).hour < 12) == (part == "morning")]
        if day is None and len(slots) > 6:  # spread the offer over several days instead of six in a row
            by_day: dict = defaultdict(list)
            for s in slots:
                by_day[s.astimezone(tz).date()].append(s)
            slots = sorted(s for group in list(by_day.values())[:3] for s in (group[0], group[len(group) // 2]))
        if around:
            hour, minute = map(int, around.split(":"))
            near = sorted(slots, key=lambda s: abs((s.astimezone(tz).hour - hour) * 60 + s.astimezone(tz).minute - minute))
            slots = sorted(near[:4])
        elif day and len(slots) > 6:  # a sample across the day, not just the earliest times
            slots = [slots[round(i * (len(slots) - 1) / 5)] for i in range(6)]
        return {"slots": [{"start": s.isoformat(), "say": say(s, self.s.timezone)} for s in slots[:6]]}

    def _start(self, args: dict) -> datetime:
        start = datetime.fromisoformat(str(args["start"]))
        return start if start.tzinfo else start.replace(tzinfo=ZoneInfo(self.s.timezone))

    async def _is_open(self, start: datetime) -> bool:
        return start in await self.crm.free_slots(start, start + timedelta(minutes=1), self.s.timezone)

    async def _current(self, contact_id: str) -> dict | None:
        return upcoming(await self.crm.appointments(contact_id), self.now())

    def stop_calls(self, contact_id: str, reason: str, by: str) -> list[str]:
        stopped = self.store.stop_callbacks(contact_id, reason, by)
        for cid in stopped:
            self.store.log(contact_id, "callback_stopped", reason, callback=cid, by=by)
        return stopped

    # -------------------------------------------------------------- tools

    async def t_get_availability(self, contact_id: str, args: dict, channel: str) -> dict:
        found = await self._options(args.get("day"), args.get("part_of_day") or "any", args.get("around"))
        if not found["slots"]:
            return {"ok": True, "slots": [], "note": "Nothing open then.", "next_open": (await self._options(None, "any"))["slots"]}
        return {"ok": True, **found}

    async def t_book_appointment(self, contact_id: str, args: dict, channel: str) -> dict:
        start, current = self._start(args), await self._current(contact_id)
        if current and current["start"] == start:
            return {"ok": True, "already_booked": True, "appointment": say(start, self.s.timezone)}
        if current:
            return {"ok": False, "error": f"They already have {say(current['start'], self.s.timezone)}. To change it, use reschedule_appointment."}
        if not await self._is_open(start):
            raise SlotTaken("not open")
        name = (await self.crm.contact(contact_id))["name"]
        made = await self.crm.book(contact_id, start, f"Intro call: {name or 'new lead'}")
        self.store.log(contact_id, "booked", say(start, self.s.timezone), appointment=made["id"], channel=channel)
        self.stop_calls(contact_id, f"Booked {say(start, self.s.timezone)} by {channel}", "booking")
        return {"ok": True, "appointment": say(start, self.s.timezone)}

    async def t_reschedule_appointment(self, contact_id: str, args: dict, channel: str) -> dict:
        start, current = self._start(args), await self._current(contact_id)
        if not current:
            return {"ok": False, "error": "They have no upcoming appointment. Use book_appointment."}
        if current["start"] == start:
            return {"ok": True, "appointment": say(start, self.s.timezone)}
        if not await self._is_open(start):
            raise SlotTaken("not open")
        await self.crm.move(current["id"], start)
        self.store.log(contact_id, "rescheduled", f"{say(current['start'], self.s.timezone)} to {say(start, self.s.timezone)}", appointment=current["id"], channel=channel)
        return {"ok": True, "was": say(current["start"], self.s.timezone), "appointment": say(start, self.s.timezone)}

    async def t_cancel_appointment(self, contact_id: str, args: dict, channel: str) -> dict:
        current = await self._current(contact_id)
        if not current:
            return {"ok": True, "note": "There was no upcoming appointment."}
        await self.crm.cancel(current["id"])
        self.store.log(contact_id, "cancelled", say(current["start"], self.s.timezone), appointment=current["id"], channel=channel)
        return {"ok": True, "cancelled": say(current["start"], self.s.timezone)}

    def next_call_time(self, wanted: datetime) -> datetime:
        """Move a call into the allowed calling hours."""
        local = max(wanted, self.now()).astimezone(ZoneInfo(self.s.timezone))
        opening = local.replace(hour=self.s.quiet_start, minute=0, second=0, microsecond=0)
        if local < opening:
            return opening
        if local.hour >= self.s.quiet_end:
            return opening + timedelta(days=1)
        return local

    async def t_request_call(self, contact_id: str, args: dict, channel: str) -> dict:
        when = str(args.get("when") or "now")
        wanted = self.now() if when == "now" else self._start({"start": when})
        if wanted > self.now() + timedelta(days=30):
            return {"ok": False, "error": "That is more than 30 days away. Offer an appointment instead."}
        contact = await self.crm.contact(contact_id)
        if not contact["phone"]:
            return {"ok": False, "error": "There is no phone number on file."}
        due, current = self.next_call_time(wanted), await self._current(contact_id)
        saved = self.store.queue_callback(contact_id, contact["phone"], due, f"Asked for a call by {channel}", current["id"] if current else None)
        self.store.log(contact_id, "callback_queued", say(due, self.s.timezone), callback=saved["id"])
        return {"ok": True, "call_at": say(due, self.s.timezone), "note": None if when != "now" or due <= self.now() else "Outside calling hours, so moved to the next allowed time."}

    async def t_handoff_to_person(self, contact_id: str, args: dict, channel: str) -> dict:
        summary = str(args.get("summary") or "The lead asked for a person.")[:600]
        self.store.set_contact(contact_id, paused=1)  # stop the AI first, then tell the CRM
        self.stop_calls(contact_id, "A person is taking over", "handoff")
        self.store.log(contact_id, "handoff", summary, channel=channel)
        contact = self.store.contact(contact_id)
        await self.alert(f"{contact['name'] or contact_id} asked for a person ({channel}): {summary}")
        await self.crm.handoff(contact_id, f"AI setter handed over ({channel}): {summary}")
        return {"ok": True, "note": "The team has been told. Say a person will reply shortly, then stop."}

    async def t_opt_out(self, contact_id: str, args: dict, channel: str) -> dict:
        self.store.set_contact(contact_id, opted_out=1)  # takes effect even if the CRM is down
        self.stop_calls(contact_id, "The lead opted out", "opt-out")
        self.store.log(contact_id, "opted_out", f"by {channel}")
        await self.crm.opt_out(contact_id)
        return {"ok": True, "note": "Done. Confirm once and say goodbye."}
