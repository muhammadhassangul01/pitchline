const test = require("node:test");
const assert = require("node:assert/strict");
const { GREETING, SILENCE_MS, createPhoneCallController } = require("../static/phone-call.js");

function fakeElement() {
  const listeners = {};
  const classes = new Set(["hidden"]);
  return {
    disabled: false,
    textContent: "",
    value: "",
    attributes: {},
    listeners,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      toggle(name, force) {
        const add = force === undefined ? !classes.has(name) : force;
        if (add) classes.add(name);
        else classes.delete(name);
        return add;
      },
      contains: (name) => classes.has(name)
    },
    addEventListener(name, callback) {
      listeners[name] = callback;
    },
    click() {
      listeners.click?.({ preventDefault() {} });
    },
    submit() {
      listeners.submit?.({ preventDefault() {} });
    },
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
    focus() {},
    get hidden() {
      return classes.has("hidden");
    }
  };
}

function createHarness() {
  const ids = [
    "phoneCallButton", "phoneMute", "phoneTypeToggle", "phoneForm",
    "phoneInput", "phoneInterim", "phoneCallStatus", "phoneCallTimer"
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, fakeElement()]));
  const doc = { getElementById: (id) => elements[id] };
  const emitted = [];
  const spoken = [];
  const timers = new Map();
  const transcripts = [];
  let nextTimerId = 0;
  let cancelCalls = 0;
  let liveReply = "";
  const recognitionInstances = [];

  class FakeRecognition {
    start() {
      this.started = true;
    }
    stop() {
      this.stopped = true;
      this.onend?.();
    }
    result(text, isFinal = false) {
      this.onresult({
        resultIndex: 0,
        results: [{ 0: { transcript: text }, isFinal }]
      });
    }
  }

  const playback = {
    isAvailable: () => true,
    speak(text, shark, enabled, onend, onboundary) {
      if (!enabled) return false;
      spoken.push({ text, shark, onend, onboundary });
      return true;
    },
    cancel() {
      cancelCalls += 1;
    }
  };
  const controller = createPhoneCallController({
    document: doc,
    host: {
      SpeechRecognition: class extends FakeRecognition {
        constructor() {
          super();
          recognitionInstances.push(this);
        }
      },
      speechSynthesis: {},
      SpeechSynthesisUtterance: function SpeechSynthesisUtterance() {}
    },
    playback,
    emit: (type, payload) => {
      emitted.push({ type, ...payload });
      return true;
    },
    getLiveReply: () => liveReply,
    onTranscript: (text) => transcripts.push(text),
    setTimeoutFn: (callback, delay) => {
      const id = ++nextTimerId;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeoutFn: (id) => timers.delete(id)
  });
  return {
    controller,
    elements,
    emitted,
    spoken,
    timers,
    transcripts,
    recognitionInstances,
    setLiveReply: (text) => { liveReply = text; },
    getCancelCalls: () => cancelCalls,
    fireSilenceTimer() {
      const entry = [...timers.entries()].find(([, timer]) => timer.delay === SILENCE_MS);
      assert.ok(entry, "expected the 900ms silence timer");
      timers.delete(entry[0]);
      entry[1].callback();
    }
  };
}

function startCall(harness) {
  const { controller, elements, emitted } = harness;
  controller.handleServerMessage({ type: "joined" });
  elements.phoneCallButton.click();
  assert.deepEqual(emitted[0], { type: "start" });
  controller.handleServerMessage({ type: "call_started" });
}

test("start call speaks Victor's welcome and immediately starts continuous recognition", () => {
  const harness = createHarness();
  startCall(harness);

  assert.deepEqual(
    { text: harness.spoken[0].text, shark: harness.spoken[0].shark },
    { text: GREETING, shark: 1 }
  );
  assert.equal(harness.recognitionInstances.length, 1);
  assert.equal(harness.recognitionInstances[0].continuous, true);
  assert.equal(harness.recognitionInstances[0].interimResults, true);
  assert.equal(harness.recognitionInstances[0].started, true);
  assert.equal(harness.elements.phoneCallButton.textContent, "End Call");

  harness.spoken[0].onend();
  harness.controller.handleServerMessage({
    type: "state",
    state: { clock_seconds: 89, status: "live" }
  });
  assert.equal(harness.elements.phoneCallTimer.textContent, "01:29");
  assert.equal(harness.elements.phoneCallStatus.textContent, "Listening…");
});

