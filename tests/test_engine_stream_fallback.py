import asyncio
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import brain.engine as engine


def _cerebras_client(responses):
    models = []

    async def create(**kwargs):
        models.append(kwargs["model"])
        response = responses[len(models) - 1]

        async def chunks():
            if isinstance(response, Exception):
                raise response
            for content in response:
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(delta=SimpleNamespace(content=content))
                    ]
                )

        return chunks()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return client, models


def _gemini_client(contents=None, error=None):
    async def generate_content_stream(**kwargs):
        async def chunks():
            if error:
                raise error
            for content in contents or []:
                yield SimpleNamespace(text=content)

        return chunks()

    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content_stream=generate_content_stream)
        )
    )
    return client


async def _reply():
    return "".join(
        [
            token
            async for token in engine.stream_shark_reply([], "Tell me about revenue.")
        ]
    )


class StreamSharkReplyTests(unittest.IsolatedAsyncioTestCase):
    def test_cerebras_client_disables_retries_and_uses_short_timeout(self):
        engine._shark_client.cache_clear()
        try:
            with (
                patch.dict(os.environ, {"CEREBRAS_API_KEY": "test-key"}),
                patch.object(engine, "AsyncOpenAI") as async_openai,
            ):
                engine._shark_client()

            async_openai.assert_called_once_with(
                base_url="https://api.cerebras.ai/v1",
                api_key="test-key",
                max_retries=0,
                timeout=2.5,
            )
        finally:
            engine._shark_client.cache_clear()

    async def test_empty_cerebras_models_fall_back_to_gemini(self):
        cerebras, models = _cerebras_client([[], []])
        gemini = _gemini_client(["Gemini speaks.", "Next question?"])
        output = StringIO()

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            redirect_stdout(output),
        ):
            reply = await _reply()

        self.assertEqual(reply, "Gemini speaks. Next question?")
        self.assertEqual(models, [engine.SHARK_MODEL, engine.SHARK_FALLBACK_MODEL])
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertRegex(
            lines[0],
            r"^\[LATENCY\] provider=gemini ttft_ms=\d+\.\d total_ms=\d+\.\d fallback_reason=error$",
        )

    async def test_all_provider_failures_emit_guaranteed_line(self):
        cerebras, _ = _cerebras_client(
            [RuntimeError("primary unavailable"), RuntimeError("fallback unavailable")]
        )
        gemini = _gemini_client(error=RuntimeError("Gemini unavailable"))
        output = StringIO()

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            self.assertLogs("brain.engine", level="WARNING") as logs,
            redirect_stdout(output),
        ):
            reply = await _reply()

        self.assertEqual(
            reply,
            "You're cutting out—state the exact time you arrived at the scene.",
        )
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertRegex(
            output.getvalue().strip(),
            r"^\[LATENCY\] provider=local ttft_ms=0\.0 total_ms=\d+\.\d fallback_reason=error$",
        )
        self.assertTrue(any("static-fallback" in record for record in logs.output))

    async def test_cerebras_fallback_model_can_serve_the_reply(self):
        cerebras, models = _cerebras_client([[], ["Cerebras fallback."]])
        gemini = _gemini_client(error=AssertionError("Gemini should not be called"))
        output = StringIO()

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            redirect_stdout(output),
        ):
            reply = await _reply()

        self.assertEqual(reply, "Cerebras fallback.")
        self.assertEqual(models, [engine.SHARK_MODEL, engine.SHARK_FALLBACK_MODEL])
        self.assertRegex(
            output.getvalue().strip(),
            r"^\[LATENCY\] provider=cerebras ttft_ms=\d+\.\d total_ms=\d+\.\d fallback_reason=error$",
        )

    async def test_safe_reply_chunks_stream_before_the_provider_finishes(self):
        provider_waiting = asyncio.Event()
        finish_provider = asyncio.Event()
        first_reply_chunk = asyncio.Event()
        output = []

        async def create(**_kwargs):
            async def chunks():
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=(
                                    "A station witness confirmed the suspect arrived "
                                    "at 11:58 PM, matching the entry log and timestamp."
                                )
                            )
                        )
                    ]
                )
                provider_waiting.set()
                await finish_provider.wait()
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=" The record is consistent.")
                        )
                    ]
                )

            return chunks()

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        async def collect():
            async for token in engine.stream_shark_reply([], "Here is my complete alibi."):
                output.append(token)
                first_reply_chunk.set()

        with patch.object(engine, "_shark_client", return_value=client):
            task = asyncio.create_task(collect())
            try:
                await asyncio.wait_for(provider_waiting.wait(), timeout=1)
                await asyncio.wait_for(first_reply_chunk.wait(), timeout=1)
                self.assertFalse(finish_provider.is_set())
            finally:
                finish_provider.set()
                await task

        self.assertTrue("".join(output).startswith("A station witness confirmed"))

    async def test_case_scenario_and_returning_suspect_are_injected_into_voice_prompt(self):
        requests = []

        async def create(**kwargs):
            requests.append(kwargs)

            async def chunks():
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Where were you at nine?")
                        )
                    ]
                )

            return chunks()

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        history = [
            {"role": "user", "text": "I was home all night."},
            {"role": "assistant", "text": "Who can verify that?"},
            {"role": "user", "text": "My neighbor saw me."},
        ]
        with patch.object(engine, "_shark_client", return_value=client):
            reply = "".join(
                [
                    token
                    async for token in engine.stream_shark_reply(
                        history,
                        "My neighbor saw me.",
                        caller_memory="RETURNING SUSPECT: prior timeline conflict.",
                        scenario="Meridian Bank Vault Heist: the reserve cage was emptied.",
                        valuation=500_000,
                        deal_meter=40,
                        clock_seconds=60,
                        briefing={
                            "title": "Meridian Bank Vault Heist",
                            "suspect_role": "Night-Shift Security Contractor",
                            "what_happened": "The reserve vault was emptied at 12:04 AM.",
                            "where_seen": "Your keycard opened the vault corridor at 11:58 PM.",
                        },
                    )
                ]
            )

        self.assertEqual(reply, "Where were you at nine?")
        messages = requests[0]["messages"]
        self.assertIn("Detective Vance", messages[0]["content"])
        self.assertIn("Meridian Bank Vault Heist", messages[0]["content"])
        self.assertIn("Night-Shift Security Contractor", messages[0]["content"])
        self.assertIn("Your keycard opened the vault corridor", messages[0]["content"])
        self.assertIn("RETURNING SUSPECT", messages[0]["content"])
        self.assertNotIn("Bounty", messages[0]["content"])
        self.assertNotIn("$", messages[0]["content"])
        self.assertEqual(sum(message["content"] == "My neighbor saw me." for message in messages), 1)

    async def test_rostova_gets_a_deterministic_immunity_offer_directive_at_85(self):
        requests = []

        async def create(**kwargs):
            requests.append(kwargs)

            async def chunks():
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Your alibi holds up. Do you accept?")
                        )
                    ]
                )

            return chunks()

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        with patch.object(engine, "_shark_client", return_value=client):
            reply = "".join(
                [
                    token
                    async for token in engine.stream_shark_reply(
                        [],
                        "The witness confirms my timeline.",
                        active_shark=2,
                        deal_meter=85,
                        clock_seconds=30,
                    )
                ]
            )

        self.assertIn("Do you accept?", reply)
        prompt = requests[0]["messages"][0]["content"]
        self.assertIn("85% clearance or higher", prompt)
        self.assertIn("IMMUNITY OFFER REQUIRED NOW", prompt)
        self.assertIn("Federal Immunity on the table", prompt)

    async def test_one_or_two_word_fragment_gets_a_deterministic_clarification(self):
        with patch.object(
            engine,
            "_shark_client",
            side_effect=AssertionError("short fragments must not call the model"),
        ):
            reply = "".join(
                [
                    token
                    async for token in engine.stream_shark_reply(
                        [],
                        "yeah the",
                    )
                ]
            )

        self.assertEqual(reply, "You're breaking up—speak clearly.")

    async def test_evaluator_receives_the_full_case_history_and_scenario(self):
        requests = []
        parsed = {
            "deal_meter_delta": 2,
            "valuation_delta": 0,
            "clock_delta_seconds": 0,
            "red_flag": None,
            "green_flag": "Witness confirmed timeline",
            "should_hang_up": False,
            "deal_closed": False,
            "startup_summary": "The suspect places himself near the Meridian vault.",
            "verdict_note": "A witness corroborated the suspect's arrival time.",
        }

        async def generate_content(**kwargs):
            requests.append(kwargs)
            return SimpleNamespace(parsed=parsed, text=None)

        client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content)
            )
        )
        history = [
            {"role": "user", "text": f"Case detail {index}."}
            for index in range(12)
        ]
        with patch.object(engine, "_evaluator_client", return_value=client):
            result = await engine.evaluate_turn(
                history,
                "Case detail 11.",
                scenario="Meridian Bank Vault Heist: the reserve cage was emptied.",
                briefing={
                    "title": "Meridian Bank Vault Heist",
                    "suspect_role": "Night-Shift Security Contractor",
                    "what_happened": "The reserve vault was emptied at 12:04 AM.",
                    "where_seen": "Your keycard opened the vault corridor at 11:58 PM.",
                },
            )

        self.assertEqual(result.green_flag, "Witness confirmed timeline")
        prompt = requests[0]["contents"]
        self.assertIn("Case detail 0.", prompt)
        self.assertIn("Active federal case scenario: Meridian Bank Vault Heist", prompt)
        self.assertIn("Night-Shift Security Contractor", prompt)
        self.assertIn("Your keycard opened the vault corridor", prompt)
        self.assertEqual(prompt.count("Case detail 11."), 1)
        self.assertIn("Forensic Contradiction", requests[0]["config"].system_instruction)
        self.assertIn("award +15", requests[0]["config"].system_instruction)
        self.assertIn("award +20 to +25", requests[0]["config"].system_instruction)
        self.assertIn("75-point Rostova takeover threshold", requests[0]["config"].system_instruction)


if __name__ == "__main__":
    unittest.main()
