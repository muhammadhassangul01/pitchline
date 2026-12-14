const test = require("node:test");
const assert = require("node:assert/strict");
const { createVoicePlayback } = require("../static/voice.js");

test("interrupt cancellation stops the active browser speech", () => {
  let cancelCalls = 0;
  let activeUtterance = null;
  const host = {
    SpeechSynthesisUtterance: class {
      constructor(text) {
        this.text = text;
      }
    },
    speechSynthesis: {
      getVoices: () => [
        { name: "Victor", lang: "en-US" },
        { name: "Elena", lang: "en-US" }
      ],
      speak: (utterance) => {
        activeUtterance = utterance;
      },
      cancel: () => {
        cancelCalls += 1;
        activeUtterance = null;
      }
    }
  };
  const playback = createVoicePlayback(host);

  assert.equal(playback.speak("The offer is one million dollars.", 2), true);
  assert.equal(activeUtterance.text, "The offer is one million dollars.");
  assert.equal(activeUtterance.pitch, 1.18);

  playback.cancel();

  assert.equal(cancelCalls, 2);
  assert.equal(activeUtterance, null);
});

test("speech boundary exposes the exact text spoken so far for barge-in", () => {
  let spokenIndex = -1;
  const host = {
    SpeechSynthesisUtterance: class {
      constructor(text) {
        this.text = text;
      }
    },
    speechSynthesis: {
      getVoices: () => [],
      speak: (utterance) => {
        utterance.onboundary({ charIndex: 12 });
      },
      cancel() {}
    }
  };
  const playback = createVoicePlayback(host);

  playback.speak("Victor asks about your revenue.", 1, true, null, (index) => {
    spokenIndex = index;
  });

  assert.equal(spokenIndex, 12);
});
