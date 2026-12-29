"""The booking assistant: from web form, through chat, to a booked visit.

Everything is saved in SQLite. The database itself refuses a second booking for the
same time and a second copy of the same message, so duplicates cannot slip through.
"""
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .reader import DAYS, SMALL_TALK, Context, Reading

log = logging.getLogger("booking")

SCHEMA = """
CREATE TABLE leads (
  id TEXT PRIMARY KEY, phone TEXT NOT NULL UNIQUE, name TEXT NOT NULL, email TEXT NOT NULL, service TEXT NOT NULL,
  permission INTEGER NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'qualifying',
  answers TEXT NOT NULL DEFAULT '{}', offered TEXT NOT NULL DEFAULT '[]', seen TEXT NOT NULL DEFAULT '[]',
  unclear INTEGER NOT NULL DEFAULT 0, follow_up_at TEXT, notes TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE messages (id TEXT PRIMARY KEY, lead_id TEXT NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE bookings (slot TEXT PRIMARY KEY, lead_id TEXT UNIQUE);
CREATE TABLE emails (
  id INTEGER PRIMARY KEY, lead_id TEXT NOT NULL, kind TEXT NOT NULL, slot TEXT NOT NULL, recipient TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  UNIQUE (lead_id, kind, slot)
);
CREATE TABLE log (id INTEGER PRIMARY KEY, at TEXT NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL);
"""

STOP = re.compile(r"^\W*(stop|unsubscribe|stop (messaging|texting|contacting) me|remove me)\W*$", re.I)
URGENT = re.compile(
    r"\b(can'?t breathe|trouble breathing|(face|throat|lips?) (is |are )?(swelling|swollen)|severe (pain|burn\w*)|emergency|bleeding|fainted)\b", re.I
)
ACTIVE = ("chatting", "booked")


