import os
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

import main


class TwiMLTests(unittest.TestCase):
    def test_twiml_includes_relay_profiles_acoustic_settings_and_room_parameters(self):
        with (
            TestClient(main.app) as client,
            patch.dict(
                os.environ,
                {
                    "TWILIO_AUTH_TOKEN": "",
                    "VICTOR_WELCOME_GREETING": "Detective Vance is on the wire.",
                    "VANCE_VOICE_ID": "custom-vance-voice",
                    "ROSTOVA_VOICE_ID": "custom-rostova-voice",
                },
            ),
        ):
            response = client.post(
                "/twiml",
                data={"room_id": "room-123", "scenario_id": "scenario-abc"},
            )

        self.assertEqual(response.status_code, 200)
        relay = ET.fromstring(response.text).find(".//ConversationRelay")
        self.assertIsNotNone(relay)
        self.assertEqual(relay.attrib["url"], "ws://testserver/ws/twilio")
        for attribute, value in {
            "interruptible": "any",
            "interruptSensitivity": "medium",
            "reportInputDuringAgentSpeech": "speech",
            "preemptible": "false",
            "echoPromptFiltering": "true",
            "ignoreBackchannel": "true",
            "turnDetection": "true",
            "turnMinSilence": "650",
            "speechTimeout": "1500",
            "eotThreshold": "0.8",
            "applicationReconnect": "true",
            "events": "speaker-events config-updated",
        }.items():
            self.assertEqual(relay.attrib[attribute], value)
        self.assertEqual(
            relay.attrib["welcomeGreeting"],
            "Detective Vance is on the wire.",
        )
        language_profiles = {
            language.attrib["code"]: language.attrib
            for language in relay.findall("Language")
        }
        self.assertEqual(language_profiles["en-US"]["ttsProvider"], "ElevenLabs")
        self.assertEqual(language_profiles["en-US"]["voice"], "custom-vance-voice")
        self.assertEqual(language_profiles["en-GB"]["ttsProvider"], "ElevenLabs")
        self.assertEqual(
            language_profiles["en-GB"]["voice"],
            "custom-rostova-voice",
        )
        parameters = {
            parameter.attrib["name"]: parameter.attrib["value"]
            for parameter in relay.findall("Parameter")
        }
        self.assertEqual(
            parameters,
            {"room_id": "room-123", "scenario_id": "scenario-abc"},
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
