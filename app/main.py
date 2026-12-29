"""Web server for the demo page. Every visitor gets a private copy of the assistant."""
import json
import logging
import time
from collections import OrderedDict, defaultdict, deque
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import Engine
from .reader import reader_from_settings

ROOT = Path(__file__).resolve().parent.parent
MAX_DEMOS = 200
log = logging.getLogger("booking")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class Demo(BaseModel):
    demo: UUID


class Form(Demo):
    name: str = Field(max_length=80, pattern=r"\S")
    phone: str = Field(max_length=30, pattern=r"(\d\D*){7}")
    email: str = Field(max_length=120, pattern=r"^\S+@\S+\.\S+$")
    service: str = Field(max_length=80)
    permission: bool


class Message(Demo):
    id: UUID
    text: str = Field(max_length=600, pattern=r"\S")


class Action(Demo):
    do: Literal["state", "skip_hour", "pause", "unpause", "email_off", "email_on", "take_slot", "give_back", "restart"]
    slot: str | None = Field(default=None, max_length=20)


def create_app(settings: dict | None = None, reader=None) -> FastAPI:
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT.parent / "support-chatbot" / ".env")  # shares the free AI key with the first demo
    settings = settings or json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
    reader = reader or reader_from_settings(settings["reading_instructions"])
    log.info("Messages are read by: %s", getattr(reader, "model", "keyword rules only"))
    demos: OrderedDict[str, dict] = OrderedDict()
    recent: dict[str, deque] = defaultdict(deque)
    lock = Lock()
    app = FastAPI(title="Booking assistant demo", docs_url=None, redoc_url=None, openapi_url=None)

    def get(demo: UUID) -> dict:
        with lock:
            key = str(demo)
            if key not in demos:
                demos[key] = {"engine": Engine(settings, reader), "lead": None}
                if len(demos) > MAX_DEMOS:
                    demos.popitem(last=False)
            demos.move_to_end(key)
            return demos[key]

    def view(d: dict) -> dict:
        return d["engine"].state(d["lead"])

    def limit(request: Request) -> None:
        """40 messages per visitor in 5 minutes, to protect the AI limit."""
        with lock:
            now, times = time.monotonic(), recent[request.client.host if request.client else ""]
            while times and times[0] < now - 300:
                times.popleft()
            if len(times) >= 40:
                raise HTTPException(429, "Too many messages. Please wait a few minutes.")
            times.append(now)

    @app.post("/api/form")
    def form(body: Form):
        if body.service not in settings["services"]:
            raise HTTPException(422, "Choose a treatment from the list.")
        d = get(body.demo)
        d["lead"] = d["engine"].submit(body.name.strip(), body.phone, body.email, body.service, body.permission)
        return view(d)

    @app.post("/api/message")
    def message(body: Message, request: Request):
        d = get(body.demo)
        if not d["lead"]:
            raise HTTPException(409, "This demo has restarted. Send the form again.")
        limit(request)
        d["engine"].receive(d["lead"], str(body.id), body.text.strip())
        return view(d)

    @app.post("/api/action")
    def action(body: Action):
        if body.do == "restart":
            with lock:
                demos.pop(str(body.demo), None)
        d = get(body.demo)
        engine = d["engine"]
        if body.do == "skip_hour":
            engine.skip_time(settings["follow_up_minutes"])
        elif body.do in ("pause", "unpause"):
            engine.set_paused(body.do == "pause")
        elif body.do in ("email_off", "email_on"):
            engine.set_email_down(body.do == "email_off")
        elif body.do == "take_slot" and body.slot:
            engine.book_for_someone_else(body.slot)
        elif body.do == "give_back" and d["lead"]:
            engine.give_back(d["lead"])
        return view(d)

    @app.get("/api/services")
    def services():
        return {"business": settings["business"], "services": settings["services"]}

    @app.get("/")
    def home():
        return FileResponse(ROOT / "static" / "index.html")

    app.mount("/", StaticFiles(directory=ROOT / "static"))
    return app
