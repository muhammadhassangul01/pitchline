import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import main
from brain.engine import (
    EvalResult,
    align_offer_valuation,
    format_spoken_currency,
    guard_voice_reply,
    normalize_spoken_currency,
    spoken_reply_chunks,
)


def _evaluation(**overrides):
    values = {
        "deal_meter_delta": 0,
        "valuation_delta": 300_000,
        "clock_delta_seconds": 0,
        "red_flag": None,
        "green_flag": None,
        "should_hang_up": False,
        "deal_closed": False,
        "startup_summary": (
            "GlacierGrid reduces refrigeration energy costs for cold-storage "
            "operators and has 38 paying sites."
        ),
        "verdict_note": "Founder supported the pitch with measurable traction.",
    }
    values.update(overrides)
    return EvalResult(**values)


class VoiceGuardTests(unittest.TestCase):
    def test_long_multi_question_reply_is_capped(self):
        reply = (
            "Victor, step aside, I am taking over this call. I can offer one million "
            "dollars at one million valuation. Check the screen now. Will you sign "
            "today? Do you accept these terms?"
        )

        guarded = guard_voice_reply(reply)

        self.assertLessEqual(len(guarded.split()), 28)
        self.assertLessEqual(guarded.count("?"), 1)

    def test_overlong_reply_ends_at_a_clean_sentence_when_possible(self):
        reply = " ".join(["Metrics"] * 24) + ". " + " ".join(["customers"] * 8) + "?"

        guarded = guard_voice_reply(reply)

        self.assertLessEqual(len(guarded.split()), 28)
        self.assertTrue(guarded.endswith((".", "?", "!")))

    def test_question_cap_preserves_the_first_question(self):
        reply = "Your margins are unclear. What are they? How fast are you growing?"

        guarded = guard_voice_reply(reply)

        self.assertEqual(guarded, "Your margins are unclear. What are they?")

    def test_offer_amount_is_aligned_to_committed_valuation(self):
        for reply in (
            "I can offer one million dollars at the one million valuation. Will you sign?",
            "I can do a million bucks. Will you sign?",
            "The valuation is $1.5m. Will you sign?",
        ):
            with self.subTest(reply=reply):
                aligned = align_offer_valuation(reply, 1_300_000)
                self.assertIn("$1.3 million", aligned)
                self.assertNotIn("one million", aligned.lower())
                self.assertLessEqual(len(aligned.split()), 28)
                self.assertLessEqual(aligned.count("?"), 1)

    def test_currency_is_spoken_cleanly_and_stays_with_its_unit_when_chunked(self):
        self.assertEqual(format_spoken_currency(1_250_000), "$1.25 million")
        self.assertEqual(format_spoken_currency(450_000), "$450K")
        self.assertEqual(
            normalize_spoken_currency("Revenue reached $1,250,000."),
            "Revenue reached $1.25 million.",
        )

        chunks = spoken_reply_chunks(
            "Victor says the offer is $1.25 million today."
        )
        self.assertEqual(chunks, ["Victor says the offer is ", "$1.25 million today."])
        self.assertFalse(any(chunk.endswith("$1.25") for chunk in chunks))


class FinalCardSummaryTests(unittest.TestCase):
    def test_business_summary_precedes_funded_outcome(self):
        state = main._new_state()
        state.update(
            deal_meter=100,
            deal_closed=True,
            startup_summary=(
                "GlacierGrid reduces refrigeration energy costs for cold-storage "
                "operators and has 38 paying sites at $91,200 MRR, and successfully "
                "closed a deal with Elena."
            ),
        )

        card = main._build_verdict(main.Room("1234", state), "pitch-funded")

        self.assertTrue(card["summary"].startswith("GlacierGrid reduces refrigeration"))
        self.assertTrue(card["summary"].endswith("The founder accepted Elena's offer."))
        self.assertEqual(card["summary"].count("accepted"), 1)

    def test_evaluator_outcome_clause_is_removed_from_business_summary(self):
        summary = main._clean_startup_summary(
            "GlacierGrid reduces refrigeration energy costs for operators, and the "
            "founder officially accepted Elena's offer."
        )

        self.assertEqual(
            summary,
            "GlacierGrid reduces refrigeration energy costs for operators.",
        )

    def test_business_summary_precedes_rejection_outcome(self):
        state = main._new_state()
        state.update(
            deal_meter=0,
            startup_summary="GlacierGrid reduces refrigeration energy costs for warehouses.",
        )

        card = main._build_verdict(main.Room("2345", state), "pitch-rejected")

        self.assertTrue(card["summary"].startswith("GlacierGrid reduces"))
        self.assertTrue(card["summary"].endswith("Investors declined to fund the pitch."))


class ParallelValuationConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_funded_and_rejected_closures_suppress_normal_reply(self):
        for funded in (True, False):
            room = main.Room(f"8{int(funded)}00", main._new_state())
            room.state["deal_meter"] = 80 if funded else 10
            room.state["active_shark"] = 2 if funded else 1
            room.state["elena_offer_made"] = funded
            spoken = []

            async def fake_stream(*args, **kwargs):
                yield "This generated reply must not precede the closing line."

            async def fake_evaluate(*args, **kwargs):
                return _evaluation(
                    deal_meter_delta=0 if funded else -25,
                    valuation_delta=0,
                    deal_closed=funded,
                )

            async def send_voice(token, last):
                spoken.append((token, last))

            async def no_op(*args, **kwargs):
                return None

            with (
                patch.object(main, "stream_shark_reply", fake_stream),
                patch.object(main, "evaluate_turn", fake_evaluate),
                patch.object(main, "_start_clock", new=lambda _room: None),
                patch.object(main, "_broadcast_state", no_op),
                patch.object(main, "_send_simulators", no_op),
                patch.object(main, "_send_relays", no_op),
                patch.object(main, "_broadcast", no_op),
                patch.object(main, "_finish_room", new_callable=AsyncMock) as finish,
            ):
                await main._record_turn(room, "Close this pitch.", send_voice, None)

            finish.assert_awaited_once()
            self.assertEqual(spoken, [])
            self.assertEqual(room.state["deal_closed"], funded)

    async def test_offer_is_corrected_after_evaluation_commits_valuation(self):
        room = main.Room("3456", main._new_state())
        room.state.update(
            active_shark=2,
            elena_offer_made=True,
            deal_meter=80,
            valuation=1_000_000,
            clock_seconds=90,
        )
        evaluator_finished = asyncio.Event()
        spoken = []

        async def fake_stream(*args, **kwargs):
            self.assertEqual(kwargs["valuation"], 1_000_000)
            yield "I can offer one million dollars at the one million valuation. "
            yield "Will you sign?"

        async def fake_evaluate(*args, **kwargs):
            await asyncio.sleep(0)
            result = _evaluation()
            evaluator_finished.set()
            return result

        async def send_voice(token, last):
            self.assertTrue(evaluator_finished.is_set())
            self.assertEqual(room.state["valuation"], 1_300_000)
            spoken.append((token, last))

        async def no_op(*args, **kwargs):
            return None

        with (
            patch.object(main, "stream_shark_reply", fake_stream),
            patch.object(main, "evaluate_turn", fake_evaluate),
            patch.object(main, "_broadcast_state", no_op),
            patch.object(main, "_send_simulators", no_op),
            patch.object(main, "_send_relays", no_op),
            patch.object(main, "_broadcast", no_op),
        ):
            await main._record_turn(
                room,
                "What is your offer?",
                send_voice,
                interrupted_utterance="What is your offer?",
            )

        spoken_reply = " ".join("".join(token for token, _ in spoken).split())
        self.assertIn("$1.3 million", spoken_reply)
        self.assertNotIn("one million", spoken_reply.lower())
        self.assertEqual(sum(last for _, last in spoken), 1)
        self.assertEqual(room.state["valuation"], 1_300_000)
        self.assertEqual(room.state["startup_summary"], _evaluation().startup_summary)

        if room.clock_task is not None:
            room.clock_task.cancel()
            await asyncio.gather(room.clock_task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
