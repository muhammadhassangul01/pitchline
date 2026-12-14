import asyncio
import os
import re
import time
from dataclasses import dataclass

from dotenv import load_dotenv
from google import genai
from google.genai import types
from openai import AsyncOpenAI

load_dotenv()

SYSTEM_PROMPT = """
You are Victor Vance, a ruthless, impatient Silicon Valley VC on a live 2-minute pitch hotline.
RULES:
- Reply in 1-2 short, punchy spoken sentences ONLY. Zero markdown, zero lists.
- Sound like a real human on a phone call.
- IMPORTANT: The caller just rudely cut you off mid-sentence while you were saying: "Hold on, what are your actual gross margins—"
Call them out sharply for interrupting, then roast their buzzwords.
"""

USER_TEST_INPUT = (
    "Yeah yeah margins are fine, listen, we are building an AI-powered Web3 "
    "synergy platform that disrupts the paradigm of pet walking using next-gen agents."
)

EXCLUDED_MODEL_TERMS = (
    "whisper",
    "audio",
    "guard",
    "embed",
    "tts",
    "transcription",
    "moderation",
    "image",
)


@dataclass
class BenchmarkResult:
    provider: str
    model: str
    ttft_ms: float
    total_ms: float
    reply: str


def _is_chat_model(model_id: str) -> bool:
    lowered = model_id.lower()
    return not any(term in lowered for term in EXCLUDED_MODEL_TERMS)


def _estimated_model_size(model_id: str) -> float:
    match = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*b(?![a-z])", model_id.lower())
    return float(match.group(1)) if match else 0


def _select_openai_compatible_models(model_ids: list[str]) -> list[str]:
    candidates = sorted({model_id for model_id in model_ids if _is_chat_model(model_id)})
    if len(candidates) <= 3:
        return candidates

    largest = max(candidates, key=lambda model_id: _estimated_model_size(model_id))
    fastest = min(
        (model_id for model_id in candidates if model_id != largest),
        key=lambda model_id: (
            0 if any(term in model_id.lower() for term in ("instant", "fast")) else 1,
            _estimated_model_size(model_id) or float("inf"),
            model_id,
        ),
    )
    remaining = [model_id for model_id in candidates if model_id not in {largest, fastest}]
    balanced = max(remaining, key=lambda model_id: _estimated_model_size(model_id))
    return [fastest, balanced, largest]


def _print_result(result: BenchmarkResult) -> None:
    print(f"\nProvider: {result.provider} | Model ID: {result.model}")
    print(f"TTFT: {result.ttft_ms:.0f} ms | Total latency: {result.total_ms:.0f} ms")
    print(f"Spoken reply: {result.reply}")


async def bench_openai_compat(
    provider: str,
    client: AsyncOpenAI,
    model: str,
) -> BenchmarkResult | None:
    start = time.perf_counter()
    ttft = None
    chunks = []

    try:
        stream = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": USER_TEST_INPUT},
            ],
            temperature=0.8,
            max_tokens=300,
            stream=True,
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content
            if delta:
                if ttft is None:
                    ttft = (time.perf_counter() - start) * 1000
                chunks.append(delta)
        total = (time.perf_counter() - start) * 1000
    except Exception as exc:
        print(f"\nFAILED: {provider} | Model ID: {model} | {exc}")
        return None

    if ttft is None:
        print(f"\nFAILED: {provider} | Model ID: {model} | Stream returned no text")
        return None

    result = BenchmarkResult(provider, model, ttft, total, "".join(chunks).strip())
    _print_result(result)
    return result


async def discover_openai_compatible_models(
    provider: str,
    base_url: str,
    api_key: str | None,
) -> tuple[AsyncOpenAI, list[str]] | None:
    if not api_key:
        print(f"Skipping {provider} (no API key)")
        return None

    client = AsyncOpenAI(base_url=base_url, api_key=api_key)
    try:
        response = await client.models.list()
        model_ids = [model.id for model in response.data if _is_chat_model(model.id)]
    except Exception as exc:
        await client.close()
        print(f"FAILED: {provider} model discovery | {exc}")
        return None

    selected = _select_openai_compatible_models(model_ids)
    print(f"{provider}: discovered {len(model_ids)} chat/text models; benchmarking {selected}")
    return client, selected


