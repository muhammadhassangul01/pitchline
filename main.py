import asyncio
import copy
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import FormData
from supabase import Client, create_client
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import VoiceResponse

from brain.engine import (
    EvalResult,
    evaluate_turn,
    guard_interrogator_reply,
    guard_voice_reply,
    spoken_reply_chunks,
    stream_shark_reply,
)
from brain.memory import (
    fetch_caller_memory,
    format_repeat_suspect_memory,
    get_cached_caller_memory,
    remember_caller_memory,
    save_caller_memory,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pitchline")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "static" / "index.html"
MAX_TURN_LENGTH = 2_000
LEADERBOARD_TIMEOUT_SECONDS = 5
_SUMMARY_OUTCOME = re.compile(
    r"\s*,?\s*(?:and\s+)?(?:successfully\s+)?"
    r"(?:(?:the\s+)?founder\s+)?(?:officially\s+)?"
    r"(?:accepted\s+(?:(?:Elena|the investor)'s\s+|the\s+)?(?:offer|deal|investment)|"
    r"closed\s+(?:a|the)\s+deal(?:\s+with\s+\w+)?|"
    r"(?:received|secured)\s+(?:funding|an investment)|"
    r"(?:was|were)\s+(?:funded|rejected)|"
    r"(?:was|were)\s+(?:cleared|granted\s+federal\s+immunity)|"
    r"federal\s+immunity\s+was\s+granted|"
    r"an?\s+arrest\s+warrant\s+was\s+issued|"
    r"(?:investors|Elena)\s+(?:declined|rejected)\b.*)"
    r"(?:[.!?].*)?$",
    re.IGNORECASE,
)
_INCOMPLETE_CURRENCY_TAIL = re.compile(
    r"\$\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:k|m|b|thousand|million|billion))?\s*$",
    re.IGNORECASE,
)
_ACCEPTANCE_RE = re.compile(
    r"^\s*(?:(?:yes|yeah|yep|absolutely)[.!?,\s]+)?"
    r"(?:yes|yeah|yep|absolutely|deal|agreed|"
    r"i accept(?: the offer)?|i'm in|im in|"
    r"let['’]?s do it|lock it in|accept(?: the offer)?)"
    r"[.!?,\s]*$",
    re.IGNORECASE,
)
_IMMUNITY_OFFER_RE = re.compile(
    r"\bfederal\s+immunity\b.{0,80}\b(?:offer(?:ing)?|table|accept)\b|"
    r"\b(?:offer(?:ing)?)\b.{0,80}\bfederal\s+immunity\b",
    re.IGNORECASE,
)
SILENCE_JAB_SECONDS = 6
MAX_SILENCE_JABS = 2
CRIME_SCENARIOS = (
    "Meridian Bank Vault Heist: the reserve vault was emptied at 12:04 AM.",
    "Sabotaged AI Data Center: a cooling-system override shut down a regional data center.",
    "Stolen Defense Prototype: a classified drone prototype vanished during a blackout.",
)
CRIME_BRIEFINGS = (
    {
        "scenario_id": "meridian-bank-vault-heist",
        "title": "Meridian Bank Vault Heist",
        "suspect_role": "Night-Shift Security Contractor",
        "what_happened": "The reserve vault was emptied at 12:04 AM.",
        "where_seen": "Your keycard opened the vault corridor at 11:58 PM, and a witness saw your car leave the alley.",
        "opening_greeting": (
            "Detective Vance, Federal Crimes. Your keycard was logged at the "
            "Meridian vault at 11:58 PM—where were you at midnight?"
        ),
    },
    {
        "scenario_id": "sabotaged-ai-data-center",
        "title": "Sabotaged AI Data Center",
        "suspect_role": "Overnight Infrastructure Technician",
        "what_happened": "A cooling-system override shut down the regional AI data center at 12:04 AM.",
        "where_seen": "Your employee badge appeared on two floors within four minutes of the cooling override.",
        "opening_greeting": (
            "Detective Vance, Federal Crimes. Your badge hit two floors as the "
            "data center cooling failed—where were you?"
        ),
    },
    {
        "scenario_id": "stolen-defense-prototype",
        "title": "Stolen Defense Prototype",
        "suspect_role": "Classified Flight-Test Pilot",
        "what_happened": "A classified drone prototype vanished during a midnight blackout.",
        "where_seen": "A loading-bay witness placed you beside the prototype moments before the blackout.",
        "opening_greeting": (
            "Detective Vance, Federal Crimes. A witness saw you beside the drone "
            "bay before blackout—where were you?"
        ),
    },
)
BRIEFING_FIELDS = ("suspect_role", "what_happened", "where_seen")
CONVERSATION_RELAY_ATTRIBUTES = {
    "interruptible": "any",
    "interrupt_sensitivity": "medium",
    "report_input_during_agent_speech": "speech",
    "preemptible": "false",
    "echo_prompt_filtering": "true",
    "ignoreBackchannel": "true",
    "turn_detection": "true",
    "turn_min_silence": "650",
    "speechTimeout": "1500",
    "eotThreshold": "0.8",
    "application_reconnect": "true",
    "events": "speaker-events config-updated",
}
TWILIO_TTS_PROVIDER = "ElevenLabs"
TWILIO_VOICE_IDS = {
    "en-US": ("VANCE_VOICE_ID", "pNInz6obpgDQGcFmaJgB"),
    "en-GB": ("ROSTOVA_VOICE_ID", "EXAVQu4vr4xnSDxMaL"),
}
SILENCE_JAB = "Hello? The timeline is still running—where were you when the alarm tripped?"
VANCE_TAKEOVER_FRAGMENT = "All right, your timeline holds up, and that witness checks out, but—"
ROSTOVA_TAKEOVER_LINE = "Step back, Vance—Federal jurisdiction now."
ROSTOVA_DEAL_CLOSING_LINE = "Your immunity is granted. The case is closed—check your ALIBI screen."


def _ensure_briefing(state: dict[str, Any]) -> dict[str, Any]:
    scenario = state.get("scenario")
    existing = state.get("briefing")
    scenario_id = state.get("scenario_id")
    scenario_index = next(
        (
            index
            for index, default in enumerate(CRIME_BRIEFINGS)
            if default["scenario_id"] == scenario_id
        ),
        None,
    )
    if scenario_index is None:
        try:
            scenario_index = CRIME_SCENARIOS.index(scenario)
        except ValueError:
            scenario_index = None
    if scenario_index is None:
        existing_title = state.get("title") or (
            existing.get("title") if isinstance(existing, dict) else None
        )
        scenario_index = next(
            (
                index
                for index, default in enumerate(CRIME_BRIEFINGS)
                if default["title"] == existing_title
            ),
            0,
        )

    briefing = copy.deepcopy(CRIME_BRIEFINGS[scenario_index])
    if isinstance(existing, dict):
        briefing.update(
            {
                key: value
                for key, value in existing.items()
                if key in {*BRIEFING_FIELDS, "title", "opening_greeting"}
                and value
            }
        )
    for key in (*BRIEFING_FIELDS, "title"):
        briefing[key] = state.get(key) or briefing[key]
        state[key] = briefing[key]
    state["scenario_id"] = briefing["scenario_id"]
    state["scenario"] = CRIME_SCENARIOS[scenario_index]
    state["briefing"] = briefing
    return briefing


def _voice_id(language_code: str) -> str:
    environment_name, default = TWILIO_VOICE_IDS[language_code]
    if language_code == "en-GB":
        return os.getenv(environment_name, os.getenv("ELENA_VOICE_ID", default))
    return os.getenv(environment_name, default)


def _set_room_scenario(room: "Room", scenario_id: str) -> bool:
    scenario_index = next(
        (
            index
            for index, briefing in enumerate(CRIME_BRIEFINGS)
            if briefing["scenario_id"] == scenario_id
        ),
        None,
    )
    if scenario_index is None:
        return False
    briefing = copy.deepcopy(CRIME_BRIEFINGS[scenario_index])
    room.state["scenario_id"] = briefing["scenario_id"]
    room.state["scenario"] = CRIME_SCENARIOS[scenario_index]
    room.state["briefing"] = briefing
    for field_name in (*BRIEFING_FIELDS, "title"):
        room.state[field_name] = briefing[field_name]
    return True


@dataclass
class Room:
    pin: str
    state: dict[str, Any]
    caller_phone: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    dashboards: set[WebSocket] = field(default_factory=set)
    relays: set[WebSocket] = field(default_factory=set)
    simulators: set[WebSocket] = field(default_factory=set)
    socket_send_locks: dict[WebSocket, asyncio.Lock] = field(default_factory=dict)
    relay_call_sids: dict[WebSocket, str] = field(default_factory=dict)
    clock_task: asyncio.Task | None = None
    end_event: asyncio.Event = field(default_factory=asyncio.Event)
    room_id: str = field(default_factory=lambda: str(uuid4()))
    founder_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        _ensure_briefing(self.state)
        self.state.setdefault("room_id", self.room_id)
        self.state.setdefault("founder_id", self.founder_id)
        self.state.setdefault(
            "ended",
            self.state.get("status") in {"closing", "ended"},
        )
        self.state.setdefault("end_reason", None)
        self.state.setdefault(
            "clock_limit_seconds",
            self.state.get("clock_seconds", 90),
        )
        self.state.setdefault("call_started", self.state.get("status") != "waiting")


class RoomCreate(BaseModel):
    clock_seconds: int = Field(default=90, ge=1, le=120)


rooms: dict[str, Room] = {}
rooms_by_id: dict[str, Room] = {}
rooms_lock = asyncio.Lock()
memory_pitches: dict[str, dict[str, Any]] = {}
pitches_lock = asyncio.Lock()
supabase_heartbeat_lock = asyncio.Lock()
last_supabase_heartbeat: float | None = None
supabase_heartbeat_status = "unknown"
SUPABASE_HEARTBEAT_INTERVAL_SECONDS = 24 * 60 * 60
TWILIO_HANGUP_DELAY_SECONDS = 105
app = FastAPI(title="ALIBI")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@lru_cache(maxsize=1)
def _supabase_client() -> Client | None:
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_KEY")
    if not url or not key:
        return None
    return create_client(url, key)


async def _store_pitch(pitch: dict[str, Any]) -> None:
    async with pitches_lock:
        memory_pitches[pitch["id"]] = copy.deepcopy(pitch)
    try:
        client = await asyncio.to_thread(_supabase_client)
        if client is None:
            logger.warning(
                "Supabase is not configured; pitch %s is available in memory only",
                pitch["id"],
            )
            return
        await asyncio.to_thread(
            lambda: client.table("pitches").insert(pitch).execute()
        )
    except Exception:
        logger.exception(
            "Could not persist pitch %s to Supabase; retaining the in-memory copy",
            pitch["id"],
        )


async def _force_hangup_after_delay(call_sid: str) -> None:
    await asyncio.sleep(TWILIO_HANGUP_DELAY_SECONDS)
    account_sid = os.getenv("TWILIO_ACCOUNT_SID")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    if not account_sid or not auth_token:
        return
    try:
        from twilio.rest import Client as TwilioClient

        client = TwilioClient(account_sid, auth_token)
        await asyncio.to_thread(
            lambda: client.calls(call_sid).update(status="completed")
        )
    except Exception:
        logger.exception("Could not force-hangup Twilio call %s", call_sid)


async def _load_leaderboard() -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    try:
        deadline = asyncio.get_running_loop().time() + LEADERBOARD_TIMEOUT_SECONDS
        client = await asyncio.wait_for(
            asyncio.to_thread(_supabase_client),
            timeout=LEADERBOARD_TIMEOUT_SECONDS,
        )
        if client is not None:
            remaining = max(
                0,
                deadline - asyncio.get_running_loop().time(),
            )
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    lambda: client.table("pitches")
                    .select(
                        "id,pin,startup_summary,valuation,deal_meter,verdict,"
                        "red_flags,green_flags,active_shark,created_at"
                    )
                    .eq("verdict", "FUNDED")
                    .order("valuation", desc=True)
                    .limit(10)
                    .execute()
                ),
                timeout=remaining,
            )
            rows.update({row["id"]: row for row in (result.data or [])})
    except Exception:
        logger.exception("Could not load the Supabase leaderboard; using memory fallback")
    async with pitches_lock:
        rows.update(
            {
                pitch_id: copy.deepcopy(pitch)
                for pitch_id, pitch in memory_pitches.items()
                if pitch["verdict"] == "FUNDED"
            }
        )
    return sorted(
        rows.values(),
        key=lambda pitch: pitch.get("valuation", 0),
        reverse=True,
    )[:10]


