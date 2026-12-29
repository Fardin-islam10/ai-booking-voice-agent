import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.engine import Engine
from app.main import ROOT, create_app
from app.reader import Context, GroqReader, RuleReader, small_talk

SETTINGS = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
START = datetime(2027, 1, 4, 9, 0)  # a Monday


@pytest.fixture
def engine():
    return Engine(SETTINGS, RuleReader(), clock=lambda: START)


def new_lead(engine, permission=True, phone="+971 50 555 0101"):
    return engine.submit("Sara Demo", phone, "sara@example.com", "Facial treatment", permission)


def say(engine, lead, *texts):
    for text in texts:
        engine.receive(lead, str(uuid4()), text)
    return replies(engine, lead)[-1]


def replies(engine, lead):
    return [m["text"] for m in engine.state(lead)["messages"] if m["sender"] == "bot"]


def status(engine, lead):
    return engine.lead(lead)["status"]


def ready(engine, **kwargs):
    lead = new_lead(engine, **kwargs)
    say(engine, lead, "this week", "first time", "yes")
    return lead


def logged(engine):
    return " ".join(x["text"] for x in engine.state(None)["log"])


def test_form_to_booking_with_two_emails(engine):
    lead = new_lead(engine)
    assert "this week, this month, or later" in replies(engine, lead)[0]
    assert "had this treatment" in say(engine, lead, "this week")
    assert "18 or older" in say(engine, lead, "first time")
    offer = say(engine, lead, "yes")
    assert "1. Monday 4 January, 14:00" in offer and "2. Tuesday 5 January, 10:00" in offer
    assert "Tuesday 5 January, 10:00" in say(engine, lead, "2")
    emails = engine.state(lead)["emails"]
    assert {e["recipient"] for e in emails} == {"sara@example.com", SETTINGS["staff_email"]} and all(e["sent"] for e in emails)
    assert "first time" not in emails[1]["body"] and "treatment before? no" in "".join(e["body"] for e in emails)


def test_several_answers_in_one_message_skip_questions(engine):
    lead = new_lead(engine)
    assert "I have:" in say(engine, lead, "This week please, it's my first time and I'm over 18")


def test_duplicate_message_gets_one_reply(engine):
    lead = new_lead(engine)
    message = str(uuid4())
    engine.receive(lead, message, "this week")
    before = replies(engine, lead)
    engine.receive(lead, message, "this week")
    assert replies(engine, lead) == before and "arrived twice" in logged(engine)


def test_duplicate_form_starts_one_chat(engine):
    first = new_lead(engine)
    assert new_lead(engine, phone="+971-50-555-0101") == first
    assert len(replies(engine, first)) == 1


def test_no_permission_means_no_message_until_given(engine):
    lead = new_lead(engine, permission=False)
    engine.skip_time(600)
    assert replies(engine, lead) == [] and status(engine, lead) == "no_permission"
    new_lead(engine, permission=True)
    assert len(replies(engine, lead)) == 1


def test_stop_ends_everything(engine):
    lead = new_lead(engine)
    say(engine, lead, "STOP")
    count = len(replies(engine, lead))
    say(engine, lead, "hello?")
    engine.skip_time(600)
    assert status(engine, lead) == "stopped" and len(replies(engine, lead)) == count


def test_slot_taken_between_offer_and_choice(engine):
    lead = ready(engine)
    offered = engine.lead(lead)["offered"]
    assert engine.book_for_someone_else(offered[0])
    assert "someone booked that time" in say(engine, lead, "1")
    assert offered[0] not in engine.lead(lead)["offered"] and "Double booking prevented" in logged(engine)
    say(engine, lead, "1")
    assert status(engine, lead) == "booked"


def test_repeated_offer_never_lists_a_taken_time(engine):
    lead = ready(engine)
    taken = engine.lead(lead)["offered"][0]
    engine.book_for_someone_else(taken)
    assert engine.readable(taken) not in say(engine, lead, "banana")


def test_plain_1_2_change_and_cancel_need_no_ai():
    def fail(_):
        raise AssertionError("AI was called")
    r = groq(fail)
    assert r.read("2", Context("offering", [], ["a", "b"], "")).slot == 2
    assert r.read("CANCEL", Context("booked", [], [], "")).intent == "cancel"
    assert r.read("change", Context("booked", [], [], "")).intent == "other_times"


