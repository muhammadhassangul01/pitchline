import asyncio
import copy
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main
from brain.engine import EvalResult
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def _evaluation(**overrides):
    values = {
        "deal_meter_delta": 0,
        "valuation_delta": 0,
        "clock_delta_seconds": 0,
        "red_flag": None,
        "green_flag": None,
        "should_hang_up": False,
        "deal_closed": False,
        "startup_summary": "GlacierGrid cuts refrigeration costs for cold-storage operators.",
        "verdict_note": "The founder supplied measurable operating metrics.",
    }
    values.update(overrides)
    return EvalResult(**values)


class RoomIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_room_restores_missing_briefing_from_its_title(self):
        expected = main.CRIME_BRIEFINGS[1]
        room = main.Room(
            "4822",
            {
                "scenario": "Legacy scenario record",
                "title": expected["title"],
                "briefing": {"title": expected["title"]},
                "deal_meter": 40,
                "clock_seconds": 90,
            },
        )
        try:
            for field in ("title", "suspect_role", "what_happened", "where_seen"):
                self.assertEqual(room.state[field], expected[field])
            document = main._room_document(room)
            for field in ("title", "suspect_role", "what_happened", "where_seen"):
                self.assertEqual(document[field], expected[field])
                self.assertEqual(document["state"][field], expected[field])
        finally:
            main.rooms.pop(room.pin, None)
            main.rooms_by_id.pop(room.room_id, None)

    async def test_room_and_founder_ids_bind_room_lookup(self):
        room = main.Room("4821", main._new_state())
        main.rooms[room.pin] = room
        main.rooms_by_id[room.room_id] = room
        try:
            self.assertEqual(
                main._room_for_binding(room.room_id, room.room_id, room.founder_id),
                room,
            )
            self.assertEqual(
                main._room_for_binding(room.pin, room.room_id, room.founder_id),
                room,
            )
            self.assertIsNone(
                main._room_for_binding(room.room_id, room.room_id, "wrong-founder")
            )
            self.assertIsNone(
                main._room_for_binding(room.room_id, "wrong-room", room.founder_id)
            )
            self.assertEqual(room.state["room_id"], room.room_id)
            self.assertEqual(room.state["founder_id"], room.founder_id)
        finally:
            main.rooms.pop(room.pin, None)
            main.rooms_by_id.pop(room.room_id, None)

    def test_room_creation_lookup_and_websocket_join_are_bound(self):
        with TestClient(main.app) as client:
            response = client.post("/api/room")
            self.assertEqual(response.status_code, 200)
            room = response.json()
            self.assertEqual(room["state"]["clock_seconds"], 90)
            self.assertEqual(room["state"]["clock_limit_seconds"], 90)

            override_response = client.post("/api/room", json={"clock_seconds": 23})
            self.assertEqual(override_response.status_code, 200)
            override = override_response.json()
            self.assertEqual(override["state"]["clock_seconds"], 23)
            self.assertEqual(override["state"]["clock_limit_seconds"], 23)

            lookup = client.get(
                f"/api/room/{room['room_id']}",
                params={"founder_id": room["founder_id"]},
            )
            self.assertEqual(lookup.status_code, 200)
            self.assertEqual(lookup.json()["pin"], room["pin"])
            denied = client.get(
                f"/api/room/{room['room_id']}",
                params={"founder_id": "not-the-founder"},
            )
            self.assertEqual(denied.status_code, 404)

            main.memory_pitches["shared-verdict-test"] = {
                "id": "shared-verdict-test",
                "founder_id": room["founder_id"],
                "room_id": room["room_id"],
                "caller_phone": "+15551234567",
                "verdict": "FUNDED",
            }
            shared = client.get("/api/verdict/shared-verdict-test")
            self.assertEqual(shared.status_code, 200)
            self.assertNotIn("founder_id", shared.json())
            self.assertNotIn("caller_phone", shared.json())
            main.memory_pitches.pop("shared-verdict-test", None)

            binding = f"room_id={room['room_id']}&founder_id={room['founder_id']}"
            with patch.object(main, "_start_clock", new=lambda _room: None):
                with client.websocket_connect(f"/ws/sim/{room['room_id']}?{binding}") as socket:
                    socket.send_json({
                        "type": "join",
                        "room_id": room["room_id"],
                        "founder_id": room["founder_id"],
                    })
                    self.assertEqual(socket.receive_json()["type"], "joined")
                    self.assertEqual(socket.receive_json()["type"], "state")

                with client.websocket_connect(f"/ws/sim/{room['room_id']}?{binding}") as socket:
                    socket.send_json({
                        "type": "join",
                        "room_id": room["room_id"],
                        "founder_id": "not-the-founder",
                    })
                    self.assertEqual(socket.receive_json()["type"], "error")
                    with self.assertRaises(WebSocketDisconnect):
                        socket.receive_json()

            for created in (room, override):
                main.rooms.pop(created["pin"], None)
                main.rooms_by_id.pop(created["room_id"], None)

    def test_browser_simulator_runs_a_bound_turn_without_twilio(self):
        async def fake_stream(*_args, **_kwargs):
                yield "The unit economics look credible."

        async def fake_evaluate(*_args, **_kwargs):
                return _evaluation()

        with TestClient(main.app) as client:
                response = client.post("/api/room")
                room = response.json()
                for field in ("title", "suspect_role", "what_happened", "where_seen"):
                    self.assertTrue(room[field])
                    self.assertEqual(room["state"][field], room[field])
                binding = f"room_id={room['room_id']}&founder_id={room['founder_id']}"
                with (
                    patch.object(main, "stream_shark_reply", fake_stream),
                    patch.object(main, "evaluate_turn", fake_evaluate),
                    patch.object(main, "_start_clock", new=lambda _room: None),
                ):
                    with client.websocket_connect(f"/ws/sim/{room['room_id']}?{binding}") as socket:
                        socket.send_json({
                            "type": "join",
                            "room_id": room["room_id"],
                            "founder_id": room["founder_id"],
                        })
                        self.assertEqual(socket.receive_json()["type"], "joined")
                        initial_state = socket.receive_json()
                        self.assertEqual(initial_state["type"], "state")
                        for field in ("title", "suspect_role", "what_happened", "where_seen"):
                            self.assertTrue(initial_state["state"][field])
                        socket.send_json({"type": "start"})
                        self.assertEqual(socket.receive_json()["type"], "call_started")
                        self.assertEqual(socket.receive_json()["type"], "state")
                        opening = socket.receive_json()
                        self.assertEqual(opening["type"], "assistant")
                        self.assertEqual(opening["shark"], 1)
                        self.assertTrue(opening["text"].startswith("Detective Vance, Federal Crimes."))
                        self.assertIn("where were you", opening["text"].lower())
                        self.assertLessEqual(len(opening["text"].split()), 25)
                        socket.send_json({
                            "type": "turn",
                            "text": "We have 38 paying sites and $91,200 MRR.",
                            "room_id": room["room_id"],
                            "founder_id": room["founder_id"],
                        })
                        messages = []
                        while not any(message["type"] == "assistant" for message in messages):
                            messages.append(socket.receive_json())

                self.assertTrue(any(message["type"] == "token" for message in messages))
                assistant = next(message for message in messages if message["type"] == "assistant")
                self.assertEqual(assistant["text"], "The unit economics look credible.")
                main.rooms.pop(room["pin"], None)
                main.rooms_by_id.pop(room["room_id"], None)

    def test_browser_call_starts_server_clock_only_after_start_button_event(self):
        with TestClient(main.app) as client:
                response = client.post("/api/room")
                room = response.json()
                binding = f"room_id={room['room_id']}&founder_id={room['founder_id']}"
                start_clock = unittest.mock.Mock()
                finish_called = threading.Event()
                finish_calls = []

                async def finish(room_arg, reason):
                    finish_calls.append((room_arg, reason))
                    finish_called.set()

                with (
                    patch.object(main, "_start_clock", start_clock),
                    patch.object(main, "_finish_room", finish),
                    client.websocket_connect(f"/ws/sim/{room['room_id']}?{binding}") as socket,
                ):
                    socket.send_json({
                        "type": "join",
                        "room_id": room["room_id"],
                        "founder_id": room["founder_id"],
                    })
                    self.assertEqual(socket.receive_json()["type"], "joined")
                    self.assertEqual(socket.receive_json()["type"], "state")
                    start_clock.assert_not_called()

                    socket.send_json({"type": "start"})
                    self.assertEqual(socket.receive_json()["type"], "call_started")
                    self.assertEqual(socket.receive_json()["type"], "state")
                    start_clock.assert_called_once_with(main.rooms[room["pin"]])

                    socket.send_json({"type": "end_call"})
                    self.assertTrue(finish_called.wait(timeout=2))
                    self.assertEqual(
                        finish_calls,
                        [(main.rooms[room["pin"]], "founder_end")],
                    )

                main.rooms.pop(room["pin"], None)
                main.rooms_by_id.pop(room["room_id"], None)

    async def test_new_rooms_default_to_90_seconds_and_allow_test_overrides(self):
        default_room = await main._create_room()
        test_room = await main._create_room(clock_seconds=17)
        try:
            self.assertEqual(default_room.state["clock_seconds"], 90)
            self.assertEqual(test_room.state["clock_seconds"], 17)
            self.assertIn(default_room.state["scenario"], main.CRIME_SCENARIOS)
            self.assertIn(test_room.state["scenario"], main.CRIME_SCENARIOS)
            for room in (default_room, test_room):
                briefing = room.state["briefing"]
                self.assertTrue(
                    {"title", "suspect_role", "what_happened", "where_seen"}
                    <= briefing.keys()
                )
                self.assertEqual(
                    briefing["title"],
                    room.state["scenario"].split(":", 1)[0],
                )
                self.assertEqual(len(briefing["what_happened"].split(".")), 2)
        finally:
            main.rooms.pop(default_room.pin, None)
            main.rooms.pop(test_room.pin, None)
            main.rooms_by_id.pop(default_room.room_id, None)
            main.rooms_by_id.pop(test_room.room_id, None)

    async def test_each_new_room_gets_a_random_case_scenario(self):
        for briefing in main.CRIME_BRIEFINGS:
            greeting = main._opening_greeting({"briefing": briefing})
            self.assertTrue(greeting.startswith("Detective Vance, Federal Crimes."))
            self.assertLessEqual(len(greeting.split()), 25)
            self.assertTrue(briefing["what_happened"].endswith("."))
            self.assertTrue(briefing["where_seen"].endswith("."))

        first_scenario, second_scenario = main.CRIME_SCENARIOS[:2]
        with patch.object(
            main.secrets,
            "choice",
            side_effect=[first_scenario, second_scenario],
        ):
            first = await main._create_room()
            second = await main._create_room()

        try:
            self.assertEqual(first.state["scenario"], first_scenario)
            self.assertEqual(second.state["scenario"], second_scenario)
        finally:
            for room in (first, second):
                main.rooms.pop(room.pin, None)
                main.rooms_by_id.pop(room.room_id, None)


class ServerTerminationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_tokens_reach_simulator_before_evaluation_finishes(self):
        room = main.Room("4020", main._new_state())
        room.state["call_started"] = True
        room.state["status"] = "live"
        evaluation_started = asyncio.Event()
        release_evaluation = asyncio.Event()
        release_second_token = asyncio.Event()
        first_token_sent = asyncio.Event()
        captured_tokens = []

        async def fake_stream(*_args, **_kwargs):
            yield "The station log "
            await release_second_token.wait()
            yield " confirms 11:58 PM."

        async def fake_evaluate(*_args, **_kwargs):
            evaluation_started.set()
            await release_evaluation.wait()
            return _evaluation()

        async def capture_voice(token, last):
            captured_tokens.append((token, last))
            first_token_sent.set()

        async def noop(*_args, **_kwargs):
            return None

        turn_task = None
        try:
            with (
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_broadcast_state", noop),
                patch.object(main, "_send_simulators", noop),
            ):
                turn_task = asyncio.create_task(
                    main._record_turn(
                        room,
                        "I was at the station at 11:58 PM.",
                        capture_voice,
                        None,
                    )
                )
                await asyncio.wait_for(evaluation_started.wait(), timeout=1)
                await asyncio.wait_for(first_token_sent.wait(), timeout=1)
                self.assertFalse(release_evaluation.is_set())
                self.assertEqual(captured_tokens[0], ("The station log ", False))
                release_evaluation.set()
                release_second_token.set()
                await turn_task
            self.assertTrue(any(last for _, last in captured_tokens))
        finally:
            if turn_task is not None and not turn_task.done():
                release_evaluation.set()
                release_second_token.set()
                await turn_task

    async def test_rostova_takeover_uses_per_frame_agent_identity(self):
        room = main.Room("4021", main._new_state())
        room.state["deal_meter"] = 74
        relay_messages = []
        voice_messages = []

        async def fake_stream(*_args, **_kwargs):
            yield "Let us talk about the offer."

        async def fake_evaluate(*_args, **_kwargs):
            return _evaluation(deal_meter_delta=1)

        async def capture_relays(_room, message):
            relay_messages.append(copy.deepcopy(message))

        async def noop(*_args, **_kwargs):
            return None

        async def send_voice(*_args, **_kwargs):
            return None

        async def send_voice_for_agent(token, last, agent):
            voice_messages.append((token, last, agent))

        with (
            patch.dict("os.environ", {"ROSTOVA_VOICE_ID": "custom-rostova-voice"}),
            patch.object(main, "stream_shark_reply", fake_stream),
            patch.object(main, "evaluate_turn", fake_evaluate),
            patch.object(main, "_start_clock", new=lambda _room: None),
            patch.object(main, "_broadcast_state", noop),
            patch.object(main, "_send_simulators", noop),
            patch.object(main, "_send_relays", capture_relays),
            patch.object(main, "_broadcast", noop),
        ):
            await main._record_turn(
                room,
                "We have customers.",
                send_voice,
                None,
                send_voice_for_agent=send_voice_for_agent,
            )

        self.assertEqual(relay_messages, [])
        self.assertIn((main.VANCE_TAKEOVER_FRAGMENT, True, 1), voice_messages)
        self.assertIn((main.ROSTOVA_TAKEOVER_LINE, True, 2), voice_messages)

    def test_twilio_direct_dialin_creates_room_and_pin_digit_rebinds_relay(self):
        with TestClient(main.app) as client:
            browser_room = client.post("/api/room").json()
            original_pins = set(main.rooms)
            paired = threading.Event()
            original_pair = main._pair_relay

            async def signal_pair(websocket, room):
                await original_pair(websocket, room)
                paired.set()

            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_pair_relay", signal_pair),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json(
                    {"type": "setup", "callSid": "CA123", "customParameters": {}}
                )
                self.assertTrue(paired.wait(timeout=2))
                direct_pin = (set(main.rooms) - original_pins).pop()
                direct_room = main.rooms[direct_pin]
                self.assertEqual(direct_room.state["status"], "live")
                self.assertTrue(direct_room.state["call_started"])
                self.assertEqual(
                    list(direct_room.relay_call_sids.values()), ["CA123"]
                )

                for digit in browser_room["pin"]:
                    socket.send_json({"type": "dtmf", "digit": digit})
                self.assertNotIn(direct_pin, main.rooms)
                self.assertEqual(
                    len(main.rooms[browser_room["pin"]].relays), 1
                )
                self.assertEqual(
                    list(main.rooms[browser_room["pin"]].relay_call_sids.values()),
                    ["CA123"],
                )

            main.rooms.pop(browser_room["pin"], None)
            main.rooms_by_id.pop(browser_room["room_id"], None)

    def test_midcall_dtmf_binding_pushes_the_full_direct_call_snapshot(self):
        with TestClient(main.app) as client:
            browser_room = client.post("/api/room").json()
            existing_pins = set(main.rooms)
            paired = threading.Event()
            original_pair = main._pair_relay

            async def signal_pair(websocket, room):
                await original_pair(websocket, room)
                paired.set()

            binding = (
                f"room_id={browser_room['room_id']}"
                f"&founder_id={browser_room['founder_id']}"
            )
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_pair_relay", signal_pair),
                client.websocket_connect(
                    f"/ws/dashboard/{browser_room['room_id']}?{binding}"
                ) as dashboard,
            ):
                dashboard.receive_json()
                with client.websocket_connect("/ws/twilio") as caller:
                    caller.send_json({"type": "setup", "customParameters": {}})
                    self.assertTrue(paired.wait(timeout=2))
                    direct_pin = next(pin for pin in main.rooms if pin not in existing_pins)
                    direct_room = main.rooms[direct_pin]
                    direct_room.state.update(
                        {
                            "history": [
                                {"role": "user", "text": "We reached 42 customers."},
                                {"role": "assistant", "text": "Show me the retention."},
                            ],
                            "deal_meter": 82,
                            "valuation": 1_250_000,
                            "red_flags": ["Churn remains unmeasured."],
                            "green_flags": ["Revenue doubled."],
                            "active_shark": 2,
                            "clock_seconds": 37,
                            "clock_limit_seconds": 90,
                        }
                    )
                    expected_briefing = main.CRIME_BRIEFINGS[1]
                    self.assertTrue(
                        main._set_room_scenario(
                            direct_room,
                            expected_briefing["scenario_id"],
                        )
                    )

                    for digit in browser_room["pin"]:
                        caller.send_json({"type": "dtmf", "digit": digit})

                    snapshot_event = dashboard.receive_json()

            state = snapshot_event["state"]
            self.assertEqual(snapshot_event["type"], "state")
            self.assertEqual(state["history"], direct_room.state["history"])
            self.assertEqual(state["deal_meter"], 82)
            self.assertEqual(state["valuation"], 1_250_000)
            self.assertEqual(state["red_flags"], ["Churn remains unmeasured."])
            self.assertEqual(state["green_flags"], ["Revenue doubled."])
            self.assertEqual(state["active_shark"], 2)
            self.assertEqual(state["clock_seconds"], 37)
            self.assertEqual(state["scenario_id"], expected_briefing["scenario_id"])
            for field in ("title", "suspect_role", "what_happened", "where_seen"):
                self.assertEqual(state[field], expected_briefing[field])
            self.assertEqual(state["room_id"], browser_room["room_id"])
            self.assertEqual(state["founder_id"], browser_room["founder_id"])

            main.rooms.pop(browser_room["pin"], None)
            main.rooms_by_id.pop(browser_room["room_id"], None)

    def test_twilio_interrupt_truncates_latest_assistant_history(self):
        original_pins = set(main.rooms)
        with TestClient(main.app) as client:
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json({"type": "setup", "customParameters": {}})
                socket.receive_json()
                direct_pin = next(pin for pin in main.rooms if pin not in original_pins)
                room = main.rooms[direct_pin]
                room.state["history"] = [
                    {"role": "user", "text": "Where were you?"},
                    {"role": "assistant", "text": "You were seen leaving the vault."},
                ]

                socket.send_json(
                    {
                        "type": "interrupt",
                        "utteranceUntilInterrupt": "You were seen",
                    }
                )
                time.sleep(0.05)

                self.assertEqual(
                    room.state["history"][-1]["text"],
                    "You were seen",
                )
            main.rooms.pop(direct_pin, None)
            main.rooms_by_id.pop(room.room_id, None)

    def test_twilio_collision_switches_language_on_consecutive_last_frames(self):
        async def fake_stream(*_args, **_kwargs):
            yield "The timeline is credible."

        async def fake_evaluate(*_args, **_kwargs):
            return _evaluation(deal_meter_delta=10)

        with TestClient(main.app) as client:
            browser_room = client.post("/api/room").json()
            room = main.rooms[browser_room["pin"]]
            room.state["deal_meter"] = 70
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json(
                    {
                        "type": "setup",
                        "customParameters": {"pin": browser_room["pin"]},
                    }
                )
                socket.receive_json()
                socket.send_json(
                    {"type": "prompt", "voicePrompt": "I have an alibi."}
                )
                frames = []
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    frame = socket.receive_json()
                    frames.append(frame)
                    if frame.get("token") == main.ROSTOVA_TAKEOVER_LINE:
                        break

            fragment = next(
                index
                for index, frame in enumerate(frames)
                if frame.get("token") == main.VANCE_TAKEOVER_FRAGMENT
            )
            hijack = next(
                index
                for index, frame in enumerate(frames)
                if frame.get("token") == main.ROSTOVA_TAKEOVER_LINE
            )
            self.assertEqual(hijack, fragment + 1)
            self.assertEqual(frames[fragment]["lang"], "en-US")
            self.assertTrue(frames[fragment]["last"])
            self.assertEqual(frames[hijack]["lang"], "en-GB")
            self.assertTrue(frames[hijack]["last"])
            main.rooms.pop(browser_room["pin"], None)
            main.rooms_by_id.pop(room.room_id, None)

    def test_twilio_silence_countdown_waits_for_speaker_events_off(self):
        silence_started = threading.Event()

        async def fake_stream(*_args, **_kwargs):
            yield "Please explain."

        async def fake_evaluate(*_args, **_kwargs):
            return _evaluation()

        async def observe_silence(*_args, **_kwargs):
            silence_started.set()
            await asyncio.Event().wait()

        with TestClient(main.app) as client:
            browser_room = client.post("/api/room").json()
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                patch.object(main, "_silence_jabs", observe_silence),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json(
                    {
                        "type": "setup",
                        "customParameters": {"pin": browser_room["pin"]},
                    }
                )
                socket.receive_json()
                socket.send_json(
                    {"type": "prompt", "voicePrompt": "I was at home."}
                )
                while not socket.receive_json().get("last"):
                    pass
                time.sleep(0.1)
                self.assertFalse(silence_started.is_set())

                socket.send_json(
                    {"type": "speaker-events", "agentSpeaking": False}
                )
                self.assertTrue(silence_started.wait(timeout=2))

            main.rooms.pop(browser_room["pin"], None)
            main.rooms_by_id.pop(browser_room["room_id"], None)

    def test_twilio_pin_digits_are_read_during_a_turn_and_transfer_its_state(self):
        turn_started = threading.Event()
        state_transferred = threading.Event()

        async def fake_stream(*_args, **_kwargs):
            turn_started.set()
            await asyncio.sleep(0.2)
            yield "The unit economics look credible."

        async def fake_evaluate(*_args, **_kwargs):
            await asyncio.sleep(0.2)
            return _evaluation()

        async def observe_state(room):
            if room.state["history"] and room.state["history"][-1].get("role") == "assistant":
                state_transferred.set()

        with TestClient(main.app) as client:
            browser_room = client.post("/api/room").json()
            with (
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                patch.object(main, "_broadcast_state", observe_state),
                patch.object(main, "_send_simulators", new_callable=AsyncMock),
                patch.object(main, "_broadcast", new_callable=AsyncMock),
                client.websocket_connect("/ws/twilio") as socket,
            ):
                socket.send_json({"type": "setup", "customParameters": {}})
                socket.send_json({"type": "prompt", "voicePrompt": "Our revenue is growing."})
                self.assertTrue(turn_started.wait(timeout=2))
                for digit in browser_room["pin"]:
                    socket.send_json({"type": "dtmf", "digit": digit})

                self.assertTrue(state_transferred.wait(timeout=2))
                state = main.rooms[browser_room["pin"]].state
                self.assertEqual(state["history"][0]["text"], "Our revenue is growing.")
                self.assertEqual(
                    state["history"][-1]["text"],
                    "The unit economics look credible.",
                )

            main.rooms.pop(browser_room["pin"], None)
            main.rooms_by_id.pop(browser_room["room_id"], None)

    def test_health_endpoint_runs_supabase_heartbeat_at_most_daily(self):
        class Query:
            calls = 0

            def select(self, columns):
                self.assert_columns = columns
                return self

            def limit(self, count):
                self.assert_limit = count
                return self

            def execute(self):
                self.calls += 1

        query = Query()
        client = type(
            "Supabase",
            (),
            {"table": lambda _self, name: query if name == "pitches" else None},
        )()
        original_heartbeat = main.last_supabase_heartbeat
        original_status = main.supabase_heartbeat_status
        main.last_supabase_heartbeat = None
        try:
            with TestClient(main.app) as test_client, patch.object(
                main, "_supabase_client", return_value=client
            ):
                self.assertEqual(
                    test_client.get("/health").json(),
                    {"status": "ok", "supabase": "ok"},
                )
                self.assertEqual(
                    test_client.get("/health").json(),
                    {"status": "ok", "supabase": "ok"},
                )
                self.assertEqual(query.calls, 1)
                self.assertEqual(query.assert_columns, "id")
                self.assertEqual(query.assert_limit, 1)
        finally:
            main.last_supabase_heartbeat = original_heartbeat
            main.supabase_heartbeat_status = original_status

    async def test_room_termination_sends_end_and_schedules_twilio_fallback(self):
        room = main.Room("4022", main._new_state())
        room.relay_call_sids[object()] = "CA-fallback"
        relay_messages = []
        scheduled = asyncio.Event()
        scheduled_sids = []

        async def capture_relays(_room, message):
            relay_messages.append(copy.deepcopy(message))

        async def force_hangup(call_sid):
            scheduled_sids.append(call_sid)
            scheduled.set()

        async def noop(*_args, **_kwargs):
            return None

        with (
            patch.object(main, "_send_relays", capture_relays),
            patch.object(main, "_send_simulators", noop),
            patch.object(main, "_broadcast_state", noop),
            patch.object(main, "_broadcast", noop),
            patch.object(main, "_store_pitch", new_callable=AsyncMock),
            patch.object(main, "_force_hangup_after_delay", force_hangup),
            patch("main.asyncio.sleep", new_callable=AsyncMock),
        ):
            await main._finish_room(room, "timeout")
            await asyncio.wait_for(scheduled.wait(), timeout=1)

        self.assertIn({"type": "end"}, relay_messages)
        self.assertEqual(scheduled_sids, ["CA-fallback"])

    async def test_clock_loop_terminates_when_remaining_time_reaches_zero(self):
        room = main.Room("5084", main._new_state(clock_seconds=1))
        finish = AsyncMock()

        async def noop(*_args, **_kwargs):
            return None

        with (
            patch("main.asyncio.sleep", new_callable=AsyncMock),
            patch.object(main, "_broadcast_state", noop),
            patch.object(main, "_finish_room", finish),
        ):
            await main._clock_loop(room)

        self.assertEqual(room.state["clock_seconds"], 0)
        finish.assert_awaited_once_with(room, "timeout")

    async def test_server_end_cancels_active_reply_and_evaluator(self):
        room = main.Room("5083", main._new_state())
        cancelled = {"reply": False, "evaluation": False}
        never = asyncio.Event()
        reply_started = asyncio.Event()
        evaluation_started = asyncio.Event()

        async def fake_stream(*_args, **_kwargs):
            try:
                reply_started.set()
                await never.wait()
                yield "This should never be spoken."
            finally:
                cancelled["reply"] = True

        async def fake_evaluate(*_args, **_kwargs):
            try:
                evaluation_started.set()
                await never.wait()
                return _evaluation()
            finally:
                cancelled["evaluation"] = True

        async def noop(*_args, **_kwargs):
            return None

        with (
            patch.object(main, "stream_shark_reply", fake_stream),
            patch.object(main, "evaluate_turn", fake_evaluate),
            patch.object(main, "_start_clock", new=lambda _room: None),
            patch.object(main, "_broadcast_state", noop),
        ):
            turn = asyncio.create_task(main._record_turn(room, "Pitch.", noop, None))
            await asyncio.gather(reply_started.wait(), evaluation_started.wait())
            room.state["ended"] = True
            room.end_event.set()
            await turn

        self.assertEqual(cancelled, {"reply": True, "evaluation": True})

    async def test_exact_interrupted_shark_line_is_forwarded_to_generation(self):
        room = main.Room("5082", main._new_state())
        interrupted = "The offer is one million dollars. Will you sign?"
        captured = {}
        spoken = []

        async def fake_stream(*_args, **kwargs):
            captured.update(kwargs)
            yield "The offer is still on the table."

        async def fake_evaluate(*_args, **_kwargs):
            return _evaluation()

        async def send_voice(token, last):
            spoken.append((token, last))

        async def noop(*_args, **_kwargs):
            return None

        with (
            patch.object(main, "stream_shark_reply", fake_stream),
            patch.object(main, "evaluate_turn", fake_evaluate),
            patch.object(main, "_start_clock", new=lambda _room: None),
            patch.object(main, "_broadcast_state", noop),
            patch.object(main, "_send_simulators", noop),
            patch.object(main, "_send_relays", noop),
            patch.object(main, "_broadcast", noop),
        ):
            await main._record_turn(room, "I need a better offer.", send_voice, interrupted)

        self.assertEqual(captured["interrupted_utterance"], interrupted)
        self.assertEqual("".join(token for token, _ in spoken), "The offer is still on the table.")
        self.assertTrue(spoken[-1][1])
        self.assertEqual(sum(last for _, last in spoken), 1)

    async def test_end_call_and_verdict_are_idempotent_for_each_terminal_reason(self):
        cases = {
            "timeout": {"clock_seconds": 0},
            "meter_zero": {"deal_meter": 0},
            "deal_closed": {
                "deal_meter": 85,
                "active_shark": 2,
                "deal_closed": True,
            },
        }
        for reason, updates in cases.items():
            with self.subTest(reason=reason):
                room = main.Room("7341", main._new_state())
                room.state.update(updates)
                events = []

                async def capture_simulators(_room, message):
                    events.append(copy.deepcopy(message))

                async def noop(*_args, **_kwargs):
                    return None

                with (
                    patch.object(main, "_send_simulators", capture_simulators),
                    patch.object(main, "_broadcast_state", noop),
                    patch.object(main, "_broadcast", noop),
                    patch.object(main, "_send_relays", noop),
                    patch.object(main, "_store_pitch", new_callable=AsyncMock) as store,
                    patch("main.asyncio.sleep", new_callable=AsyncMock),
                ):
                    await main._finish_room(room, reason)
                    await main._finish_room(room, reason)

                ended_events = [event for event in events if event["type"] == "call_ended"]
                self.assertEqual(len(ended_events), 1)
                self.assertEqual(ended_events[0]["reason"], reason)
                self.assertEqual(ended_events[0]["room_id"], room.room_id)
                self.assertEqual(ended_events[0]["founder_id"], room.founder_id)
                store.assert_awaited_once()
                self.assertTrue(room.state["ended"])
                self.assertTrue(room.end_event.is_set())
                self.assertEqual(room.state["end_reason"], reason)
                self.assertEqual(room.state["verdict_card"]["room_id"], room.room_id)
                self.assertEqual(room.state["verdict_card"]["founder_id"], room.founder_id)
                if reason == "deal_closed":
                    self.assertEqual(room.state["verdict_card"]["type"], "term_sheet")
                    self.assertEqual(
                        room.state["history"][-1]["text"],
                        main.ROSTOVA_DEAL_CLOSING_LINE,
                    )
                    closing = next(
                        event
                        for event in events
                        if event["type"] == "token" and event.get("closing")
                    )
                    self.assertEqual(closing["token"], main.ROSTOVA_DEAL_CLOSING_LINE)
                    self.assertEqual(closing["shark"], 2)
                if reason == "meter_zero":
                    self.assertEqual(room.state["verdict_card"]["type"], "rejection")

    async def test_turn_scoring_triggers_timeout_meter_zero_and_deal_close(self):
        cases = {
            "timeout": {
                "state": {"clock_seconds": 1},
                "evaluation": {"clock_delta_seconds": -1},
                "reason": "timeout",
            },
            "meter_zero": {
                "state": {"deal_meter": 10},
                "evaluation": {"deal_meter_delta": -25},
                "reason": "meter_zero",
            },
            "deal_closed": {
                "state": {
                    "active_shark": 2,
                    "elena_offer_made": True,
                    "deal_meter": 80,
                },
                "evaluation": {"deal_closed": True},
                "reason": "deal_closed",
            },
        }
        for name, case in cases.items():
            with self.subTest(reason=name):
                room = main.Room("6912", main._new_state())
                room.state.update(case["state"])
                finish = AsyncMock()

                async def fake_stream(*_args, **_kwargs):
                    yield "Normal response should not be sent."

                async def fake_evaluate(*_args, **_kwargs):
                    return _evaluation(**case["evaluation"])

                async def noop(*_args, **_kwargs):
                    return None

                with (
                    patch.object(main, "stream_shark_reply", fake_stream),
                    patch.object(main, "evaluate_turn", fake_evaluate),
                    patch.object(main, "_start_clock", new=lambda _room: None),
                    patch.object(main, "_broadcast_state", noop),
                    patch.object(main, "_send_simulators", noop),
                    patch.object(main, "_send_relays", noop),
                    patch.object(main, "_broadcast", noop),
                    patch.object(main, "_finish_room", finish),
                ):
                    await main._record_turn(room, "Close this pitch.", noop, None)

                finish.assert_awaited_once_with(room, case["reason"])


