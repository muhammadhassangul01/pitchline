const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { createVoicePlayback } = require("../static/voice.js");

test("dashboard presents the NINETY TO AIR control-room interface", () => {
  const html = readFileSync(join(__dirname, "../static/index.html"), "utf8");

  for (const label of [
    "NINETY TO AIR",
    "Commercial Break",
    "Earpiece Live",
    "Sync Code:",
    "Your Role",
    "The Crisis",
    "Live Risk",
    "Live Readiness",
    "0% · Pulled Off Air",
    "100% · Cleared For Air",
    "Your Coaching",
    "Bad Lines &amp; Risks",
    "Approved Apology Lines",
    "Live Earpiece Transcript",
    "Earpiece Ready",
    "Dial the control room",
    "Test in browser",
    "Saved Broadcasts",
    "BROADCAST SAVED // BACK ON AIR",
    "FEED PULLED // DEAD AIR",
    "Marcus Cole",
    "Elena Vance",
    "Type your advice..."
  ]) {
    assert.ok(html.includes(label), `dashboard should include ${label}`);
  }
  assert.match(html, /md:grid-cols-3/);
  assert.match(html, /lg:grid-cols-\[minmax\(0,32fr\)_minmax\(0,68fr\)\]/);
  assert.match(html, /family=Inter:wght@400;500;600;700/);
  assert.match(html, /family=JetBrains\+Mono:wght@500;700/);
  assert.match(html, /index < 24/);
  assert.match(html, /function stateFromRoom\(data\)/);
  assert.match(html, /roomState\.suspect_role \|\| data\.suspect_role/);
  assert.match(html, /roomState\.where_seen \|\| data\.where_seen/);
  assert.match(html, /80\) return "Ready For Air"/);
  assert.match(html, /50\) return "Stabilizing"/);
  assert.match(html, /25\) return "Hot Mic Risk"/);
  assert.match(html, /return "Pulling Plug"/);
  assert.match(html, /history\.replaceState\(null, "", "\/"\)/);
  assert.match(html, /replaceRoomUrl\(\)/);
  assert.match(html, /area\.append\(\$\("earpieceReadyTemplate"\)\.content\.cloneNode\(true\)\)/);
  assert.doesNotMatch(html, /Federal Bounty|Bounty \/|valuationValue|verdictValuation|\$500,000|meter-ring/i);
});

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
        { name: "US Voice", lang: "en-US" },
        { name: "Elena UK Voice", lang: "en-GB" }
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
  assert.equal(activeUtterance.lang, "en-GB");
  assert.equal(activeUtterance.voice.name, "Elena UK Voice");
  assert.equal(activeUtterance.pitch, 1.18);

  playback.cancel();

  assert.equal(cancelCalls, 2);
  assert.equal(activeUtterance, null);
});

test("on-air talent browser speech uses en-US", () => {
  let activeUtterance = null;
  const host = {
    SpeechSynthesisUtterance: class {
      constructor(text) {
        this.text = text;
      }
    },
    speechSynthesis: {
      getVoices: () => [
        { name: "UK Voice", lang: "en-GB" },
        { name: "US Voice", lang: "en-US" }
      ],
      speak: (utterance) => {
        activeUtterance = utterance;
      },
      cancel() {}
    }
  };
  const playback = createVoicePlayback(host);

  assert.equal(playback.speak("If anyone was offended, that's their problem.", 1), true);
  assert.equal(activeUtterance.lang, "en-US");
  assert.equal(activeUtterance.voice.name, "US Voice");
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

  playback.speak("Marcus asks what to say when cameras return.", 1, true, null, (index) => {
    spokenIndex = index;
  });

  assert.equal(spokenIndex, 12);
});
