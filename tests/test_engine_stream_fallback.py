import unittest
import os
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

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            self.assertLogs("brain.engine", level="INFO") as logs,
        ):
            reply = await _reply()

        self.assertEqual(reply, "Gemini speaks. Next question?")
        self.assertEqual(models, [engine.SHARK_MODEL, engine.SHARK_FALLBACK_MODEL])
        self.assertTrue(
            any(
                "provider=gemini" in record and "ttft_ms=" in record
                for record in logs.output
            )
        )

    async def test_all_provider_failures_emit_guaranteed_line(self):
        cerebras, _ = _cerebras_client(
            [RuntimeError("primary unavailable"), RuntimeError("fallback unavailable")]
        )
        gemini = _gemini_client(error=RuntimeError("Gemini unavailable"))

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            self.assertLogs("brain.engine", level="WARNING") as logs,
        ):
            reply = await _reply()

        self.assertEqual(
            reply,
            "Hold on, you're cutting out—give me your actual monthly revenue numbers.",
        )
        self.assertTrue(
            any(
                "provider=static-fallback" in record and "ttft_ms=" in record
                for record in logs.output
            )
        )

    async def test_cerebras_fallback_model_can_serve_the_reply(self):
        cerebras, models = _cerebras_client([[], ["Cerebras fallback."]])
        gemini = _gemini_client(error=AssertionError("Gemini should not be called"))

        with (
            patch.object(engine, "_shark_client", return_value=cerebras),
            patch.object(engine, "_evaluator_client", return_value=gemini),
            self.assertLogs("brain.engine", level="INFO") as logs,
        ):
            reply = await _reply()

        self.assertEqual(reply, "Cerebras fallback.")
        self.assertEqual(models, [engine.SHARK_MODEL, engine.SHARK_FALLBACK_MODEL])
        self.assertTrue(
            any(
                "provider=cerebras" in record and "ttft_ms=" in record
                for record in logs.output
            )
        )


if __name__ == "__main__":
    unittest.main()
