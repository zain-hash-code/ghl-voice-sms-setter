# Voice + SMS appointment setter for GoHighLevel

An AI setter that texts and calls leads, remembers both, and books real open slots on the GoHighLevel calendar. If the lead books by any route, the next call is stopped, and the log says why.

> Own demo project by Zain Ul Abideen, built with Claude. Not client work.

## Demo
▶️ **Loom with real call audio (3 min):** _add link after recording_

🎬 **Demo video:** [docs/demo.mp4](docs/demo.mp4) · **Case study:** [CASE_STUDY.md](CASE_STUDY.md) · **Test report:** [docs/test-report.json](docs/test-report.json)

![A booking on the website stops the queued call](docs/stopped-call.png)
*One of the seven client tests: a call is queued, she books on the website, and the call is stopped.*

## What it does
- **One memory for both channels.** The voice agent starts each call with the text history and application answers from GoHighLevel, so it can say "you texted that Thursday works best".
- **Books only real slots.** Times come from the live calendar and are checked again at booking. One lead never gets two appointments, even when a tool call is repeated.
- **Stops calls that no longer make sense.** A booking, a handoff, a team member's reply, an inbound call or an opt-out cancels the queued call. Everything is checked in GoHighLevel once more right before dialling, so a lost webhook doesn't matter.
- **Hands off to a person** when asked: the AI goes silent, the contact is tagged and noted, and Slack gets a summary.
- **Handles STOP without the model.** Opt-outs are matched in code, work at once, and work while GoHighLevel is down.
- **Cost per conversation:** voice minutes, text segments and Claude tokens, using Retell's own figure once it arrives.

![Interrupting the agent](docs/dashboard.png)

## The client's tests
`python -m setter.scenarios` runs these through the real booking rules, call queue and checks, with a **simulated phone line, simulated calendar and scripted lines**.

| Test | Result | Estimated cost |
|---|---|---|
| Text to call, with memory of the texts (1 min call) | passed | $0.20 |
| Interrupt the agent while it is booking (48 s call) | passed | $0.14 |
| Change the time by text, first choice taken | passed | $0.06 |
| Book separately while a callback is queued | passed | $0.02 |
| The same, but the webhook never arrives | passed | $0.02 |
| Ask for a person | passed | $0.05 |
| Opt out while GoHighLevel is down | passed | $0.04 |

Costs are **estimates**: public rates (Retell $0.149/min, Claude Sonnet 5.6 $2/$10 per million tokens, SMS $0.0083 per segment, Dec 2026) times the test's minutes, segments and estimated tokens. Carrier fees are extra.

**Not tested yet:** live calls and a live GoHighLevel account. The API requests follow the current documentation and are tested against a fake network. Do the checklist below before using it with real leads.

## How it fits together
```
Lead's text → GoHighLevel → signed webhook (or n8n) → inbox (saved before answering)
                                                        → Claude + tools → reply through GoHighLevel
"Call me" → callback queue → check GoHighLevel again → Retell call → the same tools
Booked anywhere → webhook → queued call cancelled, with the reason
```
```
setter/toolbox.py     the 7 actions, shared by voice and SMS
setter/engine.py      webhooks, replies, callback queue, the check before dialling, costs
setter/agent.py       Claude with tools, or a labelled offline mock
setter/crm.py         GoHighLevel API v2 client and the local mock
setter/voice.py       Retell calls and signatures
setter/scenarios.py   the client's tests
n8n/                  two importable workflows
```
Python 3.11+ · FastAPI · SQLite · Claude Messages API · Retell · GoHighLevel API v2 · n8n

## Run it (no accounts needed)
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest                                      # 51 tests
uvicorn setter.service:create_app --factory --port 8010
```
Open http://localhost:8010, text as the lead, then open **Client tests**. With `ANTHROPIC_API_KEY` set, Claude writes the texts and the token cost is real.

## Go live
1. **GoHighLevel:** in a test sub-account create a calendar and a Private Integration Token (scopes are listed in `setter/crm.py`). Fill in the `GHL_` values, `WEBHOOK_SECRET` and `DASHBOARD_PASSWORD` in `.env`.
2. **Host it** with https: `docker compose up -d --build` behind a reverse proxy.
3. **Webhooks:** point a marketplace app's InboundMessage, OutboundMessage, AppointmentCreate, AppointmentUpdate and ContactDndUpdate webhooks to `/webhooks/ghl`. Or import [`n8n/ghl-texts-and-bookings.json`](n8n/ghl-texts-and-bookings.json) and use GoHighLevel's Custom Webhook action.
4. **Retell:** `python scripts/setup_retell.py --url https://your-address --transfer-to +12125550100` creates the agent. Set the number's inbound webhook to `/retell/inbound`.
5. **Check with your own phone:** run the seven tests above for real before adding leads.

The service refuses to start with a live CRM and no secrets. GoHighLevel's signing key changed on 21 December 2026; the new key is built in and later ones are looked up by id.

## Rules for calling people
Calls are limited to 9:00 to 20:00 by default, with at most 2 attempts. Many countries require written consent before AI calls or marketing texts. Check the rules that apply to your leads before going live.

## n8n
Both workflows were run in n8n 2.50: a text and a booking sent through the first one reached the service and cancelled a queued call, and the health alert fired when the service was down (with its Slack step stubbed). Replace `host.docker.internal` with your service address and add a Header Auth credential with `X-Webhook-Secret`.

## Limits
- One calendar and one sub-account per running copy.
- SQLite with one worker process. For several workers, move the queue to Postgres.
- If sending a text fails in an unclear way, it is **not** repeated automatically. It waits in the dashboard for a person, because a double text is worse than a late one.