class Engine:
    def __init__(self, settings: dict, reader, path: str = ":memory:", clock=None):
        self.settings, self.reader = settings, reader
        self.zone = ZoneInfo(settings["timezone"])
        self._clock = clock or (lambda: datetime.now(self.zone).replace(tzinfo=None))
        self.skipped = timedelta()
        self.paused = self.email_down = False
        self.usage = {"ai_calls": 0, "rule_reads": 0, "tokens_in": 0, "tokens_out": 0}
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------- small helpers ----------

    def now(self) -> datetime:
        return self._clock() + self.skipped

    def _all(self, sql, *args) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def lead(self, lead_id: str) -> dict:
        row = self._all("SELECT * FROM leads WHERE id = ?", lead_id)[0]
        return row | {k: json.loads(row[k]) for k in ("answers", "offered", "seen", "notes")}

    def _set(self, lead: dict, **changes) -> None:
        lead.update(changes)
        columns = ", ".join(f"{k} = ?" for k in changes)
        values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in changes.values()]
        self.db.execute(f"UPDATE leads SET {columns} WHERE id = ?", (*values, lead["id"]))

    def note(self, text: str, level: str = "info") -> None:
        self.db.execute("INSERT INTO log(at, level, text) VALUES (?, ?, ?)", (self.now().isoformat(), level, text))

    def readable(self, slot: str) -> str:
        t = datetime.fromisoformat(slot)
        return f"{t:%A} {t.day} {t:%B}, {t:%H:%M}"

    def _say(self, lead: dict, *keys_or_text: str, wait_for_reply: bool = False, **values) -> None:
        templates = self.settings["messages"]
        parts = [templates.get(k, k) for k in keys_or_text]
        fill = {"{name}": lead["name"].split()[0], "{service}": lead["service"], "{email}": lead["email"],
                "{address}": self.settings["address"], **{f"{{{k}}}": v for k, v in values.items()}}
        text = re.sub("|".join(map(re.escape, fill)), lambda m: fill[m[0]], "\n".join(parts))
        self.db.execute("INSERT INTO messages VALUES (?, ?, 'bot', ?, ?)", (str(uuid4()), lead["id"], text, self.now().isoformat()))
        due = (self.now() + timedelta(minutes=self.settings["follow_up_minutes"])).isoformat() if wait_for_reply else None
        self._set(lead, follow_up_at=due)

    # ---------- web form ----------

    def submit(self, name: str, phone: str, email: str, service: str, permission: bool) -> str:
        with self.lock:
            phone = re.sub(r"[^\d+]", "", phone)
            known = self._all("SELECT id FROM leads WHERE phone = ?", phone)
            if known:
                lead = self.lead(known[0]["id"])
                if permission and lead["status"] == "no_permission":
                    self._set(lead, permission=1, status="chatting")
                    self.note("The same person sent the form again, now with permission. Chat started.")
                    self._welcome(lead)
                else:
                    self.note("Same phone number sent the form again. Kept one record and sent no second welcome.", "blocked")
                return lead["id"]
            lead_id = str(uuid4())
            self.db.execute(
                "INSERT INTO leads(id, phone, name, email, service, permission, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (lead_id, phone, name, email, service, int(permission), "chatting" if permission else "no_permission"),
            )
            self.note(f"New form from {name}. Customer record created.")
            if permission:
                self._welcome(self.lead(lead_id))
            else:
                self.note("No permission to message, so nothing was sent. Left for the team.", "blocked")
            return lead_id

    def _welcome(self, lead: dict) -> None:
        if self.paused:
            self.note("The assistant is paused, so the welcome was not sent. Left for the team.", "blocked")
            self._set(lead, status="needs_person")
            return
        self._say(lead, "welcome", self.settings["questions"][0]["ask"], wait_for_reply=True)
        self.note("Welcome message sent. Follow-up planned in case there is no reply.")

    # ---------- incoming messages ----------

    def receive(self, lead_id: str, message_id: str, text: str) -> None:
        with self.lock:
            added = self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?, ?, 'customer', ?, ?)", (message_id, lead_id, text, self.now().isoformat())
            ).rowcount
            if not added:
                self.note("The same message arrived twice. The second copy was ignored.", "blocked")
                return
            lead = self.lead(lead_id)
            if lead["follow_up_at"]:
                self._set(lead, follow_up_at=None)
                self.note("Customer replied, so the planned follow-up was cancelled.")
            if STOP.match(text):
                if lead["status"] != "stopped":
                    self._set(lead, status="stopped")
                    self._say(lead, "stopped")
                    self.note("Customer opted out. No more messages will be sent.", "blocked")
                return
            if lead["status"] in ("stopped", "no_permission"):
                self.note("Message saved. The assistant may not reply to this customer.", "blocked")
                return
            if self.paused:
                self.note("The assistant is paused. Message saved for the team.", "blocked")
                return
            if URGENT.search(text):
                if lead["status"] != "needs_person":
                    self._hand_over(lead, "urgent", "Urgent message. The team was alerted.")
                return
            if lead["status"] == "needs_person":
                self.note("A person is handling this chat. Message saved for the team.")
                return
            try:
                self._respond(lead, text)
            except Exception:
                log.exception("Could not handle a message")
                self._hand_over(lead, "problem", "A step failed. The customer got an apology and the team was alerted.")

    def _hand_over(self, lead: dict, message: str, reason: str) -> None:
        self._set(lead, status="needs_person")
        self._say(lead, message)
        self.note(reason, "person")

    def _open_questions(self, lead: dict) -> list[dict]:
        return [q for q in self.settings["questions"] if q["id"] not in lead["answers"]]

    def _respond(self, lead: dict, text: str) -> None:
        was_closed = lead["status"] == "closed"
        if was_closed:  # a new message after "no thanks" or a cancelled visit starts again
            self._set(lead, status="chatting", stage="offering" if not self._open_questions(lead) else "qualifying")
        questions = self._open_questions(lead) if lead["stage"] == "qualifying" else []
        last = self._all("SELECT text FROM messages WHERE lead_id = ? AND sender = 'bot' ORDER BY rowid DESC LIMIT 1", lead["id"])
        r: Reading = self.reader.read(text, Context(
            lead["stage"], questions, [self.readable(s) for s in lead["offered"]], last[0]["text"] if last else ""))
        self.usage["ai_calls" if r.by == "ai" else "rule_reads"] += 1
        self.usage["tokens_in"] += r.tokens_in
        self.usage["tokens_out"] += r.tokens_out
        self.note(f"Read by {'AI' if r.by == 'ai' else 'keyword rules'}: {self._describe(r)}")

        if r.intent == "stop":
            self._set(lead, status="stopped")
            self._say(lead, "stopped")
            self.note("Customer opted out. No more messages will be sent.", "blocked")
        elif r.intent == "medical_question":
            self._hand_over(lead, "medical", "Medical question. The assistant did not answer and passed it to the team.")
        elif r.intent == "talk_to_person":
            self._hand_over(lead, "person", "Customer asked for a person.")
        elif r.intent in SMALL_TALK and not (r.answers or r.slot or r.day):
            self._chat(lead, r.intent, was_closed)
        elif lead["stage"] == "qualifying":
            self._qualify(lead, r, text)
        elif lead["stage"] == "offering":
            self._choose(lead, r, text)
        else:
            self._after_booking(lead, r, text)

    def _chat(self, lead: dict, kind: str, was_closed: bool) -> None:
        """Answer small talk, then return to where the booking was."""
        self._set(lead, unclear=0)
        line = f"chat_{kind}"
        if was_closed and kind in ("thanks", "goodbye"):  # a polite ending does not start the booking again
            self._set(lead, status="closed")
            self._say(lead, line)
        elif lead["stage"] == "booked":
            if kind in ("thanks", "goodbye"):
                self._say(lead, line)
            else:
                self._say(lead, line, "already_booked", slot=self.readable(self._booking(lead)))
        elif kind == "goodbye":
            self._say(lead, line, wait_for_reply=lead["status"] == "chatting")
        elif lead["stage"] == "offering":
            self._repeat_offer(lead, [line])
        elif questions := self._open_questions(lead):
            self._say(lead, line, questions[0]["ask"], wait_for_reply=True)
        else:
            self._say(lead, line)

    @staticmethod
    def _describe(r: Reading) -> str:
        parts = [r.intent.replace("_", " ")]
        parts += [f"{k.replace('_', ' ')} = {v}" for k, v in r.answers.items()]
        parts += [f"time {r.slot}"] if r.slot else []
        parts += [x for x in (r.day, r.part) if x]
        return ", ".join(parts)

    def _prefix(self, lead: dict, r: Reading, text: str) -> list[str] | None:
        """What to say before repeating ourselves. None means a person has taken over."""
        if r.intent == "other_question":
            self._set(lead, notes=[*lead["notes"], text])
            self.note("Question saved for the team to answer.", "person")
            return ["question_noted"]
        self._set(lead, unclear=lead["unclear"] + 1)
        if lead["unclear"] >= self.settings["unclear_replies_before_person"]:
            self._hand_over(lead, "person", "Two unclear replies in a row. Passed to the team.")
            return None
        return ["unclear"]

    def _qualify(self, lead: dict, r: Reading, text: str) -> None:
        if r.intent == "cancel":
            self._decline(lead)
            return
        prefix = []
        if r.answers:
            self._set(lead, answers=lead["answers"] | r.answers, unclear=0)
            if r.intent in ("how_are_you", "who_are_you"):  # small talk and an answer in one message
                prefix = [f"chat_{r.intent}"]
        if r.intent == "other_question" or not r.answers:
            prefix = self._prefix(lead, r, text)
            if prefix is None:
                return
        remaining = self._open_questions(lead)
        if remaining:
            self._say(lead, *prefix, remaining[0]["ask"], wait_for_reply=True)
            return
        failed = [q["id"] for q in self.settings["questions"] if "accept" in q and lead["answers"][q["id"]] not in q["accept"]]
        if failed:
            self._set(lead, status="not_qualified")
            self._say(lead, *prefix, "not_qualified")
            self.note(f"Does not fit the booking rules ({', '.join(failed)}). Left for the team.", "blocked")
            return
        self.note("All questions answered. Customer can book.")
        self._set(lead, stage="offering")
        self._offer(lead, "offer", r.day, r.part, prefix)

    def _decline(self, lead: dict) -> None:
        self._set(lead, status="closed", offered=[])
        self._say(lead, "declined")
        self.note("Customer does not want to book now.")

    # ---------- times and bookings ----------

    def free_slots(self) -> list[str]:
        s = self.settings
        first = self.now() + timedelta(hours=s["earliest_hours_ahead"])
        taken = {b["slot"] for b in self._all("SELECT slot FROM bookings")}
        slots = []
        for n in range(s["days_ahead"] + 1):
            day = self.now().date() + timedelta(days=n)
            if DAYS[day.weekday()] in s["open_days"]:
                slots += [f"{day}T{t}" for t in s["visit_times"]]
        return [x for x in slots if datetime.fromisoformat(x) >= first and x not in taken]

    def _offer(self, lead: dict, message: str, day=None, part=None, prefix=()) -> None:
        free = self.free_slots()
        if not free:
            self._hand_over(lead, "no_slots", "No free times left. Passed to the team.")
            return

        def fits(slot):
            t = datetime.fromisoformat(slot)
            return (not day or DAYS[t.weekday()] == day) and (not part or (t.hour < 12) == (part == "morning"))

        matching = [s for s in free if fits(s)]
        if (day or part) and not matching:
            message = "offer_none_then"
        pool = matching or free
        unseen = [s for s in pool if s not in lead["seen"]] or pool
        chosen = unseen[:1]
        # A second time on another day gives a more useful choice, unless they asked for one day.
        second = [s for s in unseen[1:] if day or s[:10] != chosen[0][:10]] or unseen[1:]
        chosen += second[:1]
        self._set(lead, offered=chosen, seen=[*lead["seen"], *chosen])
        lines = "\n".join(f"{i}. {self.readable(s)}" for i, s in enumerate(chosen, 1))
        self._say(lead, *prefix, message, wait_for_reply=True, slots=lines)
        self.note(f"Checked the calendar and offered {len(chosen)} free time{'s' if len(chosen) > 1 else ''}.")

    def _choose(self, lead: dict, r: Reading, text: str) -> None:
        if r.intent in ("choose_slot", "answer", *SMALL_TALK) and r.slot and r.slot <= len(lead["offered"]):
            self._book(lead, lead["offered"][r.slot - 1])
        elif r.intent == "other_times" or r.day or r.part:
            self._set(lead, unclear=0)
            self._offer(lead, "offer_other", r.day, r.part)
        elif r.intent == "cancel":
            if self._booking(lead):
                self._cancel(lead)
            else:
                self._decline(lead)
        elif not lead["offered"]:
            self._offer(lead, "offer")
        else:
            prefix = self._prefix(lead, r, text)
            if prefix is None:
                return
            self._repeat_offer(lead, prefix)

    def _repeat_offer(self, lead: dict, prefix: list[str]) -> None:
        if not lead["offered"] or set(lead["offered"]) - set(self.free_slots()):
            self._offer(lead, "offer_other", prefix=prefix)
        else:
            lines = "\n".join(f"{i}. {self.readable(s)}" for i, s in enumerate(lead["offered"], 1))
            self._say(lead, *prefix, "offer_other", wait_for_reply=True, slots=lines)

    def _booking(self, lead: dict) -> str | None:
        rows = self._all("SELECT slot FROM bookings WHERE lead_id = ?", lead["id"])
        return rows[0]["slot"] if rows else None

    def _book(self, lead: dict, slot: str) -> None:
        old = self._booking(lead)
        try:
            if slot not in self.free_slots():
                raise sqlite3.IntegrityError("no longer free")
            if old:  # moving a visit is one step, so the old time is only freed when the new one is secured
                self.db.execute("UPDATE bookings SET slot = ? WHERE lead_id = ?", (slot, lead["id"]))
            else:
                self.db.execute("INSERT INTO bookings VALUES (?, ?)", (slot, lead["id"]))
        except sqlite3.IntegrityError:
            self.note(f"{self.readable(slot)} was taken in the meantime. Double booking prevented.", "blocked")
            self._offer(lead, "slot_taken")
            return
        self._set(lead, status="booked", stage="booked", offered=[], unclear=0)
        self._say(lead, "booked", slot=self.readable(slot))
        self.note(f"{'Moved the visit to' if old else 'Booked'} {self.readable(slot)}.", "done")
        self._write_emails(lead, slot, "moved" if old else "booked")

    def _cancel(self, lead: dict) -> None:
        slot = self._booking(lead)
        self.db.execute("DELETE FROM bookings WHERE lead_id = ?", (lead["id"],))
        self._set(lead, status="closed", stage="offering", offered=[], seen=[])
        self._say(lead, "cancelled")
        self.note(f"Visit cancelled. {self.readable(slot)} is free again.")
        self._write_emails(lead, slot, "cancelled")

    def _after_booking(self, lead: dict, r: Reading, text: str) -> None:
        if r.intent == "cancel":
            self._cancel(lead)
        elif r.intent == "other_times" or r.day:
            self._set(lead, stage="offering", seen=[])
            self._offer(lead, "offer_other", r.day, r.part)
        else:
            prefix = self._prefix(lead, r, text) if r.intent == "other_question" else []
            self._say(lead, *prefix, "already_booked", slot=self.readable(self._booking(lead)))

    # ---------- emails and follow-ups ----------

    def _write_emails(self, lead: dict, slot: str, kind: str) -> None:
        s, when = self.settings, f"{self.readable(slot)} ({self.settings['timezone']} time)"
        title = {"booked": "Your consultation is booked", "moved": "Your consultation has moved", "cancelled": "Your consultation is cancelled"}[kind]
        labels = {q["id"]: q["ask"].removeprefix("Last one: ") for q in s["questions"]}
        answers = "\n".join(f"- {labels[k][0].upper()}{labels[k][1:]} {v}" for k, v in lead["answers"].items())
        questions = "\n".join(f"- {n}" for n in lead["notes"]) or "- none"
        customer = f"Hi {lead['name']},\n\n{title}.\n\nWhen: {when}\nLength: {s['visit_minutes']} minutes\nWhere: {s['business']}, {s['address']}\nAbout: {lead['service']}"
        staff = (f"Customer: {lead['name']}\nPhone: {lead['phone']}\nEmail: {lead['email']}\nInterested in: {lead['service']}\n"
                 f"When: {when}\n\nWhat they told us:\n{answers}\n\nQuestions to answer:\n{questions}")
        for who, to, subject, body in (("customer", lead["email"], title, customer),
                                       ("staff", s["staff_email"], f"Visit {kind}: {lead['name']}, {self.readable(slot)}", staff)):
            self.db.execute("INSERT OR IGNORE INTO emails(lead_id, kind, slot, recipient, subject, body) VALUES (?, ?, ?, ?, ?, ?)",
                            (lead["id"], f"{who}-{kind}", slot, to, subject, body))
        self.send_emails()

    def send_emails(self) -> None:
        waiting = self._all("SELECT id FROM emails WHERE sent = 0")
        if not waiting:
            return
        if self.email_down:
            self.db.execute("UPDATE emails SET attempts = attempts + 1 WHERE sent = 0")
            self.note(f"Email service is not working. {len(waiting)} emails kept and will be sent again later. The booking is safe.", "error")
            return
        self.db.execute("UPDATE emails SET sent = 1, attempts = attempts + 1 WHERE sent = 0")
        self.note(f"{len(waiting)} emails sent: {'customer and team' if len(waiting) == 2 else 'all waiting ones'}.", "done")

    def tick(self) -> None:
        """Run regularly: sends due follow-ups and retries waiting emails."""
        with self.lock:
            for row in self._all("SELECT id FROM leads WHERE follow_up_at IS NOT NULL AND follow_up_at <= ?", self.now().isoformat()):
                lead = self.lead(row["id"])
                if self.paused:
                    continue
                if lead["status"] in ACTIVE:
                    self._say(lead, "follow_up")  # only one: no new follow-up is planned until they reply
                    self.note("No reply, so one follow-up was sent.")
            self.send_emails()

    # ---------- controls used by the team or the demo page ----------

    def skip_time(self, minutes: int) -> None:
        with self.lock:
            self.skipped += timedelta(minutes=minutes)
            self.note(f"Demo: {minutes} minutes passed.")
            self.tick()

    def set_paused(self, on: bool) -> None:
        with self.lock:
            self.paused = on
            self.note("The team paused the assistant." if on else "The team switched the assistant back on.")

    def set_email_down(self, on: bool) -> None:
        with self.lock:
            self.email_down = on
            self.note("Demo: email service switched off." if on else "Demo: email service is back.")
            self.send_emails() if not on else None

    def book_for_someone_else(self, slot: str) -> bool:
        with self.lock:
            if slot not in self.free_slots():
                return False
            self.db.execute("INSERT INTO bookings VALUES (?, NULL)", (slot,))
            self.note(f"Demo: another customer booked {self.readable(slot)}.")
            return True

    def give_back(self, lead_id: str) -> None:
        with self.lock:
            lead = self.lead(lead_id)
            if lead["status"] != "needs_person":
                return
            self._set(lead, status="booked" if lead["stage"] == "booked" else "chatting", unclear=0)
            self.note("The team gave the chat back to the assistant.")
            if lead["stage"] == "qualifying":
                self._say(lead, self._open_questions(lead)[0]["ask"], wait_for_reply=True)
            elif lead["stage"] == "offering":
                self._offer(lead, "offer_other")

    def state(self, lead_id: str | None) -> dict:
        with self.lock:
            lead = self.lead(lead_id) if lead_id else None
            mine = self._booking(lead) if lead else None
            taken = {b["slot"] for b in self._all("SELECT slot FROM bookings")}
            free = self.free_slots()
            days = sorted({s[:10] for s in [*free, *taken]})[:5]
            calendar = [{
                "day": f"{datetime.fromisoformat(d):%a} {datetime.fromisoformat(d).day} {datetime.fromisoformat(d):%b}",
                "times": [{"slot": f"{d}T{t}", "time": t, "state":
                           "yours" if f"{d}T{t}" == mine else "taken" if f"{d}T{t}" in taken else
                           "offered" if lead and f"{d}T{t}" in lead["offered"] else "free" if f"{d}T{t}" in free else "past"}
                          for t in self.settings["visit_times"]],
            } for d in days]
            return {
                "now": f"{self.now():%a %H:%M}", "paused": self.paused, "email_down": self.email_down, "usage": self.usage,
                "ai": hasattr(self.reader, "model"),
                "lead": lead and {k: lead[k] for k in ("name", "phone", "service", "status", "stage", "answers", "offered", "notes")}
                | {"follow_up_at": lead["follow_up_at"] and lead["follow_up_at"][11:16], "booking": mine and self.readable(mine)},
                "questions": len(self.settings["questions"]),
                "messages": self._all("SELECT id, sender, text, substr(at, 12, 5) AS at FROM messages WHERE lead_id = ? ORDER BY rowid", lead_id),
                "emails": self._all("SELECT recipient, subject, body, sent, attempts FROM emails ORDER BY id DESC"),
                "calendar": calendar,
                "log": self._all("SELECT id, substr(at, 12, 5) AS at, level, text FROM log ORDER BY id DESC LIMIT 60"),
            }
