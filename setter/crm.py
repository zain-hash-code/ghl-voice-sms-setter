"""The CRM behind the agent: GoHighLevel's API v2, or a local mock with the same behaviour."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

ACTIVE = {"new", "confirmed", "booked", "active"}


class CRMError(Exception):
    """The CRM refused or is down."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class SlotTaken(CRMError):
    pass


class CRM(Protocol):
    name: str

    async def contact(self, contact_id: str) -> dict: ...
    async def find_by_phone(self, phone: str) -> dict | None: ...
    async def create_contact(self, phone: str) -> dict: ...
    async def messages(self, contact_id: str, limit: int = 20) -> list[dict]: ...
    async def send_sms(self, contact_id: str, text: str) -> str: ...
    async def free_slots(self, start: datetime, end: datetime, tz: str) -> list[datetime]: ...
    async def appointments(self, contact_id: str) -> list[dict]: ...
    async def book(self, contact_id: str, start: datetime, title: str) -> dict: ...
    async def move(self, appointment_id: str, start: datetime) -> dict: ...
    async def cancel(self, appointment_id: str) -> dict: ...
    async def opt_out(self, contact_id: str) -> None: ...
    async def handoff(self, contact_id: str, note: str) -> None: ...


def upcoming(appointments: list[dict], now: datetime) -> dict | None:
    live = [a for a in appointments if a["status"] in ACTIVE and a["start"] > now]
    return min(live, key=lambda a: a["start"]) if live else None


# ---------------------------------------------------------------- GoHighLevel


