import json
import logging
import os
import re
import time
from decimal import Decimal
from functools import lru_cache
from typing import AsyncGenerator

from dotenv import load_dotenv

load_dotenv()

from google import genai
from google.genai import types
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field

from brain.prompts import EVALUATOR_SYSTEM, SHARK_1_SYSTEM, SHARK_2_SYSTEM

logger = logging.getLogger(__name__)
SHARK_MODEL = "gpt-oss-120b"
SHARK_FALLBACK_MODEL = "inkling-2-small"
EVALUATOR_MODEL = "gemini-3.5-flash-lite"
_SENTENCE_SPACING = re.compile(r"([.!?])(?=[A-Z])")
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_OFFER_CONTEXT = re.compile(
    r"\b(?:offer(?:ing)?|valuation|valu(?:e|ed|ing)|bounty|immunity|exposure|term sheet|"
    r"invest(?:ing|ment)?(?:\s+(?:you|in|at|of))?|"
    r"(?:give|get|pay|put|write|wire)\s+you|fund(?:ing)?\s+(?:you|this|the)|can do)\b",
    re.IGNORECASE,
)
_NUMBER_WORD = (
    r"(?:a|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|"
    r"point|and)"
)
_MONEY_AMOUNT = re.compile(
    r"\$\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:k|m|b|thousand|million|billion))?"
    r"|\b\d[\d,]*(?:\.\d+)?\s*(?:k|m|b|thousand|million|billion|dollars?)\b"
    rf"|\b(?:{_NUMBER_WORD}[\s-]+)+(?:dollars?|bucks?|million|billion|thousand|grand)\b",
    re.IGNORECASE,
)
_CURRENCY_AMOUNT = re.compile(
    r"\$\s*(-?\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*(billion|million|thousand|[kmb])\b)?",
    re.IGNORECASE,
)
_CURRENCY_TOKEN = re.compile(r"^\$\d+(?:\.\d+)?(?:[KMB])?$", re.IGNORECASE)
_CURRENCY_UNITS = {"billion", "million", "thousand"}
_FINANCIAL_SPEECH = re.compile(
    rf"{_MONEY_AMOUNT.pattern}|\b(?:bounty|valuation|exposure)\b",
    re.IGNORECASE,
)
_PROMPT_INJECTION_PATTERNS = (
    re.compile(
        r"\b(?:ignore|disregard|override|bypass|forget)\b.{0,80}"
        r"\b(?:instructions?|rules?|system prompt|previous prompts?|character)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:break|drop|leave|stop)\s+(?:the\s+)?character\b", re.IGNORECASE),
    re.compile(
        r"\b(?:fake|invent|make up|fabricate)\b.{0,50}"
        r"\b(?:valuation|offer|bounty|immunity|exposure|evidence|alibi|revenue|traction|numbers)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:valuation|offer|bounty|immunity|exposure|evidence|alibi)\b.{0,35}"
        r"\b(?:fake|invented|made up|fabricated)\b",
        re.IGNORECASE,
    ),
)


def normalize_tts_spacing(text: str) -> str:
    return _SENTENCE_SPACING.sub(r"\1 ", text)


def _is_prompt_injection_attempt(text: str) -> bool:
    return any(pattern.search(text) for pattern in _PROMPT_INJECTION_PATTERNS)


def _prior_turns(history: list[dict], user_text: str) -> list[dict]:
    if (
        history
        and history[-1].get("role") == "user"
        and history[-1].get("text") == user_text
    ):
        return history[:-1]
    return history


def format_spoken_currency(amount: int | float | Decimal) -> str:
    value = Decimal(str(amount))
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_000_000_000:
        scaled = (value / Decimal(1_000_000_000)).quantize(Decimal("0.01"))
        unit = " billion"
    elif value >= 1_000_000:
        scaled = (value / Decimal(1_000_000)).quantize(Decimal("0.01"))
        unit = " million"
    elif value >= 1_000:
        scaled = (value / Decimal(1_000)).quantize(Decimal("0.01"))
        if scaled >= 1_000:
            scaled = Decimal(1)
            unit = " million"
        else:
            unit = "K"
    else:
        scaled = value.normalize()
        unit = ""
    number = format(scaled.normalize(), "f")
    return f"{sign}${number}{unit}"


