# Booking assistant with voice (demo)

**Live demo:** https://ai-booking-voice-agent.onrender.com

The first visit can take about a minute, because the free server sleeps when nobody is using it.

Turns a website form into a booked visit. The customer types or talks in their own words. The assistant asks
the clinic's questions, checks who can book, offers free times, books one, and writes an email to the customer and the team.

Lumen Skin Clinic is made up. The chat, calendar and emails are simulated on the page, so no real messages are sent.
This is a portfolio demo, not client work.

## Start it

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run.py
```

Open http://localhost:8020. For the voice agent, use Chrome or Edge and allow the microphone.

## What it handles

| Problem | What happens |
|---|---|
| The same message arrives twice | One reply only |
| The same person sends the form twice | One record, one chat |
| Two people want the same time | The database allows one; the other gets new times |
| No permission to message | Nothing is sent, and the team is told |
| Customer says STOP | No more messages |
| Small talk, such as "how are you?" | A short friendly reply, then back to the booking |
| Medical or urgent question | Passed to a person, never answered by the assistant |
| No reply | One follow-up after 60 minutes, cancelled when the customer replies |
| Email service is down | The booking stays, and the emails are sent later |
| AI is down or over its limit | Keyword rules read the message instead |

The AI only turns the customer's words into data. Every sentence the customer gets is in `settings.json`, so it can't
invent a price or a promise.

## Change it

Edit `settings.json` and restart: questions, who can book, opening days, times and all messages. For a new
question, add the words customers use for each option. They are the backup when the AI is off.

## Voice

The voice agent uses the browser's own voice and speech recognition, so it costs nothing extra. In Chrome and Edge, the browser
sends the microphone sound to its maker's service to turn it into text. It does not answer real phone calls. That
needs a paid phone service connected to the same booking logic.

## Check it

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python eval\run_eval.py
```

The first tests the booking logic for free. The second checks 16 customer messages with 16 AI calls.

## Before using it for a real client

Connect WhatsApp, a real calendar and an email service in place of the simulated ones, save to a database file, and
run `Engine.tick()` every minute for follow-ups and email retries.

## Files

| File | Job |
|---|---|
| `settings.json` | Questions, rules, times and messages |
| `app/reader.py` | Understands a customer's message |
| `app/engine.py` | Booking logic, follow-ups and emails |
| `app/main.py` | Web server for the demo |
| `static/voice.js` | Speaking and listening |
| `static/index.html` | The demo page |
