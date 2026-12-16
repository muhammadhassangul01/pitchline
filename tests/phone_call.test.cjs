const test = require("node:test");
const assert = require("node:assert/strict");
const { createPhoneCallController } = require("../static/phone-call.js");

function fakeElement() {
  const listeners = {};
  return {
    disabled: false,
    textContent: "",
    value: "",
    listeners,
    addEventListener(name, callback) {
      listeners[name] = callback;
    },
    click() {
      listeners.click?.({ preventDefault() {} });
    },
    submit() {
      listeners.submit?.({ preventDefault() {} });
    },
    focus() {}
  };
}

function createHarness() {
  const ids = [
    "phoneCallButton",
    "phoneForm",
    "phoneInput",
    "chatSendButton",
    "phoneCallStatus",
    "phoneCallTimer"
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, fakeElement()]));
  const doc = { getElementById: (id) => elements[id] };
  const emitted = [];
  const transcripts = [];
  const controller = createPhoneCallController({
    document: doc,
    emit: (type, payload) => {
      emitted.push({ type, ...payload });
      return true;
    },
    onTranscript: (text) => transcripts.push(text)
  });
  return { controller, elements, emitted, transcripts };
}

function startInterrogation(harness) {
  const { controller, elements, emitted } = harness;
  controller.handleServerMessage({ type: "joined" });
  elements.phoneCallButton.click();
  assert.deepEqual(emitted[0], { type: "start" });
  controller.handleServerMessage({ type: "call_started" });
}

test("text-only interrogation starts without enabling voice controls", () => {
  const harness = createHarness();
  startInterrogation(harness);

  assert.equal(harness.elements.phoneCallButton.textContent, "End Call");
  assert.equal(harness.elements.phoneInput.disabled, false);
  assert.equal(harness.elements.chatSendButton.disabled, false);
  assert.equal(
    harness.elements.phoneCallStatus.textContent,
    "Case chat active · enter your statement"
  );
});
test("typed statements are sent to the case and cleared from the input", () => {
  const harness = createHarness();
  startInterrogation(harness);

  harness.elements.phoneInput.value = "I was at the Meridian station at midnight.";
  harness.elements.phoneForm.submit();

  assert.deepEqual(harness.emitted.at(-1), {
    type: "turn",
    text: "I was at the Meridian station at midnight."
  });
  assert.deepEqual(harness.transcripts, [
    "I was at the Meridian station at midnight."
  ]);
  assert.equal(harness.elements.phoneInput.value, "");
  assert.equal(
    harness.elements.phoneCallStatus.textContent,
    "Statement sent · awaiting federal response"
  );
});

test("case timer updates and server termination locks the chat", () => {
  const harness = createHarness();
  startInterrogation(harness);

  harness.controller.handleServerMessage({
    type: "state",
    state: { clock_seconds: 89, status: "live" }
  });
  assert.equal(harness.elements.phoneCallTimer.textContent, "01:29");

  harness.elements.phoneCallButton.click();
  assert.equal(harness.emitted.at(-1).type, "end_call");
  assert.equal(harness.elements.phoneCallButton.textContent, "Case Closed");
  harness.controller.handleServerMessage({ type: "call_ended", reason: "founder_end" });
  assert.equal(harness.elements.phoneCallStatus.textContent, "Case closed");
  assert.equal(harness.elements.phoneInput.disabled, true);
});

test("dashboard is wired for text-only chat and does not load browser audio", () => {
  const html = require("node:fs").readFileSync(
    require("node:path").join(__dirname, "../static/index.html"),
    "utf8"
  );
  const controller = require("node:fs").readFileSync(
    require("node:path").join(__dirname, "../static/phone-call.js"),
    "utf8"
  );
  assert.match(html, /id="temporaryChatPanel"/);
  assert.match(html, /placeholder="Type statement\.\.\."/);
  assert.match(html, />Start Call</);
  assert.doesNotMatch(html, /\$\("phoneCallButton"\)\.click\(\)/);
  assert.doesNotMatch(html, /src="\/static\/voice\.js"/);
  assert.doesNotMatch(controller, /SpeechRecognition|speechSynthesis|SpeechSynthesisUtterance/);
});