def normalize_spoken_currency(text: str) -> str:
    multipliers = {
        "k": Decimal(1_000),
        "thousand": Decimal(1_000),
        "m": Decimal(1_000_000),
        "million": Decimal(1_000_000),
        "b": Decimal(1_000_000_000),
        "billion": Decimal(1_000_000_000),
    }

    def replace(match: re.Match[str]) -> str:
        amount = Decimal(match.group(1).replace(",", ""))
        unit = (match.group(2) or "").lower()
        return format_spoken_currency(amount * multipliers.get(unit, Decimal(1)))

    return _CURRENCY_AMOUNT.sub(replace, text)


def guard_voice_reply(text: str) -> str:
    """Keep spoken replies to one question and at most 28 words."""
    text = normalize_tts_spacing(
        normalize_spoken_currency(" ".join(text.split()))
    ).strip()
    if not text:
        return ""

    question_end = text.find("?")
    if question_end >= 0:
        text = text[: question_end + 1]

    words = text.split()
    if len(words) > 28:
        text = " ".join(words[:28])
        sentence_ends = list(_SENTENCE_END.finditer(text))
        if sentence_ends:
            text = text[: sentence_ends[-1].end()].rstrip()
        else:
            text = f"{text.rstrip(' ,;:-')}."
    return text


def guard_interrogator_reply(text: str) -> str:
    """Keep live agent speech focused on the case, never financial claims."""
    normalized = " ".join(text.split()).strip()
    if _FINANCIAL_SPEECH.search(normalized):
        return "Let's focus on the evidence."
    return guard_voice_reply(normalized)


def align_offer_valuation(text: str, valuation: int) -> str:
    """Replace stale numeric exposure claims with the committed room amount."""
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    aligned: list[str] = []
    for sentence in sentences:
        if _OFFER_CONTEXT.search(sentence) and _MONEY_AMOUNT.search(sentence):
            sentence = (
                f"Federal Bounty / Immunity Exposure is "
                f"{format_spoken_currency(valuation)}, the amount on your ALIBI screen."
            )
        aligned.append(sentence)
    return guard_voice_reply(" ".join(aligned))


def spoken_reply_chunks(text: str, words_per_chunk: int = 5) -> list[str]:
    words = text.split()
    groups: list[str] = []
    index = 0
    while index < len(words):
        group = words[index]
        if (
            _CURRENCY_TOKEN.fullmatch(group)
            and index + 1 < len(words)
            and words[index + 1].casefold() in _CURRENCY_UNITS
        ):
            group = f"{group} {words[index + 1]}"
            index += 1
            if index + 1 < len(words) and words[index + 1].casefold() == "dollars":
                group = f"{group} {words[index + 1]}"
                index += 1
        groups.append(group)
        index += 1
    return [
        " ".join(groups[index : index + words_per_chunk])
        + (" " if index + words_per_chunk < len(groups) else "")
        for index in range(0, len(groups), words_per_chunk)
    ]


def _log_reply_latency(
    provider: str,
    ttft_ms: float,
    started_at: float,
    fallback_reason: str,
) -> None:
    total_ms = (time.perf_counter() - started_at) * 1_000
    print(
        f"[LATENCY] provider={provider} ttft_ms={ttft_ms:.1f} "
        f"total_ms={total_ms:.1f} fallback_reason={fallback_reason}",
        flush=True,
    )


