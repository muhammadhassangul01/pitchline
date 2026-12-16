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
        ? "Case Closed"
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
      setStatus("Statement sent · awaiting federal response");
    }

    function startInterrogation() {
      if (!joined || starting || active || ended) return;
      starting = true;
      setStatus("Opening secure case channel…");
      if (emit("start") === false) {
        starting = false;
        setStatus("Case channel unavailable");
      }
      updateControls();
    }

    function endInterrogation() {
      if (!active || ended) return;
      ended = true;
      active = false;
      setStatus("Closing case…");
      updateControls();
      emit("end_call");
    }

    elements.call.addEventListener("click", () => {
      if (active) endInterrogation();
      else startInterrogation();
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
            ? "Interrogation reconnected · timer continues"
            : "Ready for suspect statement"
        );
        updateControls();
      } else if (message.type === "call_started") {
        joined = true;
        starting = false;
        active = true;
        ended = false;
        setStatus("Case chat active · enter your statement");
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
          setStatus("Case disposition ready");
          updateControls();
        }
      } else if (message.type === "call_ending") {
        starting = false;
        active = false;
        ended = true;
        setStatus("Case closing…");
        updateControls();
      } else if (message.type === "call_ended") {
        active = false;
        ended = true;
        setStatus("Case closed");
        updateControls();
      } else if (message.type === "error") {
        starting = false;
        setStatus(message.message || "Case channel error");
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
        setStatus("Connecting to case channel…");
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
