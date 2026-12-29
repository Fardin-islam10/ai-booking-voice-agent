"""Turns a customer's free-text message into data: answers, intent and chosen time.

The AI only reads. Every word the customer receives comes from settings.json, so
the AI cannot invent a price or promise. If the AI is off, slow or over its limit,
simple keyword rules read the message instead.
"""
import json
import logging
import os
import re
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("booking")

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
INTENTS = ["answer", "choose_slot", "other_times", "cancel", "medical_question", "other_question",
           "talk_to_person", "stop", "unclear"]

# Small talk gets a friendly fixed reply. A message that is only small talk is recognised here, without the AI.
_YOU = r"(?:you|u|ya)"
SMALL_TALK = {
    "how_are_you": rf"how(?: are| r|'?re) {_YOU}(?: doing| feeling)?|how(?:'s| is|s) (?:it going|everything|your day(?: going)?)"
                   rf"|how do {_YOU} do|what'?s up|(?:(?:i'?m |i am )?(?:good|fine|great|well)(?: thanks| thank you)? )?(?:and|how about|what about) {_YOU}",
    "who_are_you": rf"(?:who|what) (?:are|r) {_YOU}|who is this|what(?:'s| is|s) your name"
                   rf"|(?:are|r) {_YOU} (?:an? )?(?:real|human|robot|bot|ai|machine|person|real person|real human)",
    "thanks": r"(?:ok |okay |great |perfect )?(?:thanks|thank (?:you|u)|thx|ty)(?: so much| very much| a lot)?",
    "goodbye": r"(?:ok |okay )?(?:good ?bye|bye(?: bye)?|see (?:you|u|ya)(?: later| soon)?|good ?night|have a (?:nice|good|great) day)",
    "hello": r"(?:hi|hello|hey|hiya|salam|assalamu? ?alaikum|good (?:morning|afternoon|evening))(?: there)?",
}
INTENTS += SMALL_TALK


def small_talk(text: str) -> str | None:
    t = " ".join(re.sub(r"[^\w\s']", " ", text.lower().replace("\u2019", "'")).split())
    for kind, pattern in SMALL_TALK.items():
        if re.fullmatch(rf"(?:{SMALL_TALK['hello']} )?(?:{pattern})(?: today| now| then)?", t):
            return kind
    return None


@dataclass
class Reading:
    intent: str = "unclear"
    answers: dict[str, str] = field(default_factory=dict)
    slot: int | None = None  # 1 or 2
    day: str | None = None
    part: str | None = None  # morning or afternoon
    by: str = "rules"
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class Context:
    stage: str  # qualifying, offering or booked
    open_questions: list[dict]  # the first one is the question just asked
    offered: list[str]  # readable times, in order
    last_message: str


def _has(pattern: str, text: str) -> bool:
    return re.search(rf"\b(?:{pattern})\b", text) is not None


class RuleReader:
    def read(self, text: str, context: Context) -> Reading:
        if kind := small_talk(text):
            return Reading(intent=kind)
        t = text.lower().replace("\u2019", "'").strip()
        r = Reading()
        for question in context.open_questions:
            for option, phrases in question["options"].items():
                if any(_has(re.escape(p), t) for p in [*phrases, *([option] if option not in ("yes", "no") else [])]):
                    r.answers[question["id"]] = option
                    break
        if context.open_questions:
            first = context.open_questions[0]
            if {"yes", "no"} <= first["options"].keys():
                if re.match(r"(yes|yeah|yep|yup|sure|i am|i have|y)\b", t):
                    r.answers.setdefault(first["id"], "yes")
                elif re.match(r"(no|nope|nah|not yet|never|i'm not|n)\b", t):
                    r.answers.setdefault(first["id"], "no")
        r.day = next((d for d in DAYS if _has(d.lower() + "s?", t)), None)
        r.part = next((p for p in ("morning", "afternoon") if _has(p, t)), None)
        number = re.match(r"\W*(?:option |number |the )?(1|2|first|second)\b(?! ?(?:pm|am|:|o'clock))", t)
        if context.stage == "offering" and number:
            r.slot = 1 if number[1] in ("1", "first") else 2

        if _has(r"doctor|safe|side effects?|pregnan\w*|medication|medicine|allerg\w*|does it hurt|rash", t):
            r.intent = "medical_question"
        elif _has(r"human|real person|someone|agent|talk to|speak to|call me", t):
            r.intent = "talk_to_person"
        elif _has(r"cancel|can't make it|no thanks|not interested|don't want", t):
            r.intent = "cancel"
        elif r.slot:
            r.intent = "choose_slot"
        elif context.stage != "qualifying" and (
            r.day or r.part or _has(r"change|resched\w*|move|other|another|different|neither|none", t)
        ):
            r.intent = "other_times"
        elif r.answers:
            r.intent = "answer"
        elif "?" in t:
            r.intent = "other_question"
        return r


