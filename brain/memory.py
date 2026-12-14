import asyncio
import logging
import os
import threading
from collections import OrderedDict
from functools import lru_cache
from typing import Any

from supabase import Client
from tac.context.memory import MemoryClient

from brain.engine import format_spoken_currency, normalize_spoken_currency

logger = logging.getLogger(__name__)
MEMORY_CACHE_SIZE = 128
MEMORY_RETRIEVAL_TIMEOUT_SECONDS = 0.8
_memory_cache: OrderedDict[str, str] = OrderedDict()
_memory_cache_lock = threading.RLock()


@lru_cache(maxsize=1)
def _orchestrator_memory_client() -> MemoryClient | None:
    from tac import TAC, TACConfig

    tac = TAC(TACConfig.from_env())
    return tac.conversation_memory_client


def _configured_memory_client() -> MemoryClient | None:
    api_key = os.getenv("TWILIO_API_KEY")
    api_secret = os.getenv("TWILIO_API_SECRET")
    if not api_key or not api_secret:
        return None

    store_id = os.getenv("TWILIO_MEMORY_STORE_ID")
    if store_id:
        return MemoryClient(
            store_id=store_id,
            api_key=api_key,
            api_secret=api_secret,
            region=os.getenv("TWILIO_REGION"),
        )

    required_environment = (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_CONVERSATION_CONFIGURATION_ID",
    )
    if all(os.getenv(name) for name in required_environment):
        return _orchestrator_memory_client()
    return None


def _format_memory(items: list[Any]) -> str | None:
    memories = list(
        dict.fromkeys(
            normalize_spoken_currency(" ".join(str(item.content).split()))
            for item in items
            if getattr(item, "content", None)
        )
    )
    if not memories:
        return None
    return " ".join(memories[:3])[:1_000]


def _merge_memories(*memories: str | None) -> str | None:
    merged = list(dict.fromkeys(memory.strip() for memory in memories if memory and memory.strip()))
    return " ".join(merged)[:1_000] or None


async def _twilio_memory(caller_id: str) -> str | None:
    client = await asyncio.to_thread(_configured_memory_client)
    if client is None:
        return None

    lookup = await asyncio.wait_for(
        client.lookup_profile(id_type="phone", value=caller_id),
        timeout=MEMORY_RETRIEVAL_TIMEOUT_SECONDS,
    )
    if not lookup.profiles:
        return None
    memories = await asyncio.wait_for(
        client.retrieve_memory(
            profile_id=lookup.profiles[0],
            query="Previous startup pitches, valuations, and investor verdicts",
            observations_limit=10,
            summaries_limit=5,
            communications_limit=0,
        ),
        timeout=MEMORY_RETRIEVAL_TIMEOUT_SECONDS,
    )
    return _format_memory([*memories.summaries, *memories.observations])


def get_cached_caller_memory(caller_id: str | None) -> str | None:
    if not caller_id:
        return None
    with _memory_cache_lock:
        memory = _memory_cache.get(caller_id)
        if memory is not None:
            _memory_cache.move_to_end(caller_id)
        return memory


def remember_caller_memory(caller_id: str | None, memory: str) -> None:
    if not caller_id or not memory:
        return
    with _memory_cache_lock:
        _memory_cache[caller_id] = memory
        _memory_cache.move_to_end(caller_id)
        while len(_memory_cache) > MEMORY_CACHE_SIZE:
            _memory_cache.popitem(last=False)


def _supabase_memory(caller_id: str, client: Client) -> str | None:
    result = (
        client.table("pitches")
        .select("caller_memory,startup_summary,valuation,verdict,created_at")
        .eq("caller_phone", caller_id)
        .order("created_at", desc=True)
        .limit(3)
        .execute()
    )
    memories = [
        normalize_spoken_currency(row.get("caller_memory"))
        if row.get("caller_memory")
        else (
            f"Previous pitch: {row['startup_summary']} "
            f"Valuation: {format_spoken_currency(int(row['valuation']))}. "
            f"Verdict: {row['verdict']}."
        )
        for row in result.data or []
    ]
    return " ".join(memories)[:1_000] or None


async def fetch_caller_memory(
    caller_id: str | None,
    supabase_client: Client | None,
) -> str | None:
    if not caller_id:
        return None

    cached_memory = get_cached_caller_memory(caller_id)

    async def load_twilio_memory() -> str | None:
        try:
            return await _twilio_memory(caller_id)
        except Exception:
            logger.exception("Twilio Conversation Memory lookup failed")
            return None

    async def load_supabase_memory() -> str | None:
        if supabase_client is None:
            return None
        try:
            return await asyncio.to_thread(
                _supabase_memory,
                caller_id,
                supabase_client,
            )
        except Exception:
            logger.exception("Supabase caller memory lookup failed")
            return None

    twilio_memory, supabase_memory = await asyncio.gather(
        load_twilio_memory(),
        load_supabase_memory(),
    )
    merged = _merge_memories(cached_memory, supabase_memory, twilio_memory)
    if merged:
        remember_caller_memory(caller_id, merged)
    return merged


async def save_caller_memory(caller_id: str | None, memory: str) -> None:
    if not caller_id:
        return
    try:
        client = await asyncio.to_thread(_configured_memory_client)
        if client is None:
            return
        lookup = await client.lookup_profile(id_type="phone", value=caller_id)
        profile_id = (
            lookup.profiles[0]
            if lookup.profiles
            else await client.create_profile(
                {
                    os.getenv("TWILIO_MEMORY_PHONE_TRAIT_GROUP", "Contact"): {
                        os.getenv("TWILIO_MEMORY_PHONE_TRAIT_FIELD", "phone"): caller_id
                    }
                }
            )
        )
        await client.create_observation(
            profile_id=profile_id,
            content=memory,
            source="pitchline",
        )
    except Exception:
        logger.exception("Could not save caller memory to Twilio Conversation Memory")
