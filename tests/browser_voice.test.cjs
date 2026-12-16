const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { createVoicePlayback } = require("../static/voice.js");

test("dashboard presents the briefing and intelligence-grade wiretap terminal", () => {
  const html = readFileSync(join(__dirname, "../static/index.html"), "utf8");

  for (const label of [
    "ALIBI",
    "Live Trace",
    "Sync Code:",
    "Your Cover Role",
    "The Incident",
    "Evidence Against You",
    "Alibi clearance",
    "Case signals",
    "Contradictions",
    "Verified Evidence",
    "Live wiretap transcript",
    "Wiretap Ready",
    "Dial the wiretap",
    "Test in browser",
    "Agent Rostova",
    "Type statement..."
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
  assert.match(html, /80\) return "Immunity eligible"/);
  assert.match(html, /50\) return "Person of interest"/);
  assert.match(html, /25\) return "Prime suspect"/);
  assert.match(html, /return "Warrant imminent"/);
  assert.match(html, /history\.replaceState\(null, "", "\/"\)/);
  assert.match(html, /replaceRoomUrl\(\)/);
  assert.match(html, /area\.append\(\$\("wiretapReadyTemplate"\)\.content\.cloneNode\(true\)\)/);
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
        { name: "Detective Vance", lang: "en-US" },
        { name: "Agent Rostova", lang: "en-US" }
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

  playback.speak("Detective Vance asks about the timeline.", 1, true, null, (index) => {
    spokenIndex = index;
  });

  assert.equal(spokenIndex, 12);
});

test("live transcript and case signals append without replacing selectable content", () => {
  const html = readFileSync(join(__dirname, "../static/index.html"), "utf8");
  const flagsRenderer = html.slice(
    html.indexOf("function renderFlags"),
    html.indexOf("function createTranscriptRow")
  );
  const transcriptRenderer = html.slice(
    html.indexOf("function renderTranscript"),
    html.indexOf("function updateClock")
  );
  const clockRenderer = html.slice(
    html.indexOf("function updateClock"),
    html.indexOf("function resetRenderedRoom")
  );

  assert.match(html, /#transcript,\s*#transcript \* \{[^}]*user-select:\s*text/);
  assert.match(flagsRenderer, /rendered\.has\(key\)/);
  assert.match(flagsRenderer, /list\.append\(item\)/);
  assert.doesNotMatch(flagsRenderer, /replaceChildren|innerHTML/);
  assert.match(transcriptRenderer, /renderedTranscriptKeys\.has\(key\)/);
  assert.match(transcriptRenderer, /area\.append\(createTranscriptRow\(line\)\)/);
  assert.match(transcriptRenderer, /partialReplyTextNode\.appendData\(addition\)/);
  assert.doesNotMatch(transcriptRenderer, /replaceChildren|innerHTML/);
  assert.match(clockRenderer, /\$\("clockValue"\)\.textContent\s*=/);
  assert.doesNotMatch(clockRenderer, /transcript|redFlags|greenFlags|innerHTML|replaceChildren/);
});
