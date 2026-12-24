"""Request shapes for GoHighLevel, Retell and Claude, checked against a fake network."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from setter.agent import ClaudeAgent, to_messages
from setter.config import Settings
from setter.crm import CRMError, GHL, SlotTaken
from setter.voice import Retell, VoiceError, read_transcript

NOW = datetime(2027, 1, 11, 15, 0, tzinfo=timezone.utc)


def ghl(handler):
    return GHL("tok", "loc1", "cal1", transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr("setter.crm.asyncio.sleep", instant)
    monkeypatch.setattr("setter.agent.asyncio.sleep", instant)


async def test_free_slots():
    def handler(r):
        assert r.url.path == "/calendars/cal1/free-slots" and r.headers["version"] == "v4" and r.headers["authorization"] == "Bearer tok"
        assert int(r.url.params["endDate"]) - int(r.url.params["startDate"]) <= 31 * 86400 * 1000
        return httpx.Response(200, json={"2027-01-12": {"slots": ["2027-01-12T11:00:00-05:00", "2027-01-12T10:00:00-05:00"]}, "traceId": "x"})
    slots = await ghl(handler).free_slots(NOW, NOW + timedelta(days=60), "America/New_York")
    assert [s.hour for s in slots] == [10, 11]


async def test_booking_never_skips_the_slot_check():
    def handler(r):
        body = json.loads(r.content)
        assert body["ignoreFreeSlotValidation"] is False and body["contactId"] == "c1" and body["locationId"] == "loc1"
        return httpx.Response(400, json={"message": "The slot you have selected is no longer available."})
    with pytest.raises(SlotTaken):
        await ghl(handler).book("c1", NOW, "Intro")


async def test_writes_are_not_repeated_after_a_server_error_but_reads_are():
    seen = []

    def handler(r):
        seen.append(r.method)
        return httpx.Response(502, json={"message": "bad gateway"})
    with pytest.raises(CRMError):
        await ghl(handler).send_sms("c1", "Hi")
    assert seen == ["POST"]
    with pytest.raises(CRMError):
        await ghl(handler).contact("c1")
    assert seen.count("GET") == 4


async def test_rate_limits_are_waited_out():
    answers = iter([429, 429, 201])
    out = await ghl(lambda r: httpx.Response(next(answers), json={"messageId": "m1"})).send_sms("c1", "Hi")
    assert out == "m1"


async def test_appointment_times_without_a_zone_are_local():
    data = {"events": [{"id": "a", "contactId": "c", "startTime": "2027-01-12 11:00:00", "appointmentStatus": "confirmed"},
                       {"id": "b", "contactId": "c", "startTime": "2027-01-12T16:00:00Z", "appoinmentStatus": "cancelled"}]}
    a, b = await ghl(lambda r: httpx.Response(200, json=data)).appointments("c")
    assert a["start"] == b["start"] and b["status"] == "cancelled"


async def test_retell_call_payload_and_unclear_failures():
    def ok(r):
        body = json.loads(r.content)
        assert r.url.path == "/v2/create-phone-call" and body["to_number"] == "+1" and body["metadata"] == {"contact_id": "c"}
        return httpx.Response(201, json={"call_id": "call_1"})
    assert await Retell("k", "a", "+2", httpx.MockTransport(ok)).place_call("+1", {}, {"contact_id": "c"}) == "call_1"

    def timeout(r):
        raise httpx.ReadTimeout("slow")
    with pytest.raises(VoiceError) as e:
        await Retell("k", "a", "+2", httpx.MockTransport(timeout)).place_call("+1", {}, {})
    assert not e.value.safe_to_retry


def test_interruption_is_read_from_word_timings():
    call = {"transcript_object": [
        {"role": "agent", "content": "I can do Tuesday at", "words": [{"start": 0, "end": 3.0}]},
        {"role": "user", "content": "No, Wednesday", "words": [{"start": 2.4, "end": 3.5}]},
        {"role": "agent", "content": "Sure", "words": [{"start": 4, "end": 4.5}]}]}
    assert [t["interrupted"] for t in read_transcript(call)] == [True, False, False]


async def test_claude_uses_tools_and_reports_real_usage(w):
    replies = iter([
        {"content": [{"type": "tool_use", "id": "t1", "name": "book_appointment", "input": {"start": w.iso(12, 11)}}], "usage": {"input_tokens": 100, "output_tokens": 20}},
        {"content": [{"type": "text", "text": "You're booked for Tuesday at 11."}], "usage": {"input_tokens": 150, "output_tokens": 15}}])
    bodies = []

    def handler(r):
        bodies.append(json.loads(r.content))
        return httpx.Response(200, json=next(replies))
    w.e.agent = ClaudeAgent(Settings(), httpx.MockTransport(handler))
    assert await w.text("Tuesday 11 please") == "You're booked for Tuesday at 11."
    assert (await w.booked())["start"].isoformat() == w.iso(12, 11)
    assert bodies[1]["messages"][-1]["content"][0]["tool_use_id"] == "t1"
    line = next(x for x in w.e.store.cost_summary(w.id)["lines"] if x["kind"] == "Claude")
    assert line["quantity"] == 285 and not line["estimated"] and line["usd"] == pytest.approx((250 * 2 + 35 * 10) / 1e6)


def test_history_always_alternates_and_starts_with_the_lead():
    t = [{"role": r, "channel": "sms", "text": r} for r in ("agent", "agent", "lead", "person", "lead")]
    roles = [m["role"] for m in to_messages(t)]
    assert roles == ["user", "assistant", "user", "assistant", "user"]
