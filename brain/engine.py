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
    r"\b(?:offer(?:ing)?|valuation|valu(?:e|ed|ing)|term sheet|"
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


def normalize_tts_spacing(text: str) -> str:
    return _SENTENCE_SPACING.sub(r"\1 ", text)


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


def align_offer_valuation(text: str, valuation: int) -> str:
    """Replace stale numeric offer sentences with the committed room valuation."""
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    aligned: list[str] = []
    for sentence in sentences:
        if _OFFER_CONTEXT.search(sentence) and _MONEY_AMOUNT.search(sentence):
            sentence = (
                f"The offer is at {format_spoken_currency(valuation)}, "
                "the valuation on your PitchLine screen."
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
) -> AsyncGenerator[str, None]:
    """Stream guarded spoken replies, falling back through Cerebras and Gemini."""
    system_prompt = SHARK_1_SYSTEM if active_shark == 1 else SHARK_2_SYSTEM

    if caller_memory:
        system_prompt += (
            "\nCALLER MEMORY (they called before): "
            f"{caller_memory}\nOpen by recognizing their previous pitch and teasing them "
            "about how it went. Use only details in this memory; then ask what changed."
        )
    if valuation is not None and deal_meter is not None and clock_seconds is not None:
        system_prompt += (
            "\nLIVE PITCHLINE ROOM STATE:"
            f"\nDashboard valuation: {format_spoken_currency(valuation)}."
            f"\nDeal Meter: {deal_meter}/100."
            f"\nClock remaining: {clock_seconds} seconds."
            "\nIf you state a numeric offer valuation, use this exact dashboard value. "
            "Never invent or calculate a different valuation."
        )
    if interrupted_utterance:
        system_prompt += (
            "\nThe caller interrupted your exact words: "
            f'"{interrupted_utterance}". Do not repeat or quote that line. Follow the active '
            "shark's interruption rule: Victor briefly acknowledges it; Elena immediately "
            "asserts takeover without acknowledging it."
        )

    messages = [{"role": "system", "content": system_prompt}]
    for message in history[-10:]:
        role = "assistant" if message.get("role") in {"assistant", "model"} else "user"
        messages.append({"role": role, "content": str(message.get("text", ""))})
    messages.append({"role": "user", "content": user_text})

    stream_started = time.perf_counter()
    try:
        client = _shark_client()
    except Exception:
        logger.exception("Could not initialize the Cerebras client for shark streaming")
        client = None

    if client is not None:
        for model in (SHARK_MODEL, SHARK_FALLBACK_MODEL):
            emitted_text = False
            previous_character = ""
            parts: list[str] = []
            attempt_started = time.perf_counter()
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
                        if not emitted_text:
                            ttft_ms = (time.perf_counter() - attempt_started) * 1_000
                            logger.info(
                                "Shark stream served provider=cerebras model=%s ttft_ms=%.1f",
                                model,
                                ttft_ms,
                            )
                        token = normalize_tts_spacing(raw_token)
                        if previous_character in {".", "?", "!"} and raw_token[0].isupper():
                            token = f" {token}"
                        previous_character = raw_token[-1]
                        emitted_text = True
                        parts.append(token)
                if emitted_text:
                    reply = guard_voice_reply("".join(parts))
                    if reply:
                        for token in spoken_reply_chunks(reply):
                            yield token
                        return
                    emitted_text = False
                    raise RuntimeError(f"Cerebras model {model} returned no usable reply text")
                raise RuntimeError(f"Cerebras model {model} returned no reply text")
            except Exception:
                logger.exception(
                    "Cerebras model %s failed%s",
                    model,
                    " after emitting reply text" if emitted_text else "; trying next provider",
                )
                if emitted_text:
                    reply = guard_voice_reply("".join(parts))
                    for token in spoken_reply_chunks(reply):
                        yield token
                    return

    gemini_started = time.perf_counter()
    gemini_emitted_text = False
    try:
        transcript = "\n".join(
            f"{'Founder' if message['role'] == 'user' else 'Investor'}: {message['content']}"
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
        async for chunk in response_stream:
            raw_token = chunk.text
            if isinstance(raw_token, str) and raw_token:
                if not gemini_emitted_text:
                    ttft_ms = (time.perf_counter() - gemini_started) * 1_000
                    logger.info(
                        "Shark stream served provider=gemini model=%s ttft_ms=%.1f",
                        EVALUATOR_MODEL,
                        ttft_ms,
                    )
                    gemini_emitted_text = True
                token = normalize_tts_spacing(raw_token)
                if previous_character in {".", "?", "!"} and raw_token[0].isupper():
                    token = f" {token}"
                previous_character = raw_token[-1]
                parts.append(token)
        if gemini_emitted_text:
            reply = guard_voice_reply("".join(parts))
            if reply:
                for token in spoken_reply_chunks(reply):
                    yield token
                return
        raise RuntimeError(f"Gemini model {EVALUATOR_MODEL} returned no reply text")
    except Exception:
        logger.exception(
            "Gemini model %s failed to stream a shark reply",
            EVALUATOR_MODEL,
        )
        if gemini_emitted_text:
            reply = guard_voice_reply("".join(parts))
            for token in spoken_reply_chunks(reply):
                yield token
            return

    fallback_line = (
        "Hold on, you're cutting out—give me your actual monthly revenue numbers."
    )
    logger.warning(
        "Shark stream served provider=static-fallback model=guaranteed-line ttft_ms=%.1f",
        (time.perf_counter() - stream_started) * 1_000,
    )
    for token in spoken_reply_chunks(guard_voice_reply(fallback_line)):
        yield token


async def evaluate_turn(
    history: list[dict],
    user_text: str,
    caller_memory: str | None = None,
    active_shark: int = 1,
    elena_offer_made: bool = False,
) -> EvalResult:
    """Evaluate the latest pitch turn using Gemini's constrained JSON output."""
    transcript = "\n".join(
        f"{message.get('role', 'user').upper()}: {message.get('text', '')}"
        for message in history[-8:]
    )
    prompt = (
        f"Recent transcript:\n{transcript}\n\n"
        f"Current active shark: {active_shark}.\n"
        f"Elena has already made an offer: {elena_offer_made}.\n\n"
        f"Latest founder turn:\nUSER: {user_text}"
    )
    if caller_memory:
        prompt = f"Previous pitch summary: {caller_memory}\n\n{prompt}"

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
    except Exception:
        logger.exception(
            "Gemini model %s evaluation failed; falling back to Cerebras %s",
            EVALUATOR_MODEL,
            SHARK_MODEL,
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
    except Exception:
        logger.exception("Cerebras evaluation fallback failed using model %s", SHARK_MODEL)
        raise
