(function (root) {
  function createVoicePlayback(host) {
    let currentUtterance = null;

    return {
      isAvailable() {
        return Boolean(
          host.speechSynthesis && host.SpeechSynthesisUtterance
        );
      },
      speak(text, shark = 1, enabled = true, onend = null, onboundary = null) {
        if (!enabled || !text.trim() || !this.isAvailable()) return false;

        this.cancel();
        const utterance = new host.SpeechSynthesisUtterance(text.trim());
        const language = shark === 2 ? "en-GB" : "en-US";
        const availableVoices = host.speechSynthesis.getVoices?.() || [];
        const voices = availableVoices.filter((voice) =>
          voice.lang.toLowerCase().startsWith(language.toLowerCase())
        );
        const englishVoices = availableVoices.filter((voice) =>
          voice.lang.toLowerCase().startsWith("en")
        );
        const voicePattern = shark === 2
          ? /female|samantha|victoria|karen|zira|ava|allison/i
          : /male|david|daniel|alex|mark|guy|fred/i;
        const preferred = voices.find((voice) => voicePattern.test(voice.name));
        utterance.lang = language;
        utterance.voice = preferred || voices[0] || englishVoices[shark === 2 ? 1 : 0] || englishVoices[0] || null;
        utterance.pitch = shark === 2 ? 1.18 : 0.78;
        utterance.rate = shark === 2 ? 1.02 : 0.94;
        utterance.onend = () => {
          if (currentUtterance === utterance) currentUtterance = null;
          if (onend) onend();
        };
        utterance.onerror = () => {
          if (currentUtterance === utterance) currentUtterance = null;
          if (onend) onend();
        };
        utterance.onboundary = (event) => {
          if (onboundary) onboundary(event.charIndex || 0);
        };
        currentUtterance = utterance;
        host.speechSynthesis.speak(utterance);
        return true;
      },
      cancel() {
        if (host.speechSynthesis) host.speechSynthesis.cancel();
        currentUtterance = null;
      }
    };
  }

  const api = { createVoicePlayback };
  root.PitchLineVoice = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window === "undefined" ? globalThis : window);
