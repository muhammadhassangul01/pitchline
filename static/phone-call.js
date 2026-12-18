(function (root) {
  function createPhoneCallController(options) {
    const { document: doc, emit, onTranscript } = options;
    const elements = {
      call: doc.getElementById("phoneCallButton"),
      form: doc.getElementById("phoneForm"),
      input: doc.getElementById("phoneInput"),
      send: doc.getElementById("chatSendButton"),
      status: doc.getElementById("phoneCallStatus"),
      timer: doc.getElementById("phoneCallTimer")
    };

    let joined = false;
    let starting = false;
    let active = false;
    let ended = false;

    function setStatus(text) {
      elements.status.textContent = text;
    }

    function updateControls() {
      elements.call.disabled = !joined || starting || ended;
      elements.call.textContent = ended
        ? "Call Ended"
        : active
          ? "End Call"
          : "Start Call";
      elements.input.disabled = !active || ended;
      elements.send.disabled = !active || ended;
    }

    function sendTurn(text) {
      const cleanText = text.trim();
      if (!cleanText || !active || ended) return;
      emit("turn", { text: cleanText });
      elements.input.value = "";
      if (onTranscript) onTranscript(cleanText);
      setStatus("Advice sent · waiting for a response");
    }

    function startCall() {
      if (!joined || starting || active || ended) return;
      starting = true;
      setStatus("Connecting your call…");
      if (emit("start") === false) {
        starting = false;
        setStatus("Couldn't connect. Try again.");
      }
      updateControls();
    }

    function endCall() {
      if (!active || ended) return;
      ended = true;
      active = false;
      setStatus("Ending call…");
      updateControls();
      emit("end_call");
    }

    elements.call.addEventListener("click", () => {
      if (active) endCall();
      else startCall();
    });
    elements.form.addEventListener("submit", (event) => {
      event.preventDefault();
      sendTurn(elements.input.value);
    });

    function handleServerMessage(message) {
      if (message.type === "joined") {
        joined = true;
        active = Boolean(message.active);
        setStatus(
          active
            ? "Earpiece reconnected · commercial break continues"
            : "Ready to advise the host"
        );
        updateControls();
      } else if (message.type === "call_started") {
        joined = true;
        starting = false;
        active = true;
        ended = false;
        setStatus("Call connected · give your advice");
        updateControls();
        elements.input.focus();
      } else if (message.type === "state") {
        const state = message.state;
        if (state && Number.isFinite(state.clock_seconds)) {
          const seconds = Math.max(0, state.clock_seconds);
          elements.timer.textContent =
            `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
        }
        if (state && state.status === "ended") {
          active = false;
          ended = true;
          setStatus("Call ended");
          updateControls();
        }
      } else if (message.type === "call_ending") {
        starting = false;
        active = false;
        ended = true;
        setStatus("Call ending…");
        updateControls();
      } else if (message.type === "call_ended") {
        active = false;
        ended = true;
        setStatus("Call ended");
        updateControls();
      } else if (message.type === "error") {
        starting = false;
        setStatus(message.message || "Call connection error");
        updateControls();
      }
    }

    updateControls();
    return {
      handleServerMessage,
      cancel: () => {
        starting = false;
        active = false;
        updateControls();
      },
      reset: () => {
        starting = false;
        joined = false;
        active = false;
        ended = false;
        elements.input.value = "";
        elements.timer.textContent = "01:30";
        setStatus("Connecting your call…");
        updateControls();
      }
    };
  }

  const api = { createPhoneCallController };
  root.PitchLinePhoneCall = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window === "undefined" ? globalThis : window);
