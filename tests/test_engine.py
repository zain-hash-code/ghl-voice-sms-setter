import asyncio
from datetime import datetime, timedelta

import pytest

from setter.crm import CRMError
from setter.engine import sms_segments, wants_stop
from setter.voice import VoiceError


@pytest.mark.parametrize("text", ["STOP", " stop. ", "Unsubscribe", "please stop texting me", "don't call me again", "Take me off your list", "do not contact me"])
def test_stop_is_recognised(text):
    assert wants_stop(text)


@pytest.mark.parametrize("text", ["Can we stop by at 3?", "Please don't cancel my appointment", "cancel my Tuesday call", "I can't stop thinking about it", "call me"])
def test_ordinary_texts_are_not_opt_outs(text):
    assert not wants_stop(text)


def test_sms_segments():
    assert [sms_segments(t) for t in ("a" * 160, "a" * 161, "é" * 160, "’" + "a" * 69, "’" + "a" * 70, "😀" * 35)] == [1, 2, 1, 1, 2, 1]


async def test_two_quick_texts_get_one_reply(w):
    class Slow:
        label, calls = "slow", 0

        async def reply(self, cid, turns, ctx, tools):
            self.calls += 1
            if self.calls == 1:  # a second text lands while the agent is thinking
                w.e.store.add_turn(cid, "sms", "lead", "on Friday", "m2", answered=False)
            return {"text": f"reply {self.calls}", "usage": {"input": 1, "output": 1, "estimated": True}}
    w.e.agent = Slow()
    await w.e.on_sms(w.id, "Can we talk", "m1")
    assert [m["text"] for m in w.crm.sent] == ["reply 2"]


async def test_the_same_webhook_twice_is_answered_once(w):
    p = {"type": "InboundMessage", "messageType": "SMS", "contactId": w.id, "body": "Hi", "messageId": "m1"}
    assert w.e.store.receive("ghl:m1", "ghl", p) and not w.e.store.receive("ghl:m1", "ghl", p)
    assert await w.e.work_inbox() == 1
    await w.e.handle("ghl", p)  # same message under a different webhook id
    assert len(w.crm.sent) == 1


async def test_failed_send_is_not_repeated_by_itself(w):
    real = w.crm.send_sms

    async def broken(cid, text):
        raise CRMError("GoHighLevel 502", 502)
    w.crm.send_sms = broken
    w.e.store.receive("k", "ghl", {"type": "InboundMessage", "contactId": w.id, "body": "Hi", "messageId": "m1"})
    await w.e.work_inbox()
    w.crm.send_sms = real
    w.clock.forward(hours=5)
    await w.e.work_inbox()
    assert w.crm.sent == [] and w.e.alerts
    assert w.e.store.one("SELECT status FROM inbox")["status"] == "failed"


async def test_crm_outage_before_replying_is_retried(w):
    w.crm.down = True
    w.e.store.receive("k", "ghl", {"type": "InboundMessage", "contactId": w.id, "body": "Hi", "messageId": "m1"})
    await w.e.work_inbox()
    w.crm.down = False
    assert await w.e.work_inbox() == 0  # waits first
    w.clock.forward(seconds=20)
    await w.e.work_inbox()
    assert len(w.crm.sent) == 1


async def test_no_call_when_the_crm_cannot_be_checked(w):
    await w.text("call me now")
    w.crm.down = True
    assert await w.e.run_callbacks() == 0 and w.callback()["status"] == "queued"
    w.crm.down = False
    w.clock.forward(minutes=6)
    assert await w.e.run_callbacks() == 1


async def test_calls_wait_for_calling_hours(w):
    w.clock.forward(hours=11)  # 9 PM
    await w.text("call me now")
    assert await w.e.run_callbacks() == 0
    due = datetime.fromisoformat(w.callback()["due_at"]).astimezone(w.crm.tz)
    assert (due.day, due.hour) == (12, 9)


async def test_two_workers_place_one_call(w):
    await w.text("call me now")
    assert sum(await asyncio.gather(w.e.run_callbacks(), w.e.run_callbacks())) == 1
    assert len(w.e.voice.calls) == 1


async def test_unclear_call_failure_is_not_redialled(w):
    async def lost(*a):
        raise VoiceError("No reply from Retell")
    w.e.voice.place_call = lost
    await w.text("call me now")
    await w.e.run_callbacks()
    assert w.callback()["status"] == "failed" and w.e.alerts


async def test_restart_while_dialling_does_not_call_twice(w):
    await w.text("call me now")
    w.e.store.claim_callback(w.callback()["id"])
    w.e.store.recover()
    assert await w.e.run_callbacks() == 0 and w.callback()["stopped_by"] == "restart"


async def test_missed_calls_stop_at_the_limit(w):
    await w.text("call me now")
    for _ in range(4):
        if await w.e.run_callbacks():
            await w.end_call([("agent", "Hello?")], 5, "dial_no_answer")
        w.clock.forward(hours=3)
    assert len(w.e.voice.calls) == 2 and w.callback()["stopped_by"] == "attempt limit"


async def test_asking_for_a_call_about_an_existing_booking_is_allowed(w):
    await w.text("Tuesday at 11am")
    await w.text("call me tomorrow at 9am")
    known = await w.booked()
    await w.crm.move(known["id"], known["start"] + timedelta(hours=1))  # moving it must not cancel the call they asked for
    assert w.callback()["status"] == "queued"


async def test_team_member_reply_silences_the_ai(w):
    await w.text("call me tomorrow at 9am")
    await w.e.handle("ghl", {"type": "OutboundMessage", "contactId": w.id, "userId": "u1", "body": "Hi, Sam here", "messageId": "h1"})
    assert await w.text("Great") is None and w.callback()["stopped_by"] == "takeover"


async def test_earlier_ghl_messages_are_imported_in_order(w):
    w.crm.history[w.id] = [{"id": "old1", "role": "agent", "text": "Thanks for applying!", "at": "2027-01-10T15:00:00+00:00"},
                           {"id": "old2", "role": "lead", "text": "Thursday works", "at": "2027-01-10T15:05:00+00:00"}]
    await w.text("Hello")
    assert [t["text"] for t in w.e.store.turns(w.id)][:3] == ["Thanks for applying!", "Thursday works", "Hello"]


async def test_inbound_call_from_a_known_and_an_unknown_number(w):
    await w.text("call me tomorrow at 9am. Fridays are bad")
    known = await w.e.inbound_call("c1", "+12125550143")
    assert "Fridays are bad" in known["dynamic_variables"]["conversation_so_far"]
    assert all(isinstance(v, str) for v in known["dynamic_variables"].values())
    assert w.callback()["stopped_by"] == "inbound call"
    assert (await w.e.inbound_call("c2", "+13105550100"))["metadata"]["contact_id"] in w.crm.contacts


async def test_cost_uses_retells_figure_when_there_is_one(w):
    call = {"call_id": "c", "metadata": {"contact_id": w.id}, "duration_ms": 60000}
    await w.e.on_call_event("call_ended", call)
    assert w.e.store.cost_summary(w.id)["total_usd"] == pytest.approx(0.149)
    await w.e.on_call_event("call_analyzed", {**call, "call_cost": {"combined_cost": 21}})
    summary = w.e.store.cost_summary(w.id)
    assert summary["total_usd"] == pytest.approx(0.21) and not summary["lines"][0]["estimated"]