async def _load_pitch(pitch_id: str) -> dict[str, Any] | None:
    async with pitches_lock:
        pitch = memory_pitches.get(pitch_id)
        if pitch is not None:
            return copy.deepcopy(pitch)
    try:
        client = await asyncio.to_thread(_supabase_client)
        if client is None:
            return None
        result = await asyncio.to_thread(
            lambda: client.table("pitches")
            .select("*")
            .eq("id", pitch_id)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None
    except Exception:
        logger.exception("Could not load pitch %s from Supabase", pitch_id)
        return None


def _new_state(clock_seconds: int = 90) -> dict[str, Any]:
    scenario = secrets.choice(CRIME_SCENARIOS)
    state = {
        "scenario": scenario,
        "deal_meter": 40,
        "valuation": 500_000,
        "clock_seconds": clock_seconds,
        "clock_limit_seconds": clock_seconds,
        "active_shark": 1,
        "history": [],
        "red_flags": [],
        "green_flags": [],
        "status": "waiting",
        "verdict_card": None,
        "alerts": [],
        "caller_memory": None,
        "startup_summary": None,
        "deal_closed": False,
        "elena_offer_made": False,
        "takeover_logged": False,
        "ended": False,
        "end_reason": None,
        "call_started": False,
    }
    _ensure_briefing(state)
    return state


def _snapshot(room: Room) -> dict[str, Any]:
    snapshot = copy.deepcopy(room.state)
    _ensure_briefing(snapshot)
    return snapshot


async def _create_room(clock_seconds: int = 90) -> Room:
    async with rooms_lock:
        while True:
            pin = f"{secrets.randbelow(10_000):04d}"
            if pin not in rooms:
                room = Room(pin=pin, state=_new_state(clock_seconds))
                rooms[pin] = room
                rooms_by_id[room.room_id] = room
                return room


def _room_for(room_ref: str) -> Room | None:
    return rooms.get(room_ref) or rooms_by_id.get(room_ref)


def _room_for_binding(
    room_ref: str,
    room_id: str | None,
    founder_id: str | None,
) -> Room | None:
    if not room_id or not founder_id:
        return None
    room = rooms_by_id.get(room_id)
    if room is None or room_ref not in {room.pin, room.room_id}:
        return None
    if not secrets.compare_digest(room.founder_id, founder_id):
        return None
    return room


def _room_document(room: Room) -> dict[str, Any]:
    snapshot = _snapshot(room)
    return {
        "pin": room.pin,
        "room_id": room.room_id,
        "founder_id": room.founder_id,
        "scenario_id": snapshot["scenario_id"],
        "title": snapshot["title"],
        "suspect_role": snapshot["suspect_role"],
        "what_happened": snapshot["what_happened"],
        "where_seen": snapshot["where_seen"],
        "state": snapshot,
    }


def _opening_greeting(state: dict[str, Any]) -> str:
    briefing = state.get("briefing")
    if isinstance(briefing, dict) and briefing.get("opening_greeting"):
        return str(briefing["opening_greeting"])
    case_title = str(state.get("scenario", "Federal case")).split(":", 1)[0]
    return (
        f"Detective Vance, Federal Crimes. Your timeline places you at the "
        f"{case_title}—where were you?"
    )


def _termination_reason(state: dict[str, Any]) -> str | None:
    if state.get("deal_closed"):
        return "deal_closed"
    if state.get("clock_seconds", 0) <= 0:
        return "timeout"
    if state.get("deal_meter", 0) <= 0:
        return "meter_zero"
    return None


async def _send_socket_json(
    room: Room,
    socket: WebSocket,
    message: dict[str, Any],
) -> None:
    send_lock = room.socket_send_locks.setdefault(socket, asyncio.Lock())
    async with send_lock:
        await socket.send_json(message)


async def _broadcast(room: Room, event: dict[str, Any]) -> None:
    disconnected: list[WebSocket] = []
    for socket in list(room.dashboards):
        try:
            await _send_socket_json(room, socket, event)
        except (WebSocketDisconnect, RuntimeError, OSError):
            disconnected.append(socket)
    for socket in disconnected:
        room.dashboards.discard(socket)
        room.socket_send_locks.pop(socket, None)


async def _broadcast_state(room: Room) -> None:
    event = {"type": "state", "state": _snapshot(room)}
    await _broadcast(room, event)
    await _send_simulators(room, event)


async def _notify(room: Room, message: str, level: str = "info") -> None:
    async with room.lock:
        room.state["alerts"].append({"message": message, "level": level})
        room.state["alerts"] = room.state["alerts"][-30:]
    await _broadcast_state(room)
    await _broadcast(room, {"type": "alert", "message": message, "level": level})


async def _send_relays(room: Room, message: dict[str, Any]) -> None:
    disconnected: list[WebSocket] = []
    for socket in list(room.relays):
        try:
            await _send_socket_json(room, socket, message)
        except (WebSocketDisconnect, RuntimeError, OSError):
            disconnected.append(socket)
    for socket in disconnected:
        room.relays.discard(socket)
        room.socket_send_locks.pop(socket, None)


async def _send_simulators(room: Room, message: dict[str, Any]) -> None:
    disconnected: list[WebSocket] = []
    for socket in list(room.simulators):
        try:
            await _send_socket_json(room, socket, message)
        except (WebSocketDisconnect, RuntimeError, OSError):
            disconnected.append(socket)
    for socket in disconnected:
        room.simulators.discard(socket)
        room.socket_send_locks.pop(socket, None)


def _build_verdict(room: Room, pitch_id: str) -> dict[str, Any]:
    state = room.state
    funded = state["deal_meter"] >= 65
    founder_summary = next(
        (
            item["text"]
            for item in reversed(state["history"])
            if item.get("role") == "user"
        ),
        "Suspect gave no case account.",
    )
    summary = _clean_startup_summary(state.get("startup_summary") or founder_summary)
    summary = summary.rstrip(".!?")
    if state["deal_closed"]:
        summary = f"{summary}. Federal immunity was granted."
    elif funded:
        summary = f"{summary}. The suspect was cleared."
    else:
        summary = f"{summary}. An arrest warrant was issued."
    if funded:
        return {
            "type": "term_sheet",
            "title": "CLEARED // FEDERAL IMMUNITY GRANTED",
            "outcome": "FUNDED",
            "pitch_id": pitch_id,
            "room_id": room.room_id,
            "founder_id": room.founder_id,
            "valuation": state["valuation"],
            "deal_meter": state["deal_meter"],
            "summary": summary,
            "terms": [
                "Verified alibi accepted",
                "Federal immunity granted",
                "Case cleared for release",
            ],
        }
    return {
        "type": "rejection",
        "title": "ARREST WARRANT ISSUED",
        "outcome": "NOT FUNDED",
        "pitch_id": pitch_id,
        "room_id": room.room_id,
        "founder_id": room.founder_id,
        "valuation": state["valuation"],
        "deal_meter": state["deal_meter"],
        "summary": summary,
        "red_flags": list(state["red_flags"]),
        "roast": (
            state["alerts"][-1]["message"]
            if state["alerts"]
            else "The numbers did not make the case. Come back with customers, not adjectives."
        ),
    }


def _clean_summary(summary: str) -> str:
    sentence = " ".join(summary.split())
    first_sentence = re.match(r".*?[.!?](?:\s|$)", sentence)
    if first_sentence:
        return first_sentence.group(0).strip()
    return f"{sentence.rstrip('.!?')}." if sentence else "Suspect gave no case account."


def _clean_startup_summary(summary: str) -> str:
    summary = _clean_summary(summary)
    summary = _SUMMARY_OUTCOME.sub("", summary).strip(" ,;:.!?")
    if not summary:
        return "Suspect gave no case account."
    return summary if summary.endswith((".", "!", "?")) else f"{summary}."


def _append_unique_flag(state: dict[str, Any], category: str, flag: str | None) -> None:
    if not flag or state["status"] in {"closing", "ended"}:
        return
    normalized = " ".join(re.sub(r"[^a-z0-9]+", " ", flag.casefold()).split())
    existing_flags = state["red_flags"] + state["green_flags"]
    for existing in existing_flags:
        existing_normalized = " ".join(
            re.sub(r"[^a-z0-9]+", " ", existing.casefold()).split()
        )
        if (
            normalized == existing_normalized
            or SequenceMatcher(None, normalized, existing_normalized).ratio() >= 0.82
        ):
            return
    state[category].append(flag)
    state[category] = state[category][-20:]


async def _finish_room(
    room: Room,
    reason: str,
    closing_line_override: str | None = None,
) -> None:
    end_messages = {
        "timeout": "The interrogation clock expired.",
        "meter_zero": "Alibi Clearance fell to zero.",
        "deal_closed": "Special Agent Rostova granted federal immunity.",
        "investor_hangup": "The federal agent terminated the call.",
        "founder_end": "The suspect ended the call.",
    }
    if reason not in end_messages:
        raise ValueError(f"Unknown call termination reason: {reason}")
    async with room.lock:
        if room.state["ended"]:
            return
        pitch_id = str(uuid4())
        active_shark = room.state["active_shark"]
        funded = room.state["deal_meter"] >= 65
        if closing_line_override:
            closing_line = closing_line_override
        elif room.state["deal_closed"]:
            closing_line = ROSTOVA_DEAL_CLOSING_LINE
        elif funded:
            closing_line = "Your alibi is verified. Federal immunity is granted."
        else:
            closing_line = "Your timeline doesn't hold. An arrest warrant is being issued."
        room.state["ended"] = True
        room.state["end_reason"] = reason
        room.state["status"] = "closing"
        room.end_event.set()
        room.state["verdict_card"] = None
        room.state["history"].append(
            {"role": "assistant", "text": closing_line, "shark": active_shark}
        )
        verdict_card = _build_verdict(room, pitch_id)
        room.state["alerts"].append(
            {"message": end_messages[reason], "level": "warning"}
        )
        room.state["alerts"] = room.state["alerts"][-30:]
        pitch = {
            "id": pitch_id,
            "pin": room.pin,
            "room_id": room.room_id,
            "founder_id": room.founder_id,
            "startup_summary": verdict_card["summary"],
            "valuation": room.state["valuation"],
            "deal_meter": room.state["deal_meter"],
            "verdict": verdict_card["outcome"],
            "red_flags": list(room.state["red_flags"]),
            "green_flags": list(room.state["green_flags"]),
            "active_shark": active_shark,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "caller_phone": room.caller_phone,
        }
        memory_summary = _clean_summary(pitch["startup_summary"]).rstrip(".!?")
        pitch["caller_memory"] = (
            f"The suspect gave this account: {memory_summary}; the case received a "
            f"{'CLEARED' if pitch['verdict'] == 'FUNDED' else 'ARREST WARRANT ISSUED'} "
            "verdict."
        )
        remember_caller_memory(room.caller_phone, pitch["caller_memory"])

    for call_sid in set(room.relay_call_sids.values()):
        asyncio.create_task(_force_hangup_after_delay(call_sid))

    caller_phone = pitch.get("caller_phone")
    memory_task = None
    if caller_phone:
        memory_task = asyncio.create_task(
            save_caller_memory(caller_phone, pitch["caller_memory"])
        )

    await _send_simulators(
        room,
        {
            "type": "call_ending",
            "reason": reason,
            "room_id": room.room_id,
            "founder_id": room.founder_id,
        },
    )
    await _broadcast_state(room)
    await _send_relays(
        room,
        {
            "type": "text",
            "token": closing_line,
            "last": True,
            "lang": "en-GB" if active_shark == 2 else "en-US",
        },
    )
    await _send_simulators(
        room,
        {
            "type": "token",
            "token": closing_line,
            "last": True,
            "shark": active_shark,
            "closing": True,
            "room_id": room.room_id,
            "founder_id": room.founder_id,
        },
    )
    persist_task = asyncio.create_task(_store_pitch(pitch))
    await asyncio.sleep(max(2.0, min(10.0, len(closing_line.split()) / 2.0)))
    await persist_task
    if memory_task is not None:
        try:
            await asyncio.wait_for(memory_task, timeout=3)
        except TimeoutError:
            logger.warning("Twilio caller memory save timed out for room %s", room.pin)
    async with room.lock:
        if room.state["status"] != "closing":
            return
        room.state["status"] = "ended"
        room.state["verdict_card"] = verdict_card
        snapshot = _snapshot(room)
    await _broadcast(room, {"type": "state", "state": snapshot})
    await _send_simulators(room, {"type": "state", "state": snapshot})
    await _send_relays(room, {"type": "end"})
    await _send_simulators(
        room,
        {"type": "ended", "state": snapshot, "reason": reason},
    )
    await _send_simulators(
        room,
        {
            "type": "call_ended",
            "reason": reason,
            "room_id": room.room_id,
            "founder_id": room.founder_id,
        },
    )


async def _clock_loop(room: Room) -> None:
    while True:
        await asyncio.sleep(1)
        async with room.lock:
            if room.state["ended"]:
                return
            room.state["clock_seconds"] = max(0, room.state["clock_seconds"] - 1)
            seconds_left = room.state["clock_seconds"]
        await _broadcast_state(room)
        if seconds_left <= 0:
            await _finish_room(room, "timeout")
            return


def _start_clock(room: Room) -> None:
    if room.clock_task is None or room.clock_task.done():
        room.clock_task = asyncio.create_task(_clock_loop(room))


async def _record_turn(
    room: Room,
    user_text: str,
    send_voice: Callable[[str, bool], Awaitable[None]],
    interrupted_utterance: str | None,
    *,
    send_voice_for_agent: Callable[[str, bool, int], Awaitable[None]] | None = None,
    get_interrupted_reply: Callable[[], str | None] | None = None,
) -> None:
    async with room.lock:
        if room.state["ended"]:
            return
        initial_end_reason = _termination_reason(room.state)
        if initial_end_reason is None:
            room.state["status"] = "live"
            room.state["history"].append({"role": "user", "text": user_text})
            history = copy.deepcopy(room.state["history"])
            active_shark = room.state["active_shark"]
            caller_memory = room.state.get("caller_memory")
            valuation = room.state["valuation"]
            deal_meter = room.state["deal_meter"]
            clock_seconds = room.state["clock_seconds"]
            scenario = room.state["scenario"]
            briefing = copy.deepcopy(room.state["briefing"])
            elena_offer_made = room.state["elena_offer_made"]
    if initial_end_reason:
        await _finish_room(room, initial_end_reason)
        return
    if active_shark == 2 and elena_offer_made and _ACCEPTANCE_RE.fullmatch(user_text):
        async with room.lock:
            if not room.state["ended"]:
                room.state["deal_closed"] = True
                room.state["deal_meter"] = max(65, room.state["deal_meter"])
        await _finish_room(
            room,
            "deal_closed",
            closing_line_override=ROSTOVA_DEAL_CLOSING_LINE,
        )
        return
    _start_clock(room)
    await _broadcast_state(room)

    async def send_if_open(token: str, last: bool, agent: int = active_shark) -> bool:
        async with room.lock:
            if room.state["ended"]:
                return False
            if send_voice_for_agent is None:
                await send_voice(token, last)
            else:
                await send_voice_for_agent(token, last, agent)
            return True

    reply_started = False

    async def stream_reply() -> tuple[str, bool]:
        nonlocal reply_started
        parts: list[str] = []
        emitted_words: list[str] = []
        delivered = True
        async for token in stream_shark_reply(
            history,
            user_text,
            active_shark=active_shark,
            interrupted_utterance=interrupted_utterance,
            caller_memory=caller_memory,
            valuation=valuation,
            deal_meter=deal_meter,
            clock_seconds=clock_seconds,
            scenario=scenario,
            briefing=briefing,
        ):
            parts.append(token)
            safe_words = guard_interrogator_reply("".join(parts)).split()
            if safe_words[: len(emitted_words)] == emitted_words:
                new_words = safe_words[len(emitted_words) :]
            else:
                new_words = safe_words
            if new_words:
                outgoing = " ".join(new_words)
                if token[-1:].isspace():
                    outgoing += " "
                delivered = await send_if_open(outgoing, False)
                if not delivered:
                    break
                emitted_words = safe_words
                reply_started = True
        if delivered and reply_started:
            delivered = await send_if_open("", True)
        return guard_interrogator_reply("".join(parts)), delivered

    evaluation_task = asyncio.create_task(
        evaluate_turn(
            history,
            user_text,
            caller_memory=caller_memory,
            active_shark=active_shark,
            elena_offer_made=elena_offer_made,
            scenario=scenario,
            briefing=briefing,
        )
    )
    end_watch_task = asyncio.create_task(room.end_event.wait())
    await asyncio.sleep(0)
    if (
        evaluation_task.done()
        and not evaluation_task.cancelled()
        and evaluation_task.exception() is None
    ):
        early_evaluation = evaluation_task.result()
        early_deal_closed = (
            early_evaluation.deal_closed
            and active_shark == 2
            and elena_offer_made
        )
        early_clock = max(0, clock_seconds + early_evaluation.clock_delta_seconds)
        early_meter = max(0, min(100, deal_meter + early_evaluation.deal_meter_delta))
        if (
            early_deal_closed
            or early_meter >= 100
            or early_clock <= 0
            or early_meter <= 0
            or early_evaluation.should_hang_up
        ):
            async def no_reply() -> tuple[str, bool]:
                return "", False

            reply_task = asyncio.create_task(no_reply())
        else:
            reply_task = asyncio.create_task(stream_reply())
    else:
        reply_task = asyncio.create_task(stream_reply())
    await asyncio.wait(
        {reply_task, evaluation_task, end_watch_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if end_watch_task.done() and room.state["ended"]:
        reply_task.cancel()
        evaluation_task.cancel()
        await asyncio.gather(reply_task, evaluation_task, return_exceptions=True)
        return
    end_watch_task.cancel()
    await asyncio.gather(end_watch_task, return_exceptions=True)
    immediate_case_close = (
        evaluation_task.done()
        and not evaluation_task.cancelled()
        and evaluation_task.exception() is None
        and (
            (
                active_shark == 2
                and elena_offer_made
                and evaluation_task.result().deal_closed
            )
            or deal_meter + evaluation_task.result().deal_meter_delta >= 100
        )
    )
    if immediate_case_close:
        reply_task.cancel()
        await asyncio.gather(reply_task, return_exceptions=True)
        reply_result: tuple[str, bool] | BaseException = ("", False)
        evaluation_result: EvalResult | BaseException = evaluation_task.result()
    else:
        reply_result, evaluation_result = await asyncio.gather(
            reply_task,
            evaluation_task,
            return_exceptions=True,
        )

    reply = ""
    reply_delivered = False
    if isinstance(reply_result, BaseException):
        logger.error(
            "Shark response failed for room %s",
            room.pin,
            exc_info=(
                type(reply_result),
                reply_result,
                reply_result.__traceback__,
            ),
        )
        await _notify(room, "Voice generation failed; the caller was told to retry.", "error")
        try:
            await send_if_open(
                "I'm having trouble with the line. Please try that again.",
                True,
                active_shark,
            )
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
    else:
        reply, reply_delivered = reply_result
    interrupted_reply = get_interrupted_reply() if get_interrupted_reply else None
    if interrupted_reply:
        reply = interrupted_reply

    if isinstance(evaluation_result, BaseException):
        print(
            f"[WARNING] Forensic evaluator failed for room {room.pin} "
            f"({type(evaluation_result).__name__}).",
            flush=True,
        )
        should_end = False
        takeover = False
    else:
        end_reason: str | None = None
        async with room.lock:
            if not room.state["ended"]:
                result: EvalResult = evaluation_result
                room.state["startup_summary"] = _clean_startup_summary(
                    result.startup_summary
                )
                deal_closed = (
                    result.deal_closed
                    and active_shark == 2
                    and elena_offer_made
                    and room.state["elena_offer_made"]
                )
                room.state["deal_meter"] = max(
                    0,
                    min(100, room.state["deal_meter"] + result.deal_meter_delta),
                )
                if room.state["deal_meter"] >= 100:
                    deal_closed = True
                if deal_closed:
                    room.state["deal_closed"] = True
                if deal_closed:
                    room.state["deal_meter"] = max(65, room.state["deal_meter"])
                room.state["valuation"] = max(
                    0,
                    room.state["valuation"] + result.valuation_delta,
                )
                room.state["clock_seconds"] = max(
                    0,
                    min(
                        room.state["clock_limit_seconds"],
                        room.state["clock_seconds"] + result.clock_delta_seconds,
                    ),
                )
                if not deal_closed:
                    _append_unique_flag(room.state, "red_flags", result.red_flag)
                    _append_unique_flag(room.state, "green_flags", result.green_flag)
                if result.verdict_note:
                    room.state["alerts"].append(
                        {"message": result.verdict_note, "level": "info"}
                    )
                    room.state["alerts"] = room.state["alerts"][-30:]
                takeover = False
                if room.state["deal_meter"] >= 75:
                    if (
                        room.state["active_shark"] == 1
                        and not room.state["takeover_logged"]
                    ):
                        room.state["active_shark"] = 2
                        room.state["takeover_logged"] = True
                        takeover = True
                        room.state["alerts"].append(
                            {
                                "message": "Special Agent Rostova has seized the line under federal jurisdiction.",
                                "level": "takeover",
                            }
                        )
                should_end = (
                    deal_closed
                    or room.state["clock_seconds"] <= 0
                    or room.state["deal_meter"] <= 0
                    or result.should_hang_up
                )
                if deal_closed:
                    end_reason = "deal_closed"
                elif room.state["clock_seconds"] <= 0:
                    end_reason = "timeout"
                elif room.state["deal_meter"] <= 0:
                    end_reason = "meter_zero"
                elif result.should_hang_up:
                    end_reason = "investor_hangup"
            else:
                should_end = False
                takeover = False

    if not should_end and reply:
        async with room.lock:
            if room.state["status"] not in {"closing", "ended"}:
                reply = guard_interrogator_reply(reply)
            else:
                reply = ""
    if not takeover:
        await _broadcast_state(room)

    if takeover:
        recorded_reply = False
        if reply and reply_delivered:
            async with room.lock:
                if room.state["status"] not in {"closing", "ended"}:
                    room.state["history"].append(
                        {"role": "assistant", "text": reply, "shark": active_shark}
                    )
                    recorded_reply = True
        if recorded_reply:
            await _send_simulators(
                room,
                {"type": "assistant", "text": reply, "shark": active_shark},
            )
        await send_if_open(VANCE_TAKEOVER_FRAGMENT, True, 1)
        hijack_line = guard_voice_reply(
            ROSTOVA_TAKEOVER_LINE
        )
        await send_if_open(hijack_line, True, 2)
        async with room.lock:
            if room.state["status"] not in {"closing", "ended"}:
                room.state["history"].append(
                    {
                        "role": "assistant",
                        "text": VANCE_TAKEOVER_FRAGMENT,
                        "shark": 1,
                    }
                )
                room.state["history"].append(
                    {"role": "assistant", "text": hijack_line, "shark": 2}
                )
                interrupted_reply = (
                    get_interrupted_reply() if get_interrupted_reply else None
                )
                if interrupted_reply:
                    room.state["history"][-1]["text"] = interrupted_reply
        reply = ""
        await _broadcast_state(room)

    if should_end:
        await _finish_room(room, end_reason or "investor_hangup")
        return

    if reply and reply_delivered:
        recorded = False
        async with room.lock:
            if room.state["status"] not in {"closing", "ended"}:
                room.state["history"].append(
                    {"role": "assistant", "text": reply, "shark": active_shark}
                )
                if active_shark == 2 and _IMMUNITY_OFFER_RE.search(reply):
                    room.state["elena_offer_made"] = True
                recorded = True
        if recorded:
            await _broadcast_state(room)
            await _send_simulators(
                room,
                {"type": "assistant", "text": reply, "shark": active_shark},
            )


async def _pair_relay(websocket: WebSocket, room: Room) -> None:
    room.relays.add(websocket)
    async with room.lock:
        if room.state["status"] == "waiting":
            room.state["status"] = "live"
        room.state["call_started"] = True
    _start_clock(room)
    await _broadcast_state(room)
    await _broadcast(
        room,
        {"type": "alert", "level": "info", "message": "A suspect joined the federal wiretap."},
    )


async def _silence_jabs(
    room: Room,
    send_voice: Callable[[str, bool], Awaitable[None]],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_jabs: int = MAX_SILENCE_JABS,
) -> None:
    for _ in range(max_jabs):
        await sleep(SILENCE_JAB_SECONDS)
        if room.state["ended"] or room.state["status"] in {"closing", "ended"}:
            return
        await send_voice(SILENCE_JAB, True)


@app.get("/")
async def home() -> FileResponse:
    return FileResponse(INDEX_FILE)


@app.post("/twiml")
async def twiml(request: Request) -> Response:
    body = (await request.body()).decode("utf-8")
    parameters = FormData(parse_qsl(body, keep_blank_values=True))
    auth_token = os.getenv("TWILIO_AUTH_TOKEN")
    if auth_token:
        signature = request.headers.get("X-Twilio-Signature", "")
        if not signature or not RequestValidator(auth_token).validate(
            str(request.url),
            parameters,
            signature,
        ):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    relay_scheme = "wss" if request.url.scheme == "https" else "ws"
    relay_url = request.url.replace(
        scheme=relay_scheme,
        path="/ws/twilio",
        query="",
        fragment="",
    )
    response = VoiceResponse()
    relay = response.connect().conversation_relay(
        url=str(relay_url),
        welcome_greeting=os.getenv(
            "DETECTIVE_VANCE_WELCOME_GREETING",
            os.getenv(
                "VICTOR_WELCOME_GREETING",
                "Detective Vance, Federal Crimes. Enter your four-digit case PIN.",
            ),
        ),
        **CONVERSATION_RELAY_ATTRIBUTES,
    )
    for language_code in ("en-US", "en-GB"):
        relay.language(
            code=language_code,
            tts_provider=TWILIO_TTS_PROVIDER,
            voice=_voice_id(language_code),
        )
    for parameter_name in ("room_id", "scenario_id"):
        parameter_value = parameters.get(parameter_name) or request.query_params.get(
            parameter_name
        )
        if parameter_value:
            relay.parameter(name=parameter_name, value=parameter_value)
    return Response(content=str(response), media_type="application/xml")


@app.get("/health")
async def health() -> dict[str, str]:
    global last_supabase_heartbeat, supabase_heartbeat_status

    supabase_status = "not_configured"
    try:
        client = await asyncio.to_thread(_supabase_client)
        if client is not None:
            async with supabase_heartbeat_lock:
                now = time.monotonic()
                if (
                    last_supabase_heartbeat is None
                    or now - last_supabase_heartbeat
                    >= SUPABASE_HEARTBEAT_INTERVAL_SECONDS
                ):
                    last_supabase_heartbeat = now
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                lambda: client.table("pitches")
                                .select("id")
                                .limit(1)
                                .execute()
                            ),
                            timeout=5,
                        )
                        supabase_heartbeat_status = "ok"
                    except Exception:
                        supabase_heartbeat_status = "error"
                        logger.exception("Supabase health heartbeat failed")
                supabase_status = supabase_heartbeat_status
    except Exception:
        supabase_status = "error"
        logger.exception("Could not initialize Supabase for health heartbeat")
    return {"status": "ok", "supabase": supabase_status}


@app.get("/api/leaderboard")
async def leaderboard() -> dict[str, Any]:
    return {"pitches": await _load_leaderboard()}


@app.get("/api/verdict/{pitch_id}")
async def get_verdict(pitch_id: str) -> dict[str, Any]:
    pitch = await _load_pitch(pitch_id)
    if pitch is None:
        raise HTTPException(status_code=404, detail="Pitch verdict not found")
    pitch.pop("founder_id", None)
    pitch.pop("caller_phone", None)
    return pitch


@app.get("/verdict/{pitch_id}")
async def verdict_page(pitch_id: str) -> FileResponse:
    return FileResponse(INDEX_FILE)


@app.post("/api/room")
async def create_room(request: RoomCreate | None = None) -> dict[str, Any]:
    room = await _create_room(
        clock_seconds=request.clock_seconds if request else 90
    )
    return _room_document(room)


@app.get("/api/room/by-pin/{pin}")
async def lookup_room_by_pin(pin: str) -> dict[str, Any]:
    room = _room_for(pin)
    if room is None:
        raise HTTPException(status_code=404, detail="Pitch Room not found")
    return _room_document(room)


@app.get("/api/room/{room_id}")
async def lookup_room(room_id: str, founder_id: str | None = None) -> dict[str, Any]:
    room = _room_for_binding(room_id, room_id, founder_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Pitch Room not found")
    return _room_document(room)


@app.get("/api/room/{room_id}/verdict")
async def get_room_verdict(
    room_id: str,
    founder_id: str | None = None,
) -> dict[str, Any]:
    room = _room_for_binding(room_id, room_id, founder_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Pitch Room not found")
    async with room.lock:
        card = room.state.get("verdict_card")
        if not card:
            raise HTTPException(status_code=404, detail="Pitch verdict not found")
        return copy.deepcopy(card)


@app.websocket("/ws/dashboard/{room_ref}")
async def dashboard_socket(websocket: WebSocket, room_ref: str) -> None:
    room = _room_for_binding(
        room_ref,
        websocket.query_params.get("room_id"),
        websocket.query_params.get("founder_id"),
    )
    if room is None:
        await websocket.close(code=4403, reason="Room/founder binding is invalid")
        return
    await websocket.accept()
    room.dashboards.add(websocket)
    try:
        await _send_socket_json(room, websocket, {"type": "state", "state": _snapshot(room)})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        room.dashboards.discard(websocket)
        room.socket_send_locks.pop(websocket, None)


@app.websocket("/ws/sim/{room_ref}")
async def simulator_socket(websocket: WebSocket, room_ref: str) -> None:
    await websocket.accept()
    room: Room | None = None
    interrupted_utterance: str | None = None

    async def send_voice(token: str, last: bool) -> None:
        if room is None:
            raise RuntimeError("Simulator WebSocket has not joined a room")
        if token == VANCE_TAKEOVER_FRAGMENT:
            shark = 1
        elif token == ROSTOVA_TAKEOVER_LINE:
            shark = 2
        else:
            shark = room.state["active_shark"]
        await _send_socket_json(
            room,
            websocket,
            {"type": "token", "token": token, "last": last, "shark": shark},
        )

    try:
        join_message = await websocket.receive_json()
        if not isinstance(join_message, dict) or join_message.get("type") != "join":
            await websocket.send_json(
                {"type": "error", "message": "A valid room/founder join payload is required."}
            )
            await websocket.close(code=4400, reason="Initial join payload required")
            return
        requested_room_id = str(join_message.get("room_id", ""))
        requested_founder_id = str(join_message.get("founder_id", ""))
        query_room_id = websocket.query_params.get("room_id")
        query_founder_id = websocket.query_params.get("founder_id")
        if (
            (query_room_id and query_room_id != requested_room_id)
            or (
                query_founder_id
                and not secrets.compare_digest(query_founder_id, requested_founder_id)
            )
        ):
            await websocket.send_json(
                {"type": "error", "message": "Room and founder IDs do not match."}
            )
            await websocket.close(code=4403, reason="Room/founder binding mismatch")
            return
        room = _room_for_binding(
            room_ref,
            requested_room_id,
            requested_founder_id,
        )
        if room is None:
            await websocket.send_json(
                {"type": "error", "message": "This room/founder binding is invalid."}
            )
            await websocket.close(code=4403, reason="Room/founder binding is invalid")
            return
        room.simulators.add(websocket)
        await _send_socket_json(
            room,
            websocket,
            {
                "type": "joined",
                "room_id": room.room_id,
                "founder_id": room.founder_id,
                "active": room.state["call_started"] and not room.state["ended"],
            },
        )
        await _send_socket_json(room, websocket, {"type": "state", "state": _snapshot(room)})
        active_turn_task: asyncio.Task | None = None
        while True:
            message = await websocket.receive_json()
            message_type = message.get("type")
            if message_type == "start":
                async with room.lock:
                    if room.state["ended"]:
                        started = False
                    elif not room.state["call_started"]:
                        room.state["call_started"] = True
                        room.state["status"] = "live"
                        started = True
                    else:
                        started = False
                if room.state["ended"]:
                    continue
                if started:
                    _start_clock(room)
                    await _send_socket_json(
                        room,
                        websocket,
                        {
                            "type": "call_started",
                            "room_id": room.room_id,
                            "founder_id": room.founder_id,
                        },
                    )
                    async with room.lock:
                        opening_line = (
                            _opening_greeting(room.state)
                        )
                        room.state["history"].append(
                            {
                                "role": "assistant",
                                "text": opening_line,
                                "shark": 1,
                            }
                        )
                    await _broadcast_state(room)
                    await _send_simulators(
                        room,
                        {"type": "assistant", "text": opening_line, "shark": 1},
                    )
                else:
                    await _send_socket_json(
                        room,
                        websocket,
                        {"type": "error", "message": "This call has already been started."},
                    )
                continue
            if message_type == "end_call":
                if not room.state["ended"]:
                    await _finish_room(room, "founder_end")
                continue
            if message_type == "interrupt":
                if room.state["ended"]:
                    continue
                interrupted_utterance = str(
                    message.get("utteranceUntilInterrupt", "")
                ).strip()
                if interrupted_utterance:
                    await _notify(
                        room,
                        f"Founder interrupted: “{interrupted_utterance}”",
                        "warning",
                    )
                continue
            if message_type != "turn":
                await _send_socket_json(
                    room,
                    websocket,
                    {"type": "error", "message": "Expected a turn or interrupt event."}
                )
                continue
            if room.state["ended"]:
                continue
            if not room.state["call_started"]:
                await _send_socket_json(
                    room,
                    websocket,
                    {"type": "error", "message": "Press Start Call before giving your statement."},
                )
                continue
            user_text = str(message.get("text", "")).strip()
            if not user_text or len(user_text) > MAX_TURN_LENGTH:
                await _send_socket_json(
                    room,
                    websocket,
                    {
                        "type": "error",
                        "message": f"Turn must be between 1 and {MAX_TURN_LENGTH} characters.",
                    }
                )
                continue
            if active_turn_task is not None and not active_turn_task.done():
                await _send_socket_json(
                    room,
                    websocket,
                    {"type": "error", "message": "The previous answer is still being evaluated."},
                )
                continue
            if active_turn_task is not None:
                await asyncio.gather(active_turn_task, return_exceptions=True)
            active_turn_task = asyncio.create_task(
                _record_turn(room, user_text, send_voice, interrupted_utterance)
            )
            interrupted_utterance = None
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception(
            "Simulator WebSocket failed for room %s",
            room.pin if room is not None else room_ref,
        )
        if room is not None:
            try:
                await _send_socket_json(
                    room,
                    websocket,
                    {"type": "error", "message": "Simulator connection encountered an error."}
                )
            except (WebSocketDisconnect, RuntimeError, OSError):
                pass
    finally:
        if room is not None:
            room.simulators.discard(websocket)
            room.socket_send_locks.pop(websocket, None)


@app.websocket("/ws/twilio")
async def twilio_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    room: Room | None = None
    auto_created_room = False
    pin_digits = ""
    interrupted_utterance: str | None = None
    unpaired_send_lock = asyncio.Lock()
    turn_lock = asyncio.Lock()
    turn_tasks: set[asyncio.Task] = set()
    call_sid: str | None = None
    caller_memory_task: asyncio.Task | None = None
    voice_buffer = ""
    voice_buffer_agent = 1
    voice_playback_words = 0
    silence_task: asyncio.Task | None = None
    playback_fallback_task: asyncio.Task | None = None
    awaiting_agent_playback = False
    playback_fallback_used = False
    silence_jabs_sent = 0
    interrupted_assistant_text: str | None = None

    def cancel_silence_timer() -> None:
        nonlocal silence_task, playback_fallback_task
        nonlocal awaiting_agent_playback, playback_fallback_used
        if silence_task is not None and not silence_task.done():
            silence_task.cancel()
        silence_task = None
        if playback_fallback_task is not None and not playback_fallback_task.done():
            playback_fallback_task.cancel()
        playback_fallback_task = None
        awaiting_agent_playback = False
        playback_fallback_used = False

    def arm_silence_timer() -> None:
        nonlocal silence_task, silence_jabs_sent
        cancel_silence_timer()
        active_room = room
        if (
            active_room is None
            or active_room.state["ended"]
            or active_room.state["status"] in {"closing", "ended"}
            or silence_jabs_sent >= MAX_SILENCE_JABS
        ):
            return

        async def monitor_silence() -> None:
            nonlocal silence_jabs_sent
            while silence_jabs_sent < MAX_SILENCE_JABS:
                current_room = room
                if (
                    current_room is None
                    or current_room.state["ended"]
                    or current_room.state["status"] in {"closing", "ended"}
                ):
                    return
                await _silence_jabs(
                    current_room,
                    send_voice,
                    sleep=asyncio.sleep,
                    max_jabs=1,
                )
                if current_room.state["ended"] or current_room.state["status"] in {
                    "closing",
                    "ended",
                }:
                    return
                silence_jabs_sent += 1

        silence_task = asyncio.create_task(monitor_silence())

    def arm_playback_fallback(word_count: int) -> None:
        nonlocal playback_fallback_task, awaiting_agent_playback
        nonlocal playback_fallback_used
        if playback_fallback_task is not None and not playback_fallback_task.done():
            playback_fallback_task.cancel()
        awaiting_agent_playback = True
        playback_fallback_used = False

        async def wait_for_estimated_playback() -> None:
            nonlocal awaiting_agent_playback, playback_fallback_task
            nonlocal playback_fallback_used
            try:
                await asyncio.sleep(max(0.5, word_count / 2.5))
            except asyncio.CancelledError:
                return
            if awaiting_agent_playback:
                awaiting_agent_playback = False
                playback_fallback_task = None
                arm_silence_timer()
                playback_fallback_used = True

        playback_fallback_task = asyncio.create_task(wait_for_estimated_playback())

    def cancel_jab_countdown() -> None:
        nonlocal silence_task
        if silence_task is not None and not silence_task.done():
            silence_task.cancel()
        silence_task = None

    async def load_caller_memory(caller_id: str) -> None:
        try:
            client = await asyncio.to_thread(_supabase_client)
            memory = await fetch_caller_memory(caller_id, client)
            if not memory:
                return
            while room is not None:
                active_room = room
                async with active_room.lock:
                    if room is not active_room:
                        continue
                    active_room.state["caller_memory"] = format_repeat_suspect_memory(
                        memory
                    )
                    active_room.caller_phone = caller_id
                    return
        except Exception:
            logger.exception("Could not load caller memory")

    async def transfer_room_state(
        source: Room,
        destination: Room,
        *,
        broadcast: bool = True,
    ) -> None:
        async with source.lock:
            state = copy.deepcopy(source.state)
        state["room_id"] = destination.room_id
        state["founder_id"] = destination.founder_id
        async with destination.lock:
            destination.state = state
        if broadcast:
            await _broadcast_state(destination)
        if state["ended"]:
            await _send_relays(destination, {"type": "end"})
            if call_sid:
                asyncio.create_task(_force_hangup_after_delay(call_sid))

    async def bind_room(candidate: Room) -> None:
        nonlocal room, auto_created_room
        previous_room = room
        if previous_room is candidate:
            if call_sid:
                candidate.relay_call_sids[websocket] = call_sid
            candidate.socket_send_locks[websocket] = unpaired_send_lock
            return
        if previous_room is not None:
            previous_room.relays.discard(websocket)
            previous_room.relay_call_sids.pop(websocket, None)
            previous_room.socket_send_locks.pop(websocket, None)
            if auto_created_room:
                async with previous_room.lock:
                    caller_phone = previous_room.caller_phone
                async with candidate.lock:
                    if caller_phone and not candidate.caller_phone:
                        candidate.caller_phone = caller_phone
                if previous_room.clock_task and not previous_room.clock_task.done():
                    previous_room.clock_task.cancel()
                await transfer_room_state(previous_room, candidate, broadcast=False)
                async with rooms_lock:
                    rooms.pop(previous_room.pin, None)
                    rooms_by_id.pop(previous_room.room_id, None)
        room = candidate
        auto_created_room = False
        candidate.socket_send_locks[websocket] = unpaired_send_lock
        if call_sid:
            candidate.relay_call_sids[websocket] = call_sid
        await _pair_relay(websocket, candidate)
        await send_voice(_opening_greeting(candidate.state), True)

    async def process_prompt(user_text: str, interrupted: str | None) -> None:
        cancel_silence_timer()
        async with turn_lock:
            nonlocal interrupted_assistant_text
            interrupted_assistant_text = None
            if caller_memory_task is not None and (
                room is None or not room.state.get("caller_memory")
            ):
                try:
                    await asyncio.wait_for(asyncio.shield(caller_memory_task), timeout=3)
                except TimeoutError:
                    logger.warning("Caller memory lookup timed out before the first turn")
            active_room = room
            if active_room is None:
                await send_voice("Enter your four-digit case PIN to connect.", True)
                return
            active_room.relays.add(websocket)
            try:
                await _record_turn(
                    active_room,
                    user_text,
                    send_voice,
                    interrupted,
                    send_voice_for_agent=send_voice_for_agent,
                    get_interrupted_reply=lambda: interrupted_assistant_text,
                )
            except Exception:
                logger.exception("Could not process Twilio voice prompt")
                try:
                    await send_voice("I'm having trouble with the line. Please try again.", True)
                except (WebSocketDisconnect, RuntimeError, OSError):
                    pass
            finally:
                if room is not None and room is not active_room:
                    await transfer_room_state(active_room, room)

    async def send_message(message: dict[str, Any]) -> None:
        async with unpaired_send_lock:
            await websocket.send_json(message)

    async def send_voice(token: str, last: bool, agent: int | None = None) -> None:
        nonlocal voice_buffer, voice_buffer_agent, voice_playback_words
        selected_agent = agent or (
            room.state["active_shark"] if room is not None else 1
        )
        if not voice_buffer:
            voice_buffer_agent = selected_agent
        voice_buffer += token
        if not last and (
            not voice_buffer[-1:].isspace()
            and voice_buffer[-1:] not in {".", "?", "!", ",", ";", ":"}
        ):
            return
        if not last and _INCOMPLETE_CURRENCY_TAIL.search(voice_buffer):
            return
        outgoing = voice_buffer
        voice_buffer = ""
        await send_message(
            {
                "type": "text",
                "token": outgoing,
                "last": last,
                "lang": "en-GB" if voice_buffer_agent == 2 else "en-US",
            }
        )
        voice_playback_words += len(outgoing.split())
        if last:
            word_count = voice_playback_words
            voice_playback_words = 0
            arm_playback_fallback(word_count)

    async def send_voice_for_agent(token: str, last: bool, agent: int) -> None:
        await send_voice(token, last, agent)

    try:
        while True:
            message = await websocket.receive_json()
            event = message.get("type") or message.get("event")
            if event == "setup":
                custom = message.get("customParameters") or {}
                pin = str(custom.get("pin", "")).strip()
                requested_room_id = str(custom.get("room_id", "")).strip()
                scenario_id = str(custom.get("scenario_id", "")).strip()
                candidate = (
                    _room_for(requested_room_id)
                    if requested_room_id
                    else _room_for(pin)
                    if len(pin) == 4 and pin.isdigit()
                    else None
                )
                call_sid = str(message.get("callSid", "")).strip() or call_sid
                caller_id = str(
                    message.get("caller_id")
                    or message.get("callerId")
                    or message.get("from")
                    or ""
                ).strip()
                if requested_room_id and candidate is None:
                    await send_message(
                        {"type": "error", "message": "The requested call room was not found."}
                    )
                elif candidate is not None:
                    await bind_room(candidate)
                    memory = custom.get("callerMemory") or custom.get("caller_memory")
                    if memory:
                        async with candidate.lock:
                            candidate.state["caller_memory"] = (
                                format_repeat_suspect_memory(str(memory)[:1_000])
                            )
                elif not pin and room is None:
                    room = await _create_room()
                    if scenario_id:
                        _set_room_scenario(room, scenario_id)
                    auto_created_room = True
                    room.socket_send_locks[websocket] = unpaired_send_lock
                    if call_sid:
                        room.relay_call_sids[websocket] = call_sid
                    await _pair_relay(websocket, room)
                    await send_voice(_opening_greeting(room.state), True)
                if room is not None and caller_id:
                    cached_memory = get_cached_caller_memory(caller_id)
                    async with room.lock:
                        room.caller_phone = caller_id
                        if not room.state.get("caller_memory") and cached_memory:
                            room.state["caller_memory"] = format_repeat_suspect_memory(
                                cached_memory
                            )
                        needs_memory_lookup = not room.state.get("caller_memory")
                    if needs_memory_lookup:
                        caller_memory_task = asyncio.create_task(
                            load_caller_memory(caller_id)
                        )
                continue
            if event == "dtmf":
                cancel_silence_timer()
                digit = str(message.get("digit", "")).strip()
                if digit == "#":
                    pin_digits = ""
                    continue
                if len(digit) == 1 and digit.isdigit():
                    pin_digits = (pin_digits + digit)[-4:]
                if len(pin_digits) == 4:
                    candidate = _room_for(pin_digits)
                    if candidate is None:
                        pin_digits = ""
                        await send_voice("That Pitch Room PIN was not found. Enter the four digits again.", True)
                    else:
                        await bind_room(candidate)
                continue
            if event == "interrupt":
                cancel_silence_timer()
                interrupted_utterance = str(
                    message.get("utteranceUntilInterrupt", "")
                ).strip()
                if room is not None and interrupted_utterance:
                    interrupted_assistant_text = interrupted_utterance
                    history_updated = False
                    async with room.lock:
                        history = room.state["history"]
                        if history and history[-1].get("role") == "assistant":
                            history[-1]["text"] = interrupted_utterance
                            history_updated = True
                    if history_updated:
                        await _broadcast_state(room)
                    await _notify(
                        room,
                        f"Founder interrupted: “{interrupted_utterance}”",
                        "warning",
                    )
                continue
            if event == "speaker-events":
                speaking_value = message.get("agentSpeaking")
                agent_speaking = speaking_value is True or str(
                    speaking_value
                ).lower() == "true"
                if agent_speaking:
                    cancel_jab_countdown()
                    if playback_fallback_used:
                        playback_fallback_used = False
                        arm_playback_fallback(0)
                elif awaiting_agent_playback or playback_fallback_used:
                    awaiting_agent_playback = False
                    playback_fallback_used = False
                    if playback_fallback_task is not None and not playback_fallback_task.done():
                        playback_fallback_task.cancel()
                    playback_fallback_task = None
                    arm_silence_timer()
                continue
            if event == "prompt":
                cancel_silence_timer()
                user_text = str(message.get("voicePrompt", "")).strip()
                if not user_text or len(user_text) > MAX_TURN_LENGTH:
                    await send_voice("I couldn't catch that. Please try again.", True)
                    continue
                task = asyncio.create_task(
                    process_prompt(user_text, interrupted_utterance)
                )
                turn_tasks.add(task)
                task.add_done_callback(turn_tasks.discard)
                interrupted_utterance = None
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Twilio ConversationRelay WebSocket failed")
        try:
            await send_message(
                {"type": "error", "message": "ConversationRelay handler encountered an error."}
            )
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
    finally:
        cancel_silence_timer()
        if caller_memory_task is not None and not caller_memory_task.done():
            caller_memory_task.cancel()
            await asyncio.gather(caller_memory_task, return_exceptions=True)
        for task in turn_tasks:
            task.cancel()
        if turn_tasks:
            await asyncio.gather(*turn_tasks, return_exceptions=True)
        if room is not None:
            room.relays.discard(websocket)
            room.relay_call_sids.pop(websocket, None)
            room.socket_send_locks.pop(websocket, None)
