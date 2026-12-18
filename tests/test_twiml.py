import os
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

import main


class TwiMLTests(unittest.TestCase):
    def test_twiml_includes_relay_interrupt_settings_and_native_greeting(self):
        with (
            TestClient(main.app) as client,
            patch.dict(
                os.environ,
                {
                    "TWILIO_AUTH_TOKEN": "",
                    "TWILIO_INTERRUPT_SENSITIVITY": "high",
                    "EARPIECE_WELCOME_GREETING": "NINETY TO AIR control room. Enter your four-digit Sync Code.",
                },
            ),
        ):
            response = client.post("/twiml")

        self.assertEqual(response.status_code, 200)
        relay = ET.fromstring(response.text).find(".//ConversationRelay")
        self.assertIsNotNone(relay)
        self.assertEqual(relay.attrib["url"], "ws://testserver/ws/twilio")
        self.assertEqual(relay.attrib["interruptible"], "true")
        self.assertEqual(relay.attrib["interruptSensitivity"], "high")
        self.assertEqual(
            relay.attrib["welcomeGreeting"],
            "NINETY TO AIR control room. Enter your four-digit Sync Code.",
        )

    def test_twiml_rejects_bad_signatures_and_accepts_a_valid_signature(self):
        params = {"CallSid": "CA123", "From": "+15551234567"}
        url = "http://testserver/twiml"
        validator = RequestValidator("test-auth-token")
        signature = validator.compute_signature(url, params)
        with TestClient(main.app) as client, patch.dict(
            os.environ,
            {"TWILIO_AUTH_TOKEN": "test-auth-token"},
        ):
            invalid = client.post(
                "/twiml",
                data=params,
                headers={"X-Twilio-Signature": "invalid"},
            )
            valid = client.post(
                "/twiml",
                data=params,
                headers={"X-Twilio-Signature": signature},
            )

        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(valid.status_code, 200)


if __name__ == "__main__":
    unittest.main()