def test_two_people_choosing_the_same_time_at_once(engine):
    a, b = ready(engine), ready(engine, phone="+971 50 555 0102")
    assert engine.lead(a)["offered"] == engine.lead(b)["offered"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda x: engine.receive(x, str(uuid4()), "1"), (a, b)))
    assert sorted((status(engine, a), status(engine, b))) == ["booked", "chatting"]


def test_one_follow_up_and_a_reply_cancels_it(engine):
    lead = new_lead(engine)
    engine.skip_time(59)
    assert len(replies(engine, lead)) == 1
    engine.skip_time(1)
    engine.skip_time(500)
    assert len(replies(engine, lead)) == 2 and "still want to book" in replies(engine, lead)[-1]
    say(engine, lead, "this week")
    assert engine.lead(lead)["follow_up_at"]
    say(engine, lead, "first time", "yes", "1")
    assert engine.lead(lead)["follow_up_at"] is None


def test_email_failure_keeps_booking_and_sends_once_later(engine):
    lead = ready(engine)
    engine.set_email_down(True)
    say(engine, lead, "1")
    assert status(engine, lead) == "booked" and not any(e["sent"] for e in engine.state(lead)["emails"])
    engine.tick()
    engine.set_email_down(False)
    engine.tick()
    emails = engine.state(lead)["emails"]
    assert len(emails) == 2 and all(e["sent"] for e in emails)


@pytest.mark.parametrize("text, message", [
    ("Is laser safe while pregnant?", "medical"), ("I want to talk to a real person", "person"),
    ("my face is swelling after the treatment", "urgent"),
])
def test_a_person_takes_over_and_the_bot_goes_quiet(engine, text, message):
    lead = new_lead(engine)
    assert say(engine, lead, text) == SETTINGS["messages"][message]
    count = len(replies(engine, lead))
    say(engine, lead, "hello?")
    assert status(engine, lead) == "needs_person" and len(replies(engine, lead)) == count
    engine.give_back(lead)
    assert "this week, this month" in replies(engine, lead)[-1]


def test_unclear_twice_goes_to_a_person(engine):
    lead = new_lead(engine)
    assert "didn't catch that" in say(engine, lead, "blue")
    say(engine, lead, "banana")
    assert status(engine, lead) == "needs_person"


@pytest.mark.parametrize("text, kind", [
    ("how are you?", "how_are_you"), ("How are u", "how_are_you"), ("hi, how r u today?", "how_are_you"), ("I'm fine, and you?", "how_are_you"),
    ("Hello!", "hello"), ("good morning", "hello"), ("ok thanks", "thanks"), ("are you a robot?", "who_are_you"), ("Who are you", "who_are_you"),
])
def test_small_talk_is_answered_and_the_booking_goes_on(engine, text, kind):
    line = SETTINGS["messages"][f"chat_{kind}"]
    lead = new_lead(engine)
    for _ in range(3):  # never counts as an unclear reply
        assert say(engine, lead, text) == f"{line}\n{SETTINGS['questions'][0]['ask']}"
    say(engine, lead, "this week", "first time", "yes")
    offered = engine.lead(lead)["offered"]
    reply = say(engine, lead, text)
    assert reply.startswith(line) and "Reply 1 or 2" in reply and engine.lead(lead)["offered"] == offered
    say(engine, lead, "1")
    assert say(engine, lead, text).startswith(line) and status(engine, lead) == "booked"
    assert engine.lead(lead)["notes"] == []


def test_polite_ending_does_not_restart_a_closed_chat(engine):
    lead = new_lead(engine)
    say(engine, lead, "not interested")
    assert say(engine, lead, "thank you") == SETTINGS["messages"]["chat_thanks"] and status(engine, lead) == "closed"
    assert "this week, this month" in say(engine, lead, "hello") and status(engine, lead) == "chatting"


@pytest.mark.parametrize("text", ["how are you treating acne?", "no thanks", "hello, this week please", "how much is it?", "thanks but cancel it"])
def test_real_messages_are_not_mistaken_for_small_talk(text):
    assert small_talk(text) is None


def test_small_talk_needs_no_ai_and_can_come_with_an_answer():
    def fail(_):
        raise AssertionError("AI was called")
    assert groq(fail).read("how are u?", CONTEXT).intent == "how_are_you"
    engine = Engine(SETTINGS, groq(lambda _: groq_says(intent="how_are_you", answers={"timing": "this week"})), clock=lambda: START)
    reply = say(engine, new_lead(engine), "hey, how are things? this week would be good")
    assert reply == f"{SETTINGS['messages']['chat_how_are_you']}\n{SETTINGS['questions'][1]['ask']}"


