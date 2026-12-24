# Case study: voice + SMS appointment setter for GoHighLevel

> Own demo project by Zain Ul Abideen, built with Claude. Not client work.

An AI setter that remembers a lead's texts when it calls, books real open slots, and stops the next call as soon as the lead books by any route.

▶️ [Demo video (52 s)](docs/demo.mp4)

## Problem
Coaches and sales teams use separate tools for texts and AI calls. The caller asks for things the lead already texted, and people who booked on the website still get a "want to book?" call.

## What I built
1. One set of actions for SMS and voice: availability, book, move, cancel, request a call, hand off, opt out
2. A voice agent that starts with the text history and application answers from GoHighLevel
3. A callback queue that any booking, handoff or opt-out cancels, with the reason logged
4. A last check in GoHighLevel right before dialling, for when a webhook is lost
5. A dashboard with texts, calls, bookings and stopped calls in one thread, plus the cost of each conversation
6. The client's own tests as a button and a command

## Results
Seven acceptance tests on a simulated phone line and calendar, 24 Dec 2026. The booking rules, queue and checks are the real ones.

| Measure | Result |
|---|---|
| Client tests passed | 7 of 7 |
| Automated tests | 51 |
| Estimated cost, texts only | $0.02 to $0.06 |
| Estimated cost with a 1-minute call | about $0.20 |

![A booking stops the queued call](docs/stopped-call.png)

## Upwork fields
- **Title** (37/40): AI voice + SMS setter for GoHighLevel
- **Role:** Sole developer, own demo project (not client work)
- **Description** (493/600): An AI setter for GoHighLevel that texts and calls leads with one shared memory. If a lead texts "Thursday afternoon", the call starts there. It books only open slots, moves appointments, hands off to a person and honours STOP at once. When a lead books anywhere, the queued AI call is cancelled and the log shows why. It passes seven acceptance tests on a simulated phone line, including interrupting the agent and booking while a callback is queued. Built with Claude, Retell, n8n and Python.
- **Skills:** GoHighLevel, AI Voice Agent, Claude API, n8n, Python