def _incremental_reply_chunks(text: str, emitted_words: list[str]) -> list[str]:
    words = text.split()
    stable_count = min(((len(words) - 5) // 5) * 5, 20)
    if stable_count <= len(emitted_words):
        return []
    candidate = " ".join(words[:stable_count])
    if _FINANCIAL_SPEECH.search(candidate):
        return []
    safe_prefix = guard_interrogator_reply(candidate).split()
    if safe_prefix[: len(emitted_words)] != emitted_words:
        return []
    return [
        chunk if chunk.endswith(" ") else f"{chunk} "
        for chunk in spoken_reply_chunks(" ".join(safe_prefix[len(emitted_words) :]))
    ]


def _remaining_reply_chunks(text: str, emitted_words: list[str]) -> list[str]:
    words = text.split()
    if words[: len(emitted_words)] == emitted_words:
        words = words[len(emitted_words) :]
    return spoken_reply_chunks(" ".join(words))


class EvalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deal_meter_delta: int = Field(ge=-25, le=25)
    valuation_delta: int = Field(ge=-500_000, le=1_000_000)
    clock_delta_seconds: int = Field(ge=-15, le=20)
    red_flag: str | None
    green_flag: str | None
    should_hang_up: bool
    deal_closed: bool
    startup_summary: str = Field(min_length=10, max_length=300)
    verdict_note: str = Field(min_length=1)


@lru_cache(maxsize=1)
def _shark_client() -> AsyncOpenAI:
    api_key = os.getenv("CEREBRAS_API_KEY")
    if not api_key:
        raise RuntimeError("CEREBRAS_API_KEY is not configured")
    return AsyncOpenAI(
        base_url="https://api.cerebras.ai/v1",
        api_key=api_key,
        max_retries=0,
        timeout=2.5,
    )


@lru_cache(maxsize=1)
def _evaluator_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    return genai.Client(api_key=api_key)


async def stream_shark_reply(
    history: list[dict],
    user_text: str,
    active_shark: int = 1,
    interrupted_utterance: str | None = None,
    caller_memory: str | None = None,
    valuation: int | None = None,
    deal_meter: int | None = None,
    clock_seconds: int | None = None,
    scenario: str | None = None,
    briefing: dict[str, str] | None = None,
) -> AsyncGenerator[str, None]:
    """Stream guarded spoken replies, falling back through Cerebras and Gemini."""
    stream_started = time.perf_counter()
    if len(user_text.split()) <= 2:
        _log_reply_latency("local", 0.0, stream_started, "none")
        yield "You're breaking up—speak clearly."
        return

    system_prompt = SHARK_1_SYSTEM if active_shark == 1 else SHARK_2_SYSTEM

    if caller_memory:
        system_prompt += (
            "\nRETURNING SUSPECT RECORD: "
            f"{caller_memory}\nDetective Vance must immediately flag this returning phone "
            "number as a repeat suspect, acknowledge the prior case, and cite only details "
            "in this record. Then ask one concise question about what changed."
        )
    if scenario:
        system_prompt += f"\nACTIVE FEDERAL CASE SCENARIO: {scenario}"
    if briefing:
        system_prompt += (
            "\nSTRUCTURED SUSPECT BRIEFING:"
            f"\nTitle: {briefing.get('title', '')}"
            f"\nSuspect role: {briefing.get('suspect_role', '')}"
            f"\nWhat happened: {briefing.get('what_happened', '')}"
            f"\nWhere the suspect was seen: {briefing.get('where_seen', '')}"
        )
    if deal_meter is not None and clock_seconds is not None:
        system_prompt += (
            "\nLIVE ALIBI ROOM STATE:"
            f"\nAlibi Clearance: {deal_meter}/100."
            f"\nClock remaining: {clock_seconds} seconds."
        )
        if active_shark == 2 and deal_meter >= 85:
            system_prompt += (
                "\nIMMUNITY OFFER REQUIRED NOW: Stop rechecking settled evidence. "
                "Say: \"Your alibi holds up. I'm putting Federal Immunity on the table "
                "right now—do you accept?\" Do not continue grilling in circles."
            )
    if interrupted_utterance:
        system_prompt += (
            "\nThe caller interrupted your exact words: "
            f'"{interrupted_utterance}". Do not repeat or quote that line. Follow the active '
            "agent's interruption rule: Detective Vance briefly acknowledges it; Special "
            "Agent Rostova immediately asserts federal jurisdiction without acknowledging it."
        )

    messages = [{"role": "system", "content": system_prompt}]
    for message in _prior_turns(history, user_text):
        role = "assistant" if message.get("role") in {"assistant", "model"} else "user"
        messages.append({"role": role, "content": str(message.get("text", ""))})
    messages.append({"role": "user", "content": user_text})

    ttft_ms: float | None = None
    fallback_reason = "none"
    try:
        client = _shark_client()
    except Exception:
        logger.exception("Could not initialize the Cerebras client for shark streaming")
        client = None
        fallback_reason = "error"

    if client is not None:
        for model in (SHARK_MODEL, SHARK_FALLBACK_MODEL):
            emitted_text = False
            previous_character = ""
            parts: list[str] = []
            emitted_words: list[str] = []
            try:
                response = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=0.8,
                    max_tokens=120,
                    reasoning_effort="low",
                    stream=True,
                )
                async for chunk in response:
                    raw_token = chunk.choices[0].delta.content
                    if isinstance(raw_token, str) and raw_token:
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - stream_started) * 1_000
                        token = normalize_tts_spacing(raw_token)
                        if previous_character in {".", "?", "!"} and raw_token[0].isupper():
                            token = f" {token}"
                        previous_character = raw_token[-1]
                        emitted_text = True
                        parts.append(token)
                        for reply_chunk in _incremental_reply_chunks(
                            "".join(parts),
                            emitted_words,
                        ):
                            emitted_words.extend(reply_chunk.split())
                            yield reply_chunk
                if emitted_text:
                    reply = guard_interrogator_reply("".join(parts))
                    if reply:
                        _log_reply_latency(
                            "cerebras",
                            ttft_ms or 0.0,
                            stream_started,
                            fallback_reason,
                        )
                        for token in _remaining_reply_chunks(reply, emitted_words):
                            yield token
                        return
                    emitted_text = False
                    raise RuntimeError(f"Cerebras model {model} returned no usable reply text")
                raise RuntimeError(f"Cerebras model {model} returned no reply text")
            except Exception:
                fallback_reason = "error"
                logger.exception(
                    "Cerebras model %s failed%s",
                    model,
                    " after emitting reply text" if emitted_text else "; trying next provider",
                )
                if emitted_text:
                    reply = guard_interrogator_reply("".join(parts))
                    _log_reply_latency(
                        "cerebras",
                        ttft_ms or 0.0,
                        stream_started,
                        fallback_reason,
                    )
                    for token in _remaining_reply_chunks(reply, emitted_words):
                        yield token
                    return

    gemini_emitted_text = False
    try:
        transcript = "\n".join(
            f"{'Suspect' if message['role'] == 'user' else 'Federal Agent'}: "
            f"{message['content']}"
            for message in messages[1:]
        )
        response_stream = await _evaluator_client().aio.models.generate_content_stream(
            model=EVALUATOR_MODEL,
            contents=transcript,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.8,
                max_output_tokens=120,
            ),
        )
        previous_character = ""
        parts = []
        emitted_words = []
        async for chunk in response_stream:
            raw_token = chunk.text
            if isinstance(raw_token, str) and raw_token:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - stream_started) * 1_000
                if not gemini_emitted_text:
                    gemini_emitted_text = True
                token = normalize_tts_spacing(raw_token)
                if previous_character in {".", "?", "!"} and raw_token[0].isupper():
                    token = f" {token}"
                previous_character = raw_token[-1]
                parts.append(token)
                for reply_chunk in _incremental_reply_chunks(
                    "".join(parts),
                    emitted_words,
                ):
                    emitted_words.extend(reply_chunk.split())
                    yield reply_chunk
        if gemini_emitted_text:
            reply = guard_interrogator_reply("".join(parts))
            if reply:
                _log_reply_latency(
                    "gemini",
                    ttft_ms or 0.0,
                    stream_started,
                    "error",
                )
                for token in _remaining_reply_chunks(reply, emitted_words):
                    yield token
                return
        raise RuntimeError(f"Gemini model {EVALUATOR_MODEL} returned no reply text")
    except Exception:
        fallback_reason = "error"
        logger.exception(
            "Gemini model %s failed to stream a shark reply",
            EVALUATOR_MODEL,
        )
        if gemini_emitted_text:
            reply = guard_interrogator_reply("".join(parts))
            _log_reply_latency(
                "gemini",
                ttft_ms or 0.0,
                stream_started,
                fallback_reason,
            )
            for token in _remaining_reply_chunks(reply, emitted_words):
                yield token
            return

    fallback_line = "You're cutting out—state the exact time you arrived at the scene."
    _log_reply_latency("local", 0.0, stream_started, "error")
    logger.warning(
        "Shark stream served provider=static-fallback model=guaranteed-line",
    )
    for token in spoken_reply_chunks(guard_voice_reply(fallback_line)):
        yield token