async def _stream_gemini(
    client: genai.Client,
    model: str,
    use_thinking_config: bool,
) -> BenchmarkResult:
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        temperature=0.8,
        max_output_tokens=100,
        **(
            {"thinking_config": types.ThinkingConfig(thinking_budget=0)}
            if use_thinking_config
            else {}
        ),
    )
    start = time.perf_counter()
    ttft = None
    chunks = []
    stream = await client.aio.models.generate_content_stream(
        model=model,
        contents=USER_TEST_INPUT,
        config=config,
    )
    async for chunk in stream:
        if chunk.text:
            if ttft is None:
                ttft = (time.perf_counter() - start) * 1000
            chunks.append(chunk.text)
    total = (time.perf_counter() - start) * 1000
    if ttft is None:
        raise RuntimeError("Stream returned no text")
    return BenchmarkResult("Google Gemini", model, ttft, total, "".join(chunks).strip())


async def bench_gemini(client: genai.Client, model: str) -> BenchmarkResult | None:
    try:
        result = await _stream_gemini(client, model, use_thinking_config=True)
    except Exception as exc:
        error_text = str(exc).lower()
        if (
            "thinking" not in error_text
            and "invalid_argument" not in error_text
            and "invalid argument" not in error_text
        ):
            print(f"\nFAILED: Google Gemini | Model ID: {model} | {exc}")
            return None
        print(f"Gemini {model} rejected thinking_config; retrying without it.")
        try:
            result = await _stream_gemini(client, model, use_thinking_config=False)
        except Exception as retry_exc:
            print(
                f"\nFAILED: Google Gemini | Model ID: {model} | "
                f"{retry_exc} (after thinking_config fallback)"
            )
            return None

    _print_result(result)
    return result


def discover_gemini_flash_models(client: genai.Client) -> list[str]:
    models = client.models.list()
    discovered = set()
    for model in models:
        model_id = (model.name or "").removeprefix("models/")
        lowered = model_id.lower()
        is_current_flash = re.match(r"gemini-(?:3(?:\.\d+)?|omni)-.*flash", lowered)
        if not is_current_flash or not _is_chat_model(lowered):
            continue
        supported_actions = getattr(model, "supported_actions", None)
        if supported_actions and not any(
            "generatecontent" in action.lower() for action in supported_actions
        ):
            continue
        discovered.add(model_id)
    return sorted(discovered)


async def main():
    print("Running PitchLine Voice Latency & Realism Benchmark...\n")
    results = []

    providers = (
        (
            "Groq",
            "https://api.groq.com/openai/v1",
            os.getenv("GROQ_API_KEY"),
        ),
        (
            "Cerebras",
            "https://api.cerebras.ai/v1",
            os.getenv("CEREBRAS_API_KEY"),
        ),
    )
    for provider, base_url, api_key in providers:
        discovered = await discover_openai_compatible_models(provider, base_url, api_key)
        if discovered is None:
            continue
        client, models = discovered
        try:
            for model in models:
                result = await bench_openai_compat(provider, client, model)
                if result:
                    results.append(result)
        finally:
            await client.close()

    gemini_api_key = os.getenv("GEMINI_API_KEY")
    if not gemini_api_key:
        print("Skipping Google Gemini (no API key)")
    else:
        client = genai.Client(api_key=gemini_api_key)
        try:
            models = discover_gemini_flash_models(client)
            print(f"Google Gemini: discovered active flash models {models}")
            if "gemini-3.5-flash-lite" not in models:
                print("Skipping gemini-3.5-flash-lite (not listed as an active model)")
            preferred = [
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash",
                "gemini-3.0-flash",
            ]
            selected = [model for model in preferred if model in models]
            selected.extend(model for model in models if model not in selected)
            for model in selected[:3]:
                result = await bench_gemini(client, model)
                if result:
                    results.append(result)
        except Exception as exc:
            print(f"FAILED: Google Gemini model discovery | {exc}")
        finally:
            await client.aio.aclose()

    print("\nSummary (fastest TTFT first)")
    print(f"{'Provider':<16} {'Model ID':<42} {'TTFT (ms)':>10} {'Total (ms)':>11}")
    print("-" * 83)
    for result in sorted(results, key=lambda item: item.ttft_ms):
        print(
            f"{result.provider:<16} {result.model:<42} "
            f"{result.ttft_ms:>10.0f} {result.total_ms:>11.0f}"
        )
    if not results:
        print("No successful model benchmarks.")


if __name__ == "__main__":
    asyncio.run(main())