class GroqReader:
    URL = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self, key: str, instructions: str, model: str = "openai/gpt-oss-120b", http: httpx.Client | None = None):
        self.model = model
        self.instructions = instructions
        self.rules = RuleReader()
        self._http = http or httpx.Client(timeout=15)
        self._headers = {"Authorization": f"Bearer {key}"}

    def read(self, text: str, context: Context) -> Reading:
        exact = context.stage != "qualifying" and re.fullmatch(r"\W*(1|2|change|cancel)\W*", text, re.I)
        if exact or small_talk(text):
            return self.rules.read(text, context)  # already clear, so no AI call is needed
        try:
            return self._read(text, context)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
            log.warning("AI reading failed, using rules instead: %s: %s", type(error).__name__, str(error)[:200])
            return self.rules.read(text, context)

    def _read(self, text: str, context: Context) -> Reading:
        def maybe(options):
            return {"type": ["string", "null"], "enum": [*options, None]}

        def exact(properties):
            return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}

        answers = {q["id"]: maybe(q["options"]) for q in context.open_questions}
        schema = exact({
            "intent": {"type": "string", "enum": [i for i in INTENTS if answers or i != "answer"]},
            **({"answers": exact(answers)} if answers else {}),  # the AI service refuses an empty object
            "slot": {"type": ["integer", "null"], "enum": [1, 2, None]},
            "day": maybe(DAYS),
            "part": maybe(["morning", "afternoon"]),
        })
        facts = {
            "stage": context.stage,
            "our_last_message": context.last_message,
            "open_questions": [{"id": q["id"], "ask": q["ask"], "options": list(q["options"])} for q in context.open_questions],
            "current_question": context.open_questions[0]["id"] if context.open_questions else None,
            "offered_times": {str(i): s for i, s in enumerate(context.offered, 1)},
        }
        response = self._http.post(self.URL, headers=self._headers, json={
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.instructions},
                {"role": "user", "content": f"{json.dumps(facts, ensure_ascii=False)}\n\nCustomer message:\n{text}"},
            ],
            "max_completion_tokens": 700,
            "reasoning_effort": "low",
            "response_format": {"type": "json_schema", "json_schema": {"name": "reading", "strict": True, "schema": schema}},
        })
        if response.status_code != 200:
            raise ValueError(f"status {response.status_code}: {response.text[:300]}")
        data = response.json()
        found = json.loads(data["choices"][0]["message"]["content"])
        if found["intent"] not in INTENTS:
            raise ValueError("unknown intent")
        options = {q["id"]: q["options"] for q in context.open_questions}
        return Reading(
            intent=found["intent"],
            answers={k: v for k, v in found.get("answers", {}).items() if k in options and v in options[k]},
            slot=found["slot"] if found["slot"] in (1, 2) else None,
            day=found["day"] if found["day"] in DAYS else None,
            part=found["part"] if found["part"] in ("morning", "afternoon") else None,
            by="ai", tokens_in=data["usage"]["prompt_tokens"], tokens_out=data["usage"]["completion_tokens"],
        )


def reader_from_settings(instructions: str) -> RuleReader | GroqReader:
    key = os.getenv("GROQ_API_KEY", "").strip()
    return GroqReader(key, instructions, os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b") if key else RuleReader()