class GHL:
    """Thin client for the endpoints this app needs.

    Scopes for the Private Integration Token: contacts.readonly, contacts.write, calendars.readonly,
    calendars/events.readonly, calendars/events.write, conversations.readonly, conversations/message.readonly,
    conversations/message.write.
    """

    name = "gohighlevel"

    def __init__(self, token: str, location_id: str, calendar_id: str, version: str = "v4",
                 tz: str = "America/New_York", transport: httpx.AsyncBaseTransport | None = None):
        self.location_id, self.calendar_id, self.tz = location_id, calendar_id, ZoneInfo(tz)
        self.http = httpx.AsyncClient(base_url="https://services.leadconnectorhq.com", timeout=20, transport=transport,
                                      headers={"Authorization": f"Bearer {token}", "Version": version, "Accept": "application/json"})

    async def _call(self, method: str, path: str, **kw: Any) -> dict:
        """Retry rate limits always, and server errors only for reads: a failed write may still have happened."""
        for attempt in range(4):
            try:
                res = await self.http.request(method, path, **kw)
            except httpx.ConnectError as exc:  # never reached GHL, so safe to repeat
                if attempt == 3:
                    raise CRMError(f"GoHighLevel is unreachable: {exc}") from exc
            except httpx.TransportError as exc:
                if method != "GET" or attempt == 3:
                    raise CRMError(f"No reply from GoHighLevel: {exc}") from exc
            else:
                again = res.status_code == 429 or (res.status_code >= 500 and method == "GET")
                if not again or attempt == 3:
                    break
            await asyncio.sleep(min(8, 0.5 * 2 ** attempt))
        if res.status_code >= 400:
            try:
                detail = res.json().get("message", res.text)
            except ValueError:
                detail = res.text[:200]
            if isinstance(detail, list):
                detail = "; ".join(map(str, detail))
            raise CRMError(f"GoHighLevel {res.status_code}: {detail}", res.status_code)
        return res.json() if res.content else {}

    @staticmethod
    def _contact(c: dict) -> dict:
        answers = {f.get("name") or f.get("fieldKey") or f.get("id"): f.get("value") for f in c.get("customFields") or [] if f.get("value")}
        return {"id": c["id"], "name": " ".join(filter(None, (c.get("firstName"), c.get("lastName")))) or c.get("contactName") or "",
                "phone": c.get("phone") or "", "email": c.get("email") or "", "timezone": c.get("timezone") or "",
                "dnd": bool(c.get("dnd")) or any((c.get("dndSettings") or {}).get(k, {}).get("status") in ("active", "permanent")
                                                 for k in ("SMS", "Call")),
                "tags": c.get("tags") or [], "answers": answers}

    async def contact(self, contact_id: str) -> dict:
        return self._contact((await self._call("GET", f"/contacts/{contact_id}"))["contact"])

    async def find_by_phone(self, phone: str) -> dict | None:
        found = (await self._call("GET", "/contacts/search/duplicate", params={"locationId": self.location_id, "number": phone})).get("contact")
        return await self.contact(found["id"]) if found else None

    async def create_contact(self, phone: str) -> dict:
        made = await self._call("POST", "/contacts/upsert", json={"locationId": self.location_id, "phone": phone, "source": "AI phone line"})
        return self._contact(made["contact"])

    async def messages(self, contact_id: str, limit: int = 20) -> list[dict]:
        convs = (await self._call("GET", "/conversations/search", params={"locationId": self.location_id, "contactId": contact_id})).get("conversations") or []
        if not convs:
            return []
        data = await self._call("GET", f"/conversations/{convs[0]['id']}/messages", params={"limit": limit})
        items = (data.get("messages") or {}).get("messages") or []
        out = [{"id": m["id"], "role": "lead" if m.get("direction") == "inbound" else "agent", "text": m.get("body") or "", "at": m.get("dateAdded")}
               for m in items if m.get("body") and "CALL" not in str(m.get("messageType", ""))]
        return sorted(out, key=lambda m: m["at"] or "")

    async def send_sms(self, contact_id: str, text: str) -> str:
        return (await self._call("POST", "/conversations/messages", json={"type": "SMS", "contactId": contact_id, "message": text}))["messageId"]

    async def free_slots(self, start: datetime, end: datetime, tz: str) -> list[datetime]:
        end = min(end, start + timedelta(days=30))  # GHL allows at most 31 days
        data = await self._call("GET", f"/calendars/{self.calendar_id}/free-slots", params={
            "startDate": int(start.timestamp() * 1000), "endDate": int(end.timestamp() * 1000), "timezone": tz})
        slots = [datetime.fromisoformat(s) for day in data.values() if isinstance(day, dict) for s in day.get("slots") or []]
        return sorted(s for s in slots if start <= s < end)

    def _appointment(self, a: dict) -> dict:
        start = datetime.fromisoformat(str(a["startTime"]).replace("Z", "+00:00"))
        if start.tzinfo is None:  # list endpoints return the location's local time
            start = start.replace(tzinfo=self.tz)
        return {"id": a["id"], "contact_id": a.get("contactId", ""), "start": start, "title": a.get("title") or "",
                "status": (a.get("appointmentStatus") or a.get("appoinmentStatus") or "confirmed").lower()}

    async def appointments(self, contact_id: str) -> list[dict]:
        events = (await self._call("GET", f"/contacts/{contact_id}/appointments")).get("events") or []
        return [self._appointment(e) for e in events if not e.get("deleted")]

    async def book(self, contact_id: str, start: datetime, title: str) -> dict:
        body = {"calendarId": self.calendar_id, "locationId": self.location_id, "contactId": contact_id,
                "startTime": start.isoformat(), "title": title, "appointmentStatus": "confirmed", "ignoreFreeSlotValidation": False}
        try:
            return self._appointment(await self._call("POST", "/calendars/events/appointments", json=body))
        except CRMError as exc:
            if exc.status in (400, 422) and "slot" in str(exc).lower():
                raise SlotTaken(str(exc), exc.status) from exc
            raise

    async def move(self, appointment_id: str, start: datetime) -> dict:
        try:
            return self._appointment(await self._call("PUT", f"/calendars/events/appointments/{appointment_id}",
                                                      json={"startTime": start.isoformat(), "ignoreFreeSlotValidation": False}))
        except CRMError as exc:
            if exc.status in (400, 422) and "slot" in str(exc).lower():
                raise SlotTaken(str(exc), exc.status) from exc
            raise

    async def cancel(self, appointment_id: str) -> dict:
        return self._appointment(await self._call("PUT", f"/calendars/events/appointments/{appointment_id}", json={"appointmentStatus": "cancelled"}))

    async def opt_out(self, contact_id: str) -> None:
        off = {"status": "active", "message": "Lead asked to stop", "code": "STOP"}
        await self._call("PUT", f"/contacts/{contact_id}", json={"dndSettings": {"SMS": off, "Call": off}})
        await self._call("POST", f"/contacts/{contact_id}/tags", json={"tags": ["ai-opted-out"]})

    async def handoff(self, contact_id: str, note: str) -> None:
        await self._call("POST", f"/contacts/{contact_id}/tags", json={"tags": ["ai-paused", "needs-human"]})
        await self._call("POST", f"/contacts/{contact_id}/notes", json={"body": note})


