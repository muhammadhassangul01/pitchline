import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main
from brain.engine import EvalResult
from brain.memory import (
    MEMORY_RETRIEVAL_TIMEOUT_SECONDS,
    fetch_caller_memory,
    format_returning_caller_memory,
    get_cached_caller_memory,
    remember_caller_memory,
    save_caller_memory,
)
from fastapi.testclient import TestClient


class CallerMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_twilio_memory_uses_profile_lookup_and_recall(self):
        memory_client = SimpleNamespace(
            lookup_profile=AsyncMock(return_value=SimpleNamespace(profiles=["profile-id"])),
            retrieve_memory=AsyncMock(
                return_value=SimpleNamespace(
                    summaries=[
                        SimpleNamespace(
                            content=(
                                "The last case was rejected. "
                                "The internal valuation was $500,000."
                            )
                        )
                    ],
                    observations=[],
                )
            ),
        )

        with patch("brain.memory._configured_memory_client", return_value=memory_client):
            memory = await fetch_caller_memory("+1555123000004", None)

        self.assertEqual(memory, "The last case was rejected.")
        self.assertNotIn("$", memory)
        self.assertNotIn("valuation", memory.lower())
        memory_client.lookup_profile.assert_awaited_once_with(
            id_type="phone",
            value="+1555123000004",
        )
        memory_client.retrieve_memory.assert_awaited_once()

    async def test_caller_memory_falls_back_to_supabase_after_twilio_error(self):
        query = Mock()
        query.select.return_value = query
        query.eq.return_value = query
        query.order.return_value = query
        query.limit.return_value = query
        query.execute.return_value = SimpleNamespace(
            data=[
                {
                    "startup_summary": "A solar monitoring startup.",
                    "valuation": 750_000,
                    "verdict": "NOT FUNDED",
                }
            ]
        )
        supabase_client = Mock()
        supabase_client.table.return_value = query

        with patch(
            "brain.memory._configured_memory_client",
            side_effect=RuntimeError("Twilio Memory is unavailable"),
        ):
            memory = await fetch_caller_memory("+1555123000005", supabase_client)

        self.assertEqual(
            memory,
            "Previous broadcast direction: A solar monitoring startup. "
            "Broadcast outcome: NETWORK PULLED.",
        )
        self.assertNotIn("$", memory)
        self.assertNotIn("Bounty", memory)
        supabase_client.table.assert_called_once_with("pitches")
        query.eq.assert_called_once_with("caller_phone", "+1555123000005")

    def test_returning_memory_identifies_a_previous_broadcast_caller(self):
        memory = format_returning_caller_memory("Prior broadcast: advice was vague.")

        self.assertEqual(
            memory,
            "RETURNING CALLER: This phone number has prior broadcast coaching history. "
            "Prior broadcast: advice was vague.",
        )

    async def test_memory_timeout_merges_instant_cache_with_supabase(self):
        caller_id = "+15550000008"
        cache_memory = "The last pitch missed its customer targets."
        supabase_memory = "The pitch received a NOT FUNDED verdict."
        remember_caller_memory(caller_id, cache_memory)
        query = Mock()
        query.select.return_value = query
        query.eq.return_value = query
        query.order.return_value = query
        query.limit.return_value = query
        query.execute.return_value = SimpleNamespace(
            data=[{"caller_memory": supabase_memory}]
        )
        supabase_client = Mock()
        supabase_client.table.return_value = query

        async def stalled_recall(**_kwargs):
            await asyncio.Event().wait()

        memory_client = SimpleNamespace(
            lookup_profile=AsyncMock(return_value=SimpleNamespace(profiles=["profile-id"])),
            retrieve_memory=AsyncMock(side_effect=stalled_recall),
        )
        with patch("brain.memory._configured_memory_client", return_value=memory_client):
            memory = await fetch_caller_memory(caller_id, supabase_client)

        self.assertEqual(MEMORY_RETRIEVAL_TIMEOUT_SECONDS, 0.8)
        self.assertIn(cache_memory, memory)
        self.assertIn(supabase_memory, memory)
        self.assertEqual(get_cached_caller_memory(caller_id), memory)
        memory_client.retrieve_memory.assert_awaited_once()

    async def test_saving_memory_creates_profile_then_observation(self):
        memory_client = SimpleNamespace(
            lookup_profile=AsyncMock(return_value=SimpleNamespace(profiles=[])),
            create_profile=AsyncMock(return_value="profile-id"),
            create_observation=AsyncMock(),
        )

        with patch("brain.memory._configured_memory_client", return_value=memory_client):
            await save_caller_memory(
                "+1555123000006",
                "The caller pitched solar monitoring; the pitch received a NOT FUNDED verdict.",
            )

        memory_client.create_profile.assert_awaited_once_with(
            {"Contact": {"phone": "+1555123000006"}}
        )
        memory_client.create_observation.assert_awaited_once()

    def test_setup_memory_is_injected_into_the_first_twilio_turn(self):
        memory_text = "The last pitch was rejected at $500K; what changed?"
        captured_memory = {}
        stream_started = threading.Event()

        async def fake_memory(caller_id, supabase_client):
            self.assertEqual(caller_id, "+1555123000007")
            return memory_text

        async def fake_stream(*_args, **kwargs):
            captured_memory["value"] = kwargs["caller_memory"]
            stream_started.set()
            yield "What changed since your last pitch?"

        async def fake_evaluate(*_args, **_kwargs):
            return EvalResult(
                deal_meter_delta=0,
                valuation_delta=0,
                clock_delta_seconds=0,
                red_flag=None,
                green_flag=None,
                should_hang_up=False,
                deal_closed=False,
                startup_summary="Solar monitoring for commercial rooftops.",
                verdict_note="The founder gave a clear update.",
            )

        with TestClient(main.app) as client:
            original_pins = set(main.rooms)
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_supabase_client", return_value=None),
                patch.object(main, "fetch_caller_memory", fake_memory),
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json(
                    {
                        "type": "setup",
                        "callSid": "CA-memory-test",
                        "caller_id": "+1555123000007",
                        "customParameters": {},
                    }
                )
                socket.send_json(
                    {"type": "prompt", "voicePrompt": "We have a new product."}
                )
                self.assertTrue(stream_started.wait(timeout=2))

            self.assertEqual(
                captured_memory["value"],
                format_returning_caller_memory(memory_text),
            )
            for pin in set(main.rooms) - original_pins:
                room = main.rooms.pop(pin)
                main.rooms_by_id.pop(room.room_id, None)

    def test_setup_uses_cached_memory_without_waiting_for_twilio(self):
        caller_id = "+1555123000008"
        cached_memory = "The caller's last pitch missed its customer targets."
        remember_caller_memory(caller_id, cached_memory)
        captured_memory = {}
        stream_started = threading.Event()

        async def stalled_memory_lookup(_caller_id, _supabase_client):
            await asyncio.Event().wait()

        async def fake_stream(*_args, **kwargs):
            captured_memory["value"] = kwargs["caller_memory"]
            stream_started.set()
            yield "What changed since then?"

        async def fake_evaluate(*_args, **_kwargs):
            return EvalResult(
                deal_meter_delta=0,
                valuation_delta=0,
                clock_delta_seconds=0,
                red_flag=None,
                green_flag=None,
                should_hang_up=False,
                deal_closed=False,
                startup_summary="Solar monitoring for commercial rooftops.",
                verdict_note="The founder gave a clear update.",
            )

        with TestClient(main.app) as client:
            original_pins = set(main.rooms)
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_supabase_client", return_value=None),
                patch.object(main, "fetch_caller_memory", stalled_memory_lookup),
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json(
                    {
                        "type": "setup",
                        "caller_id": caller_id,
                        "customParameters": {},
                    }
                )
                socket.send_json(
                    {"type": "prompt", "voicePrompt": "We changed our pricing."}
                )
                self.assertTrue(stream_started.wait(timeout=0.5))

            self.assertEqual(
                captured_memory["value"],
                format_returning_caller_memory(cached_memory),
            )
            for pin in set(main.rooms) - original_pins:
                room = main.rooms.pop(pin)
                main.rooms_by_id.pop(room.room_id, None)

    async def test_call_end_writes_memory_to_cache_and_supabase_pitch(self):
        caller_id = "+1555123000009"
        room = main.Room("9102", main._new_state())
        room.caller_phone = caller_id
        stored_pitches = []

        async def capture_pitch(pitch):
            stored_pitches.append(pitch)

        async def noop(*_args, **_kwargs):
            return None

        with (
            patch.object(main, "_store_pitch", capture_pitch),
            patch.object(main, "_send_simulators", noop),
            patch.object(main, "_broadcast_state", noop),
            patch.object(main, "_broadcast", noop),
            patch.object(main, "_send_relays", noop),
            patch.object(main, "save_caller_memory", new_callable=AsyncMock),
            patch("main.asyncio.sleep", new_callable=AsyncMock),
        ):
            await main._finish_room(room, "timeout")

        memory = get_cached_caller_memory(caller_id)
        self.assertEqual(stored_pitches[0]["caller_phone"], caller_id)
        self.assertEqual(stored_pitches[0]["caller_memory"], memory)
        self.assertIn("broadcast was PULLED", memory)


if __name__ == "__main__":
    unittest.main()