test("recognized speech auto-sends after 900ms of silence", () => {
  const harness = createHarness();
  startCall(harness);

  harness.recognitionInstances[0].result("We have thirty eight paying sites", true);
  harness.recognitionInstances[0].result("and ninety thousand dollars MRR", false);
  assert.equal(harness.elements.phoneInterim.textContent, "LIVE TRANSCRIPT · and ninety thousand dollars MRR");
  harness.fireSilenceTimer();

  assert.equal(harness.emitted.at(-1).type, "turn");
  assert.equal(
    harness.emitted.at(-1).text,
    "We have thirty eight paying sites and ninety thousand dollars MRR"
  );
  assert.deepEqual(harness.transcripts, [harness.emitted.at(-1).text]);
  assert.equal(harness.elements.phoneInput.value, "");
});

test("speech during shark TTS cancels it, forwards its spoken text, then auto-sends the founder turn", () => {
  const harness = createHarness();
  startCall(harness);
  harness.spoken[0].onend();
  harness.setLiveReply("Victor: What is your monthly revenue?");
  harness.controller.speak("What is your monthly revenue?", 1);
  const sharkSpeech = harness.spoken.at(-1);
  sharkSpeech.onboundary(8);

  harness.recognitionInstances[0].result("Our monthly revenue is ninety thousand dollars", false);

  assert.ok(harness.getCancelCalls() >= 1);
  assert.equal(harness.emitted.at(-1).type, "interrupt");
  assert.equal(
    harness.emitted.at(-1).utteranceUntilInterrupt,
    "What is"
  );
  assert.equal(harness.elements.phoneCallStatus.textContent, "Listening…");

  harness.fireSilenceTimer();
  assert.equal(harness.emitted.at(-1).type, "turn");
  assert.equal(harness.emitted.at(-1).text, "Our monthly revenue is ninety thousand dollars");
  assert.ok(sharkSpeech);
});

test("one call button switches to End Call and server termination locks the handset", () => {
  const harness = createHarness();
  startCall(harness);
  harness.elements.phoneCallButton.click();

  assert.equal(harness.emitted.at(-1).type, "end_call");
  assert.equal(harness.elements.phoneCallButton.textContent, "Call Ended");
  harness.controller.handleServerMessage({ type: "call_ending", reason: "founder_end" });
  harness.controller.handleServerMessage({
    type: "state",
    state: { clock_seconds: 70, status: "ended", verdict_card: { type: "rejection" } }
  });
  harness.controller.handleServerMessage({ type: "call_ended", reason: "founder_end" });
  assert.equal(harness.elements.phoneCallStatus.textContent, "Call ended · founder end");
  assert.equal(harness.elements.phoneCallButton.disabled, true);
});

test("typed fallback stays hidden until its link is clicked", () => {
  const harness = createHarness();
  startCall(harness);
  assert.equal(harness.elements.phoneForm.hidden, true);
  harness.elements.phoneTypeToggle.click();
  assert.equal(harness.elements.phoneForm.hidden, false);

  harness.elements.phoneInput.value = "We have 38 paying sites and $91,200 MRR.";
  harness.elements.phoneForm.submit();
  assert.equal(harness.emitted.at(-1).type, "turn");
  assert.equal(harness.emitted.at(-1).text, "We have 38 paying sites and $91,200 MRR.");
});

test("temporary handset removal remains isolated to its container and controller script", () => {
  const source = require("node:fs").readFileSync(
    require("node:path").join(__dirname, "../static/index.html"),
    "utf8"
  );
  assert.match(source, /id="temporaryPhoneHandset"/);
  assert.match(source, /src="\/static\/phone-call\.js"/);
  assert.match(source, /TEMPORARY: Remove this handset component/);
  assert.doesNotMatch(source, /id="phoneMic"|id="phoneFinish"|id="phoneInterrupt"/);
});
