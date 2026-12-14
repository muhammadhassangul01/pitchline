(function (root) {
  const GREETING =
    "Welcome to PitchLine. You have ninety seconds to pitch your idea. Begin now.";
  const SILENCE_MS = 900;

  function createPhoneCallController(options) {
    const {
      document: doc,
      host,
      playback,
      emit,
      getLiveReply,
      onTranscript,
      setTimeoutFn = setTimeout,
      clearTimeoutFn = clearTimeout
    } = options;
    const elements = {
      call: doc.getElementById("phoneCallButton"),
      mute: doc.getElementById("phoneMute"),
      typeToggle: doc.getElementById("phoneTypeToggle"),
      form: doc.getElementById("phoneForm"),
      input: doc.getElementById("phoneInput"),
      interim: doc.getElementById("phoneInterim"),
      status: doc.getElementById("phoneCallStatus"),
      timer: doc.getElementById("phoneCallTimer")
    };

    let joined = false;
    let starting = false;
    let active = false;
    let ended = false;
    let recognition = null;
    let recognitionActive = false;
    let recognitionUnavailable = false;
    let manualInputMode = false;
    let finalTranscript = "";
    let interimTranscript = "";
    let silenceTimer = null;
    let sharkSpeaking = false;
    let interruptedCurrentLine = false;
    let currentSpokenLine = "";
    let spokenSoFar = "";
    let speechEnabled = Boolean(
      host.speechSynthesis && host.SpeechSynthesisUtterance
    );

    function setStatus(text) {
      elements.status.textContent = text;
    }

    function updateControls() {
      const callDisabled = !joined || starting || ended;
      elements.call.disabled = callDisabled;
      elements.call.textContent = ended ? "Call Ended" : active ? "End Call" : "Start Call";
      elements.call.className = `rounded-xl px-5 py-3 text-xs font-extrabold transition disabled:cursor-not-allowed disabled:opacity-40 ${
        active
          ? "bg-[#ff6268] text-white hover:bg-[#ff8589]"
          : "bg-[#b7f36b] text-[#15200d] hover:bg-[#caff8b]"
      }`;
      elements.mute.disabled = !playback.isAvailable();
      elements.mute.textContent = speechEnabled ? "Mute" : "Unmute";
      elements.mute.setAttribute("aria-pressed", String(speechEnabled));
      elements.input.disabled = !active || ended;
    }

    function listeningStatus() {
      if (manualInputMode) return "Text mode · press Enter to send";
      if (recognitionUnavailable) return "Speech recognition unavailable · use Type instead";
      return "Listening…";
    }

    function clearSilenceTimer() {
      if (silenceTimer !== null) {
        clearTimeoutFn(silenceTimer);
        silenceTimer = null;
      }
    }

    function stopRecognition() {
      clearSilenceTimer();
      if (recognition && recognitionActive) recognition.stop();
    }

    function sendTurn(text) {
      const cleanText = text.trim();
      if (!cleanText || !active || ended) return;
      clearSilenceTimer();
      emit("turn", { text: cleanText });
      finalTranscript = "";
      interimTranscript = "";
      elements.input.value = "";
      elements.interim.textContent = "";
      if (onTranscript) onTranscript(cleanText);
    }

    function scheduleTurnAfterSilence() {
      clearSilenceTimer();
      silenceTimer = setTimeoutFn(() => {
        silenceTimer = null;
        const utterance = `${finalTranscript} ${interimTranscript}`.trim();
        if (utterance) sendTurn(utterance);
      }, SILENCE_MS);
    }

    function startRecognition() {
      const Recognition = host.SpeechRecognition || host.webkitSpeechRecognition;
      if (!Recognition || recognitionUnavailable || manualInputMode) {
        recognitionUnavailable = recognitionUnavailable || !Recognition;
        setStatus(listeningStatus());
        return false;
      }
      if (recognitionActive || !active || ended) return recognitionActive;

      recognition = new Recognition();
      recognition.lang = "en-US";
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.onresult = (event) => {
        let receivedSpeech = false;
        interimTranscript = "";
        for (let index = event.resultIndex; index < event.results.length; index += 1) {
          const text = event.results[index][0].transcript.trim();
          if (!text) continue;
          receivedSpeech = true;
          if (event.results[index].isFinal) {
            finalTranscript = `${finalTranscript} ${text}`.trim();
          } else {
            interimTranscript = text;
          }
        }

        if (receivedSpeech && sharkSpeaking && !interruptedCurrentLine) {
          interruptedCurrentLine = true;
          const interruptedLine = String(
            spokenSoFar || getLiveReply() || currentSpokenLine || ""
          ).trim();
          playback.cancel();
          sharkSpeaking = false;
          if (interruptedLine) {
            emit("interrupt", { utteranceUntilInterrupt: interruptedLine });
          }
          setStatus(listeningStatus());
        }
        if (receivedSpeech) scheduleTurnAfterSilence();
        elements.input.value = `${finalTranscript} ${interimTranscript}`.trim();
        elements.interim.textContent = interimTranscript
          ? `LIVE TRANSCRIPT · ${interimTranscript}`
          : finalTranscript
            ? `HEARD · ${finalTranscript}`
            : "";
      };
      recognition.onerror = (event) => {
        if (event.error !== "aborted") {
          recognitionUnavailable = true;
          setStatus("Mic unavailable · use Type instead");
        }
      };
      recognition.onend = () => {
        recognitionActive = false;
        if (active && !ended && !recognitionUnavailable && !manualInputMode) {
          setTimeoutFn(() => startRecognition(), 0);
        }
      };
      try {
        recognition.start();
        recognitionActive = true;
        return true;
      } catch {
        recognitionActive = false;
        recognitionUnavailable = true;
        setStatus("Mic unavailable · use Type instead");
        return false;
      }
    }

    function startCall() {
      if (!joined || starting || active || ended) return;
      starting = true;
      setStatus("Connecting your call…");
      if (emit("start") === false) {
        starting = false;
        setStatus("Call connection unavailable");
      }
      updateControls();
    }

    function endCall() {
      if (!active || ended) return;
      ended = true;
      active = false;
      stopRecognition();
      playback.cancel();
      setStatus("Ending call…");
      updateControls();
      emit("end_call");
    }

    elements.call.addEventListener("click", () => {
      if (active) endCall();
      else startCall();
    });
    elements.mute.addEventListener("click", () => {
      if (!playback.isAvailable()) {
        setStatus("Browser voice output is unavailable");
        return;
      }
      speechEnabled = !speechEnabled;
      if (!speechEnabled) {
        playback.cancel();
        sharkSpeaking = false;
      }
      updateControls();
    });
    elements.typeToggle.addEventListener("click", (event) => {
      event.preventDefault();
      manualInputMode = !manualInputMode;
      elements.form.classList.toggle("hidden", !manualInputMode);
      elements.typeToggle.textContent = manualInputMode ? "Use voice instead" : "Type instead";
      if (manualInputMode) {
        stopRecognition();
        elements.input.focus();
        setStatus(listeningStatus());
      } else {
        startRecognition();
      }
    });
    elements.form.addEventListener("submit", (event) => {
      event.preventDefault();
      sendTurn(elements.input.value);
      if (!manualInputMode && !recognitionUnavailable) startRecognition();
    });

    function speak(text, shark = 1, terminal = false, onend) {
      if (ended && !terminal) return false;
      sharkSpeaking = true;
      interruptedCurrentLine = false;
      currentSpokenLine = text;
      spokenSoFar = "";
      setStatus(shark === 2 ? "Elena speaking…" : "Victor speaking…");
      const spoke = playback.speak(text, shark, speechEnabled, () => {
        sharkSpeaking = false;
        if (active && !ended) setStatus(listeningStatus());
        if (onend) onend();
      }, (charIndex) => {
        spokenSoFar = String(text).slice(0, charIndex).trim();
      });
      if (!spoke) {
        sharkSpeaking = false;
        if (active && !ended) setStatus(listeningStatus());
        if (onend) onend();
      }
      return spoke;
    }

    function handleServerMessage(message) {
      if (message.type === "joined") {
        joined = true;
        if (message.active) {
          active = true;
          setStatus("Call reconnected · timer continues");
          startRecognition();
        } else {
          setStatus("Ready to call");
        }
        updateControls();
      } else if (message.type === "call_started") {
        joined = true;
        starting = false;
        active = true;
        ended = false;
        updateControls();
        startRecognition();
        speak(GREETING, 1, false, () => {
          if (active && !ended) setStatus(listeningStatus());
        });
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
          stopRecognition();
          playback.cancel();
          setStatus("Call ended · verdict ready");
          updateControls();
        }
      } else if (message.type === "call_ending") {
        starting = false;
        active = false;
        ended = true;
        stopRecognition();
        playback.cancel();
        setStatus(`Call closing · ${String(message.reason || "").replaceAll("_", " ")}`);
        updateControls();
      } else if (message.type === "call_ended") {
        active = false;
        ended = true;
        stopRecognition();
        playback.cancel();
        setStatus(`Call ended · ${String(message.reason || "").replaceAll("_", " ")}`);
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
      speak,
      cancel: () => {
        starting = false;
        active = false;
        stopRecognition();
        playback.cancel();
        updateControls();
      },
      reset: () => {
        starting = false;
        joined = false;
        active = false;
        ended = false;
        recognitionActive = false;
        recognitionUnavailable = false;
        manualInputMode = false;
        finalTranscript = "";
        interimTranscript = "";
        sharkSpeaking = false;
        interruptedCurrentLine = false;
        spokenSoFar = "";
        elements.form.classList.add("hidden");
        elements.typeToggle.textContent = "Type instead";
        elements.input.value = "";
        elements.interim.textContent = "";
        elements.timer.textContent = "01:30";
        setStatus("Connecting handset…");
        updateControls();
      }
    };
  }

  const api = { GREETING, SILENCE_MS, createPhoneCallController };
  root.PitchLinePhoneCall = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window === "undefined" ? globalThis : window);