def test_other_question_is_kept_for_the_team(engine):
    lead = new_lead(engine)
    reply = say(engine, lead, "How much does it cost?")
    assert "passed it to our team" in reply and "this week, this month" in reply
    say(engine, lead, "this week", "first time", "yes", "1")
    assert "How much does it cost?" in "".join(e["body"] for e in engine.state(lead)["emails"])


@pytest.mark.parametrize("answers", [("later", "no", "yes"), ("this week", "no", "no")])
def test_rules_decide_who_can_book(engine, answers):
    lead = new_lead(engine)
    say(engine, lead, *answers)
    assert status(engine, lead) == "not_qualified" and engine.lead(lead)["offered"] == []


def test_asking_for_another_day(engine):
    lead = ready(engine)
    assert say(engine, lead, "Thursday afternoon please").count("Thursday") == 2
    assert "nothing free then" in say(engine, lead, "what about Sunday")


def test_move_then_cancel(engine):
    lead = ready(engine)
    say(engine, lead, "1", "change", "2")
    assert len(engine._all("SELECT * FROM bookings")) == 1
    old = engine._booking(engine.lead(lead))
    say(engine, lead, "cancel")
    assert old in engine.free_slots() and len(engine.state(lead)["emails"]) == 6
    assert "I have" in say(engine, lead, "I want to book again")


def test_pause_stops_replies(engine):
    lead = new_lead(engine)
    engine.set_paused(True)
    say(engine, lead, "this week")
    engine.skip_time(600)
    assert len(replies(engine, lead)) == 1
    engine.set_paused(False)
    assert "had this treatment" in say(engine, lead, "this week")


def test_crash_while_reading_still_gets_a_reply():
    class Broken:
        def read(self, *_):
            raise RuntimeError("boom")

    engine = Engine(SETTINGS, Broken(), clock=lambda: START)
    lead = new_lead(engine)
    assert say(engine, lead, "this week") == SETTINGS["messages"]["problem"] and status(engine, lead) == "needs_person"


def test_customer_text_is_never_used_as_a_template(engine):
    lead = engine.submit("{email} {slots}", "+971505550109", "x@example.com", "Facial treatment", True)
    assert replies(engine, lead)[0].startswith("Hi {email},")


CONTEXT = Context("qualifying", SETTINGS["questions"], [], "When?")


def groq(handler):
    return GroqReader("test", "Read.", http=httpx.Client(transport=httpx.MockTransport(handler)))


def groq_says(**found):
    content = {"intent": "answer", "answers": {}, "slot": None, "day": None, "part": None, **found}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}],
                                     "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


def test_ai_is_not_sent_an_empty_answer_list():
    sent = []
    groq(lambda r: sent.append(json.loads(r.content)) or groq_says(intent="cancel")).read("x", Context("booked", [], [], ""))
    assert "answers" not in sent[0]["response_format"]["json_schema"]["schema"]["properties"]


def test_ai_values_outside_the_options_are_dropped():
    r = groq(lambda _: groq_says(answers={"timing": "this week", "adult": "maybe", "hacked": "yes"}, slot=9)).read("x", CONTEXT)
    assert r.answers == {"timing": "this week"} and r.slot is None and r.by == "ai"


@pytest.mark.parametrize("response", [httpx.Response(429), httpx.Response(200, text="oops"), groq_says(intent="hack")])
def test_rules_take_over_when_the_ai_fails(response):
    r = groq(lambda _: response).read("this week", CONTEXT)
    assert r.by == "rules" and r.answers == {"timing": "this week"}


def test_web_demo_keeps_visitors_apart():
    client = TestClient(create_app(SETTINGS, RuleReader()))
    a, b = str(uuid4()), str(uuid4())
    form = {"name": "Sara", "phone": "+971505550101", "email": "s@example.com", "service": "Facial treatment", "permission": True}
    assert len(client.post("/api/form", json={"demo": a, **form}).json()["messages"]) == 1
    assert client.post("/api/action", json={"demo": b, "do": "state"}).json()["lead"] is None
    assert client.post("/api/message", json={"demo": b, "id": str(uuid4()), "text": "hi"}).status_code == 409
    assert client.post("/api/form", json={"demo": b, **form, "email": "bad"}).status_code == 422
    assert client.post("/api/action", json={"demo": a, "do": "restart"}).json()["lead"] is None
    assert client.get("/%2e%2e/settings.json").status_code == 404