# ----------------------------------------------------------------- local mock


class MockCRM:
    """In-memory CRM with a real calendar: weekday slots on the hour and half hour, taken once booked."""

    name = "mock"

    def __init__(self, tz: str, clock):
        self.tz, self.clock = ZoneInfo(tz), clock
        self.contacts: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.history: dict[str, list[dict]] = {}
        self.notes: list[dict] = []
        self.on_change = None  # set by the app: delivers the webhook GHL would send
        self.down = False

    def _up(self) -> None:
        if self.down:
            raise CRMError("GoHighLevel 503: service unavailable (simulated)", 503)

    def add_contact(self, contact_id: str, name: str, phone: str, answers: dict | None = None) -> dict:
        self.contacts[contact_id] = {"id": contact_id, "name": name, "phone": phone, "email": "", "timezone": "",
                                     "dnd": False, "tags": [], "answers": answers or {}}
        return self.contacts[contact_id]

    async def contact(self, contact_id: str) -> dict:
        self._up()
        if contact_id not in self.contacts:
            raise CRMError("Contact not found", 404)
        return json.loads(json.dumps(self.contacts[contact_id]))

    async def find_by_phone(self, phone: str) -> dict | None:
        self._up()
        return next((c for c in self.contacts.values() if c["phone"] == phone), None)

    async def create_contact(self, phone: str) -> dict:
        self._up()
        return self.add_contact("c_" + uuid.uuid4().hex[:8], "", phone)

    async def messages(self, contact_id: str, limit: int = 20) -> list[dict]:
        self._up()
        return self.history.get(contact_id, [])[-limit:]

    async def send_sms(self, contact_id: str, text: str) -> str:
        self._up()
        mid = "msg_" + uuid.uuid4().hex[:10]
        self.sent.append({"id": mid, "contact_id": contact_id, "text": text})
        return mid

    async def free_slots(self, start: datetime, end: datetime, tz: str) -> list[datetime]:
        self._up()
        taken = {e["start"] for e in self.events.values() if e["status"] in ACTIVE}
        out, day = [], start.astimezone(self.tz).date()
        while day <= end.astimezone(self.tz).date():
            if day.weekday() < 5:
                for half in range(18, 34):  # 9:00 to 16:30
                    slot = datetime.combine(day, datetime.min.time(), self.tz) + timedelta(minutes=30 * half)
                    if start <= slot < end and slot > self.clock() + timedelta(hours=1) and slot not in taken:
                        out.append(slot)
            day += timedelta(days=1)
        return out

    async def appointments(self, contact_id: str) -> list[dict]:
        self._up()
        return [dict(e) for e in self.events.values() if e["contact_id"] == contact_id]

    async def _check(self, start: datetime) -> None:
        if start not in await self.free_slots(start, start + timedelta(minutes=1), str(self.tz)):
            raise SlotTaken("The slot you have selected is no longer available.", 400)

    async def _changed(self, kind: str, event: dict) -> None:
        if self.on_change:
            await self.on_change(kind, dict(event))

    async def book(self, contact_id: str, start: datetime, title: str) -> dict:
        self._up()
        await self._check(start)
        event = {"id": "apt_" + uuid.uuid4().hex[:8], "contact_id": contact_id, "start": start, "title": title, "status": "confirmed"}
        self.events[event["id"]] = event
        await self._changed("AppointmentCreate", event)
        return dict(event)

    async def move(self, appointment_id: str, start: datetime) -> dict:
        self._up()
        if self.events[appointment_id]["start"] != start:
            await self._check(start)
        self.events[appointment_id]["start"] = start
        await self._changed("AppointmentUpdate", self.events[appointment_id])
        return dict(self.events[appointment_id])

    async def cancel(self, appointment_id: str) -> dict:
        self._up()
        self.events[appointment_id]["status"] = "cancelled"
        await self._changed("AppointmentUpdate", self.events[appointment_id])
        return dict(self.events[appointment_id])

    async def opt_out(self, contact_id: str) -> None:
        self._up()
        self.contacts[contact_id]["dnd"] = True
        self.contacts[contact_id]["tags"].append("ai-opted-out")

    async def handoff(self, contact_id: str, note: str) -> None:
        self._up()
        self.contacts[contact_id]["tags"] += ["ai-paused", "needs-human"]
        self.notes.append({"contact_id": contact_id, "body": note})
