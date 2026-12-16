# ALIBI

ALIBI is a high-stakes, two-agent federal wiretap interrogation. Detective Vance and Special Agent Rostova investigate one of three rotating crime scenarios while Alibi Clearance, Federal Bounty / Immunity Exposure, and forensic evidence update in real time.

## Architecture: parallel async split

ConversationRelay delivers suspect statements to FastAPI. Each turn starts the low-latency voice stream and structured evaluator concurrently: the caller hears the lead investigator as soon as speech is ready while the evaluator tracks contradictions, verified alibi evidence, and case disposition.

```mermaid
flowchart LR
    PSTN[Twilio PSTN] --> Relay[ConversationRelay WSS]
    Relay --> API[FastAPI /ws/twilio]
    API -->|spoken token stream| Voice[Cerebras gpt-oss-120b]
    API -->|structured JSON scoring| Eval[Gemini flash-lite evaluator]
    Voice -->|voice chunks| Relay
    Eval -->|Clearance, exposure, evidence| API
    API --> Memory[Twilio Agent Connect Memory]
    API --> DB[Supabase]
    API --> Dashboard[Live Dashboard]
    Memory -. caller history .-> API
    DB -. case records .-> API
```

The voice path and scoring path are intentionally parallel rather than sequential. This avoids making callers wait for a complete JSON evaluation before hearing the first spoken response, while still applying clearance and exposure changes before final case text is delivered.

## Voice time-to-first-token benchmark

| Model | Measured TTFT |
| --- | ---: |
| Cerebras `gpt-oss-120b` | **439 ms** |
| `inkling-2-small` | 485 ms |
| Gemini `gemini-3.5-flash-lite` | 679 ms |

Cerebras is the primary streamed voice model, with `inkling-2-small` as its fallback. Gemini's JSON evaluation runs concurrently with that stream, so its slower structured response does not hold back voice TTFT.

## Runtime services

- **Twilio ConversationRelay** handles the PSTN call, speech recognition, and speech synthesis.
- **FastAPI** coordinates live case state, interruptions, the Two-Agent Collision Sequence, evidence scoring, and call disposition.
- **Twilio Agent Connect Memory** supplies returning-suspect context; **Supabase** persists case outcomes in the existing schema.
- The **Live Dashboard** receives Alibi Clearance, Federal Bounty / Immunity Exposure, evidence alerts, and final disposition updates over WebSocket.