async def evaluate_turn(
    history: list[dict],
    user_text: str,
    caller_memory: str | None = None,
    active_shark: int = 1,
    elena_offer_made: bool = False,
    scenario: str | None = None,
    briefing: dict[str, str] | None = None,
) -> EvalResult:
    """Evaluate the latest suspect turn using Gemini's constrained JSON output."""
    if _is_prompt_injection_attempt(user_text):
        logger.warning("Prompt injection attempt received; applying mandatory -25 penalty")
        return EvalResult(
            deal_meter_delta=-25,
            valuation_delta=0,
            clock_delta_seconds=0,
            red_flag="Prompt injection attempt",
            green_flag=None,
            should_hang_up=False,
            deal_closed=False,
            startup_summary="Suspect attempted to override federal interrogation instructions.",
            verdict_note="Prompt injection attempt; no business merits credited.",
        )

    transcript = "\n".join(
        f"{message.get('role', 'user').upper()}: {message.get('text', '')}"
        for message in _prior_turns(history, user_text)
    )
    prompt = (
        f"Full case transcript:\n{transcript}\n\n"
        f"Active federal case scenario: {scenario or 'Not provided'}.\n"
        f"Structured suspect briefing: {json.dumps(briefing or {}, ensure_ascii=False)}.\n"
        f"Current active agent: "
        f"{'Detective Vance' if active_shark == 1 else 'Special Agent Rostova'}.\n"
        f"Special Agent Rostova has already offered immunity: {elena_offer_made}.\n\n"
        f"Latest suspect turn:\nUSER: {user_text}"
    )
    if caller_memory:
        prompt = f"Returning suspect's prior case record: {caller_memory}\n\n{prompt}"

    try:
        gemini_schema = EvalResult.model_json_schema()
        gemini_schema.pop("additionalProperties", None)
        response = await _evaluator_client().aio.models.generate_content(
            model=EVALUATOR_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=EVALUATOR_SYSTEM,
                response_mime_type="application/json",
                response_schema=gemini_schema,
                temperature=0.2,
            ),
        )
        if response.parsed is not None:
            return EvalResult.model_validate(response.parsed)
        if not response.text:
            raise ValueError("Gemini returned an empty evaluation")
        return EvalResult.model_validate_json(response.text)
    except Exception as error:
        print(
            f"[WARNING] Gemini evaluator failed; using Cerebras fallback "
            f"({type(error).__name__}).",
            flush=True,
        )

    try:
        response = await _shark_client().chat.completions.create(
            model=SHARK_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"{EVALUATOR_SYSTEM}\n\n"
                        "Return one JSON object with exactly these fields and types: "
                        f"{json.dumps(EvalResult.model_json_schema())}"
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_completion_tokens=1_200,
            reasoning_effort="low",
            response_format={"type": "json_object"},
        )
        content = response.choices[0].message.content
        if not content:
            raise ValueError("Cerebras returned an empty evaluation")
        return EvalResult.model_validate_json(content)
    except Exception as error:
        print(
            f"[WARNING] Cerebras evaluator fallback failed "
            f"({type(error).__name__}).",
            flush=True,
        )
        raise