class LeaderboardTests(unittest.TestCase):
    def test_api_returns_cleared_cases_from_memory_without_supabase(self):
        pitch = {
            "id": "cleared-case-1",
            "pin": "1234",
            "startup_summary": "The witness and access log confirm the timeline.",
            "valuation": 1_000_000,
            "deal_meter": 100,
            "verdict": "FUNDED",
            "red_flags": [],
            "green_flags": ["Access log matched the witness"],
            "active_shark": 2,
            "created_at": "2026-12-16T00:00:00+00:00",
        }
        with (
            patch.object(main, "_supabase_client", return_value=None),
            patch.object(main, "memory_pitches", {pitch["id"]: pitch}),
            TestClient(main.app) as client,
        ):
            response = client.get("/api/leaderboard")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["pitches"], [pitch])


class LeaderboardTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_supabase_leaderboard_falls_back_without_hanging(self):
        started = threading.Event()
        release = threading.Event()
        pitch = {
            "id": "memory-case",
            "verdict": "FUNDED",
            "valuation": 1,
        }

        class SlowQuery:
            def select(self, *_args, **_kwargs):
                return self

            def eq(self, *_args, **_kwargs):
                return self

            def order(self, *_args, **_kwargs):
                return self

            def limit(self, *_args, **_kwargs):
                return self

            def execute(self):
                started.set()
                release.wait(timeout=2)
                return SimpleNamespace(data=[])

        class SlowClient:
            def table(self, *_args, **_kwargs):
                return SlowQuery()

        try:
            with (
                patch.object(main, "_supabase_client", return_value=SlowClient()),
                patch.object(main, "memory_pitches", {pitch["id"]: pitch}),
                patch.object(main, "LEADERBOARD_TIMEOUT_SECONDS", 0.5),
                patch.object(main.logger, "exception"),
            ):
                started_at = time.monotonic()
                pitches = await main._load_leaderboard()
                elapsed = time.monotonic() - started_at
            self.assertTrue(started.wait(timeout=0.5))
            self.assertLess(elapsed, 1)
            self.assertEqual(pitches, [pitch])
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